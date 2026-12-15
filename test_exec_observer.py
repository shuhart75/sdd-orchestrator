import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from delegation import nested_notices
from exec_observer import DETAILS, ExecObserver, fingerprint
from session_activity import SessionActivity
from transport import run_session


def parent(wrapped=False):
    args = dict(source='private code')
    return dict(type='assistant', session_id='abc', message=dict(content=[
        dict(type='tool_use', id='p', name='tool_call' if wrapped else 'exec',
             input=dict(name='exec', arguments=args) if wrapped else args)]))


def child(key, success=True, tool='read_file', **changes):
    data = {'event.name': 'qwen-code.tool_call', 'source': 'code_mode', 'function_name': tool,
            'parent_call_id': 'p', 'call_id': key, 'function_args': {'key': 'secret'},
            'success': success, 'status': 'success' if success else 'error'}
    data.update(changes)
    return dict(version='26.11.141', sessionId='abc', systemPayload=dict(uiEvent=data))


def line(data):
    return json.dumps(data).encode() + b'\n'


class NestedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.log = self.root/('a'*32)
        self.log.mkdir()
        self.file = self.root/'.gigacode/sessions/abc.jsonl'
        self.file.parent.mkdir(parents=True)
        self.obs = ExecObserver(self.log, self.root/'.gigacode')

    def test_late_journal_duplicates_partial_and_replay(self):
        self.obs.observe(parent())
        self.assertIn('missing_journal', self.obs.poll()['gaps'])
        raw = line(child('one'))*2 + line(child('two', False)) + line(child('three'))
        self.file.write_bytes(raw[:-1])
        summary = self.obs.poll()
        self.assertEqual(summary['observed'], 2)
        self.assertEqual(summary['errors'], 1)
        self.assertIn('partial_line', summary['gaps'])
        with self.file.open('ab') as stream:
            stream.write(b'\n')
        final = self.obs.poll(True)
        self.assertEqual(final['observed'], 3)
        self.assertFalse(final['gaps'])
        replay = ExecObserver(self.log, self.root/'.gigacode')
        replay.observe(parent())
        self.assertEqual(replay.poll(True), final)
        details = json.loads((self.log/DETAILS).read_bytes())
        self.assertEqual(details['offset'], len(raw))
        self.assertEqual(details['calls']['one']['arguments_hash'], fingerprint(details['salt'], {'key':'secret'}))
        self.assertNotIn('secret', str(details))
        seen = {}
        notice, = nested_notices(self.root, seen)
        self.assertEqual(notice['observed'], 3)
        self.assertFalse(list(nested_notices(self.root, seen)))

    def test_conflict_foreign_version_truncation(self):
        self.obs.observe(parent(True))
        rows = [child('one'), child('one', False), child('two'), dict(child('x'), sessionId='z'),
                dict(child('three'), version='new'), child('bad', function_args=None)]
        self.file.write_bytes(b''.join(map(line, rows)))
        summary = self.obs.poll()
        self.assertEqual(summary['observed'], 2)
        self.assertTrue({'foreign_session', 'child_conflict', 'unknown_version', 'unknown_format'}
                        <= set(summary['gaps']))
        self.file.write_bytes(b'')
        self.assertIn('journal_changed', self.obs.poll()['gaps'])
        self.obs.observe(dict(parent(), session_id='xyz'))
        self.assertIn('session_conflict', self.obs.poll()['gaps'])

    def test_off_and_late_parent(self):
        self.file.write_bytes(line(child('one', parent_call_id='later')))
        self.obs.observe(parent())
        self.assertEqual(self.obs.poll()['observed'], 0)
        event = parent()
        event['message']['content'][0]['id'] = 'later'
        self.obs.observe(event)
        self.assertEqual(self.obs.poll()['observed'], 1)
        with patch.dict(os.environ, SDD_OBSERVE_EXEC='0'):
            path = self.log/'stdout.jsonl'
            path.write_bytes(line(parent()))
            self.assertNotIn('exec', SessionActivity(path).poll())

    def test_symlink_is_not_read(self):
        self.obs.observe(parent())
        outside = self.root/'other'
        outside.write_bytes(line(child('one')))
        try:
            self.file.symlink_to(outside)
        except OSError:
            self.skipTest('symlinks unavailable')
        summary = self.obs.poll(True)
        self.assertEqual(summary['observed'], 0)
        self.assertIn('journal_unavailable', summary['gaps'])

    def test_real_process_wrapped_exec_has_two_mcp_calls_only_in_journal(self):
        self.file.write_bytes(b''.join(line(child(k, tool='mcp__example__read')) for k in ['a','b']))
        source = self.root/'fake.py'
        source.write_text('print(' + repr(json.dumps(parent(True))) + ')\n')
        with patch.object(Path, 'home', return_value=self.root):
            result = run_session([sys.executable, str(source)], self.root, 'test', self.log)
        self.assertEqual(result['activity']['exec']['observed'], 2)
        self.assertNotIn('private code', str(result['activity']))
        self.assertFalse(result['ok'])
