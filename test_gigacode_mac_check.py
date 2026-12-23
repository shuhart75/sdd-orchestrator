"""Exercise the Mac check without a model, network, external documents or user state."""
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import check_gigacode_mac as probe
from v2 import engine, tool_guard


# Run inside Seatbelt on the Mac. Use the real transport, observation and copy verification.
CLIENT = r"""
import json, sys
from pathlib import Path

scenario = sys.argv[1]
packet = json.loads(sys.stdin.read().splitlines()[-1])
role = packet['role']
sid = 'same' if scenario == 'reuse' else role
mode = sys.argv[sys.argv.index('--approval-mode') + 1]
paths = packet['read_paths']
def emit(kind, **kw):
    print(json.dumps(dict(type=kind, session_id=sid, **kw)))

def tool(name, path, text):
    emit('assistant', message=dict(content=[dict(
        type='tool_use', id=path+name, name=name, input={'file_path':paths[path]})]))
    emit('user', message=dict(content=[dict(
        type='tool_result', tool_use_id=path+name, content=text)]))

emit('system', subtype='init', qwen_code_version='1.2.3', model='sample', permission_mode=mode)
source = Path(paths['source.txt']).read_text()
tool('read_file', 'source.txt', source)
print('EACCES private-message', file=sys.stderr)
if role == 'edit':
    target = Path(paths['draft.txt'])
    tool('read_file', 'draft.txt', target.read_text())
    if scenario != 'no-write':
        target.write_text(source)
    if scenario != 'no-event':
        tool('edit', 'draft.txt', 'done')
emit('result', subtype='success', result='wrong' if scenario == 'wrong' else source.strip().split('=')[1])
"""


class MacCheckTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.report = {'guard_checks': [], 'sessions': []}
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.interpreter = str(tool_guard._interpreter())
        self.stack.enter_context(patch.object(engine, 'find_cli', return_value=self.interpreter))
        self.stack.enter_context(patch.object(engine, 'app_root', side_effect=AssertionError))
        if sys.platform != 'darwin':
            self.stack.enter_context(patch.object(probe, 'check_guard'))
            self.stack.enter_context(patch.object(tool_guard, 'SANDBOX', Path(sys.executable)))
            self.stack.enter_context(patch.object(tool_guard, '_executable', return_value=[self.interpreter]))
            self.stack.enter_context(patch.object(tool_guard, 'prepare', side_effect=lambda *args: [self.interpreter]))

    def exercise(self, scenario='normal', *, run=True):
        launch = engine.run_session

        def fixture(cmd, *args, **kwargs):
            if sys.platform == 'darwin':
                self.assertEqual(cmd[0], str(tool_guard.SANDBOX))
            self.assertEqual(cmd[-2:], ['--model', 'sample'])
            return launch([*cmd[:-2], '-I', '-B', '-S', '-c', CLIENT, scenario], *args, **kwargs)

        with patch.object(engine, 'run_session', side_effect=fixture):
            probe.check(self.root, self.report, run, 'sample')

    def test_real_transport_and_disposable_copies(self):
        self.exercise()
        self.assertEqual(['review', 'edit'], self.report['guard_checks'])
        read, edit = self.report['sessions']
        self.assertTrue(read['passed'] and edit['passed'])
        self.assertTrue(read['correct_code'] and edit['exact_file_change'])
        self.assertEqual('default', edit['permission_mode'])
        self.assertEqual(['access_denied'], read['stderr_hints'])
        self.assertNotIn('private-message', json.dumps(self.report))
        self.assertNotIn(str(self.root), json.dumps(self.report))
        self.assertFalse(list((self.root / 'run').glob('copy-*')))

    def test_dry_check_never_runs_client(self):
        self.exercise(run=False)
        self.assertEqual(['review', 'edit'], self.report['guard_checks'])
        self.assertFalse(self.report['sessions'])
        self.assertFalse(list((self.root / 'run').glob('turn-*')))

    def test_guard_failure_stops_before_any_client(self):
        with patch.object(probe, 'check_guard', side_effect=probe.Stopped('stop')), \
                self.assertRaises(probe.Stopped):
            self.exercise()
        self.assertFalse(self.report['sessions'])

    def test_wrong_code_stops_before_edit(self):
        with self.assertRaises(probe.Stopped):
            self.exercise('wrong')
        self.assertEqual(len(self.report['sessions']), 1)
        self.assertFalse(self.report['sessions'][0]['correct_code'])

    def test_edit_event_without_write(self):
        with self.assertRaises(probe.Stopped):
            self.exercise('no-write')
        self.assertFalse(self.report['sessions'][-1]['exact_file_change'])

    def test_write_without_edit_event(self):
        with self.assertRaises(probe.Stopped):
            self.exercise('no-event')
        self.assertFalse(self.report['sessions'][-1]['passed'])

    def test_reused_session(self):
        with self.assertRaisesRegex(probe.Stopped, 'повторно'):
            self.exercise('reuse')


class LauncherCheckTests(unittest.TestCase):
    def test_launcher_failure_is_specific_redacted_and_stops_before_guard(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cli = root / 'gigacode'
        cli.write_text('#!/bin/bash\nexport VALUE=private-sample\n/opt/example/gigacode "$@"\n')
        cli.chmod(0o700)
        report = {'guard_checks': [], 'sessions': []}
        with patch.object(engine, 'find_cli', return_value=str(cli)), \
                patch.object(tool_guard, 'SANDBOX', Path(sys.executable)), \
                patch.object(probe, 'check_guard', side_effect=AssertionError), \
                patch.object(engine, 'run_session', side_effect=AssertionError), \
                self.assertRaisesRegex(probe.Stopped, 'одна команда') as stopped:
            probe.check(root, report, True, None)
        self.assertEqual(report['stage'], 'launcher')
        self.assertEqual(report['launcher'], {'entry': 'bash'})
        self.assertEqual(report['sessions'], [])
        self.assertNotIn('private-sample', str(stopped.exception) + json.dumps(report))
