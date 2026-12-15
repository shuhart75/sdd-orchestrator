import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import mcp_batch
import release_reads as release
from read_contract import sha


TOOL = 'mcp__demo__list'
RUN = '20260101T120000Z-01234567'
RELEASE = 'ABC-123'
BODY = 'History (1 entry, page 0, has_next: False)\n\n- **event**'
CALL = dict(name=TOOL, arguments=dict(key='ABC-1'))


def envelope(text):
    return json.dumps(dict(result=[dict(type='text', text=text)]))


def event(kind, **fields):
    return dict(message=dict(content=[dict(type=kind, **fields)]))


def fixtures():
    run = dict(run_id=RUN, status='tracker-read-reconciled', application_state=dict(state='pending'),
               scope=dict(ids=[RELEASE], kind='release', provider='sbertrek', intent='update-planning'),
               next_action=dict(type='release-preview'), planning_application_allowed=True,
               reconciled_sha256='1' * 64)
    data = dict(next_action=dict(type='collect-history', keys=['ABC-1'], provider='sbertrek', same_run=True),
                analytics_write_gate=dict(ready=False), writes_performed=False,
                execution=dict(ownership_ready=True,
                               application_scope=dict(release=RELEASE, member_keys=['ABC-1']),
                               feature_qa_proposals=[], items=[dict(sbertrek_key='ABC-1', source_status='new',
                                   targets=[dict(role='BE', feature='alpha', task_id='ABC-1/BE',
                                                 saved_facts={'Progress %': '0'})])]))
    return run, data


class ReleaseReads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.out = self.root / 'work'
        self.out.mkdir()
        self.events = []
        self.calls = []
        self.results = []
        self.decisions = []
        self.recovery_prompts = []
        for name, value in [('app_root', self.root), ('find_cli', 'fake')]:
            change = patch.object(mcp_batch, name, return_value=value)
            change.start()
            self.addCleanup(change.stop)
        change = patch.object(mcp_batch, 'run_session', side_effect=self.fake)
        change.start()
        self.addCleanup(change.stop)

    def batch(self, jobs=1):
        return mcp_batch.Batch(self.root, self.out, self.events.append, jobs, 5)

    def fake(self, cli, project, prompt, log, **options):
        self.assertEqual(options['approval_mode'], 'plan')
        call = json.loads(prompt.splitlines()[-1])
        (log / 'prompt.txt').write_bytes(prompt.encode())
        if call.get('role') == 'recovery':
            self.recovery_prompts.append(call)
            action = self.decisions.pop(0)
            events = dict(type='result', subtype='success', session_id=log.name,
                          result=json.dumps(dict(action=action, reason='fixture')))
            (log / 'stdout.jsonl').write_bytes(json.dumps(events).encode())
            return dict(ok=True, returncode=0)
        self.calls.append(log)
        body = self.results.pop(0)
        if isinstance(body, dict):
            return body
        events = [event('tool_use', id='lookup', name='tool_search',
                        input=dict(query='select:' + call['name'])),
                  event('tool_result', tool_use_id='lookup', content='ok'),
                  event('tool_use', id='req', name='tool_call', input=call),
                  event('tool_result', tool_use_id='req', content=body),
                  dict(type='result', subtype='success', session_id=log.name, result='OK')]
        (log / 'stdout.jsonl').write_bytes(b'\n'.join(json.dumps(e).encode() for e in events))
        return dict(ok=True, terminal_result=True, returncode=0)

    def clipped(self):
        rows = [dict(key=f'ABC-{i}', status='ok', summary='private' * 180) for i in range(21)]
        cards = json.dumps(rows)
        raw = envelope(cards) + '\n' + cards
        preview = raw[:10085] + '\\\n[truncated]\n' + raw[-1000:]
        temp = self.root / '.gigacode/tmp/local/tool-results/req.txt'
        temp.parent.mkdir(parents=True, exist_ok=True)
        temp.write_bytes(raw.encode())
        return preview, temp

    def test_legacy_stream_recovers_without_new_read_and_replays_without_cache(self):
        preview, temp = self.clipped()
        origin = self.out / ('a' * 32)
        origin.mkdir()
        prompt = mcp_batch.PROMPT + json.dumps(CALL, ensure_ascii=False, sort_keys=True)
        self.results = [preview]
        self.fake([], self.root, prompt, origin, approval_mode='plan')
        self.calls.clear()
        self.decisions = ['use_saved']
        with patch.object(Path, 'home', return_value=self.root):
            saved, value = self.batch().one('members', CALL, release.cards)
        self.assertEqual(len(value), 21)
        self.assertFalse(self.calls)
        self.assertEqual(len(self.recovery_prompts), 1)
        self.assertEqual(self.recovery_prompts[0]['problem'], 'invalid_json_at_10085')
        self.assertEqual(self.recovery_prompts[0]['source']['candidate']['rows'], 21)
        self.assertNotIn('private', str(self.recovery_prompts))
        self.assertEqual(saved['recovery']['source_attempt'], origin.name)
        entry = release.saved_entry(self.out, saved)
        self.assertIn(origin.name, entry['call']['capability_source'])
        self.assertEqual(entry['sha256'], saved['evidence']['sha256'])
        self.assertNotIn('response', [p.name for p in origin.iterdir()])
        temp.unlink()
        self.assertEqual(self.batch().one('members', CALL, release.cards), (saved, value))
        self.assertEqual(len(self.recovery_prompts), 1)
        candidate = self.out / ('candidate-' + origin.name)
        candidate.write_bytes(candidate.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            self.batch().one('members', CALL, release.cards)
        self.assertFalse(self.calls)

    def test_controller_cannot_invent_a_source(self):
        preview, temp = self.clipped()
        temp.write_text('unrelated')
        self.results = [preview]
        self.decisions = ['use_saved']
        with patch.object(Path, 'home', return_value=self.root), self.assertRaisesRegex(
                ValueError, 'unavailable_recovery_action'):
            self.batch().one('members', CALL, release.cards)
        self.assertNotIn('use_saved', self.recovery_prompts[0]['options'])
        self.assertFalse((self.out / 'members.json').exists())
        self.assertEqual(len(self.calls), 1)

    def test_pause_keeps_candidate_for_later_controller(self):
        preview, temp = self.clipped()
        self.results = [preview]
        self.decisions = ['pause', 'use_saved']
        with patch.object(Path, 'home', return_value=self.root), self.assertRaisesRegex(
                ValueError, 'controller_pause'):
            self.batch().one('members', CALL, release.cards)
        self.assertFalse((self.out / 'members.json').exists())
        temp.unlink()
        receipt, rows = self.batch().one('members', CALL, release.cards)
        self.assertEqual(len(rows), 21)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(receipt['recovery']['action'], 'use_saved')
        controller = self.out / receipt['attempt'] / 'stdout.jsonl'
        controller.write_bytes(controller.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            self.batch().one('members', CALL, release.cards)

    def test_retry_once_only_on_malformed_data(self):
        self.results = ['[', '[']
        self.decisions = ['retry']
        with self.assertRaisesRegex(ValueError, 'invalid_json_at_'):
            self.batch().one('members', CALL, release.cards)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.recovery_prompts), 1)
        self.assertFalse((self.out / 'members.json').exists())

    def test_defer_preserves_independent_history_but_blocks_review(self):
        from types import SimpleNamespace
        args = SimpleNamespace(reuse=None, history_read=TOOL, cards_read=TOOL,
                               relation='contains', release=RELEASE)
        self.results = ['[', BODY]
        self.decisions = ['defer']
        with self.assertRaisesRegex(ValueError, 'membership_pending'):
            release.retrieve(self.batch(), args, ['ABC-1'], set(), {'ABC-1': ['FE']})
        self.assertTrue((self.out / 'history-ABC-1-0.json').is_file())
        self.assertFalse((self.out / 'members.json').exists())
        self.assertEqual(len(self.calls), 2)

    def test_equivalent_json_tail_uses_original_and_conflicts_still_fail(self):
        original = '[{"key":"ABC-1","status":"ok"}]'
        tail = '[ { "status": "ok", "key": "ABC-1" } ]'
        self.assertEqual(mcp_batch.unpack((envelope(original) + '\n' + tail).encode()), original)
        with self.assertRaises(ValueError):
            mcp_batch.unpack((envelope(original) + '\n' + tail.replace('ok', 'open')).encode())

    def test_duplicated_text_and_mismatched_preview(self):
        self.assertEqual(mcp_batch.unpack((envelope(BODY) + '\n' + BODY).encode()), BODY)
        with self.assertRaises(ValueError):
            mcp_batch.unpack((envelope(BODY) + '\nother').encode())

    def test_large_spill_and_replay_after_cleanup(self):
        with patch.object(Path, 'home', return_value=self.root):
            path = self.root / '.gigacode/tmp/abc/tool-results/req.txt'
            path.parent.mkdir(parents=True)
            raw = envelope('a' * 160000).encode()
            path.write_bytes(raw)
            pointer = f'<persisted-output>\nFull output saved to: {path}\nFull output sha256: {sha(raw)}'
            self.results.append(pointer)
            receipt, count = self.batch().one('large', CALL, len)
            self.assertEqual(count, 160000)
            path.unlink()
            self.assertEqual(self.batch().one('large', CALL, len), (receipt, count))
            (self.out / receipt['attempt'] / 'spill').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                self.batch().one('large', CALL, len)
            self.assertEqual(len(self.calls), 1)

    def test_spill_must_match_call_location_and_hash(self):
        with patch.object(Path, 'home', return_value=self.root):
            for name in ('other.txt', 'req.txt', '../req.txt'):
                path = self.root / '.gigacode/tmp/abc/tool-results' / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'unexpected')
                body = f'<persisted-output>\nFull output saved to: {path}\nFull output sha256: {sha(b"x")}'
                with self.assertRaises(ValueError):
                    mcp_batch.original(body, 'req', self.out / 'spill')
                self.assertFalse((self.out / 'spill').exists())

    def test_denial_stops_queue(self):
        self.results.append(dict(permission_denials=['no']))
        with self.assertRaises(ValueError):
            self.batch().collect([('one', CALL, len), ('two', CALL, len)])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.events[-1]['problems'], {'one': 'denied'})

    def test_timeout_fresh_session_and_resume_missing_page_only(self):
        self.decisions.extend(['retry', 'retry'])
        self.results.extend([dict(timed_out=True), BODY.replace('False', 'True'),
                             dict(timed_out=True), dict(timed_out=True)])
        with self.assertRaises(ValueError):
            release.collect_history(self.batch(), TOOL, {'ABC-1': ['FE']})
        self.assertEqual(len(self.calls), 4)
        self.results.append(BODY.replace('page 0', 'page 1'))
        result = release.collect_history(self.batch(), TOOL, {'ABC-1': ['FE']})
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(len(result[0]['pages']), 2)
        self.assertEqual(result[0]['pages'][1]['call']['arguments']['page'], 1)
        self.assertEqual(len(set(self.calls)), 5)

    def test_corrupt_or_wrong_page_not_accepted(self):
        for body in (BODY.replace('1 entry', '2 entries'), 'ok', BODY.replace('page 0', 'page 1')):
            with self.assertRaises(ValueError):
                release.history(body, 0)

    def test_duplicate_or_partial_cards_not_accepted(self):
        for keys in [['ABC-1'], ['ABC-1', 'ABC-1'], ['ABC-1', 'ABC-3']]:
            text = json.dumps([dict(key=k, status='ok') for k in keys])
            with self.assertRaises(ValueError):
                release.cards(text, ['ABC-1', 'ABC-2'])

    def test_resume_blocked_by_configuration(self):
        with patch.object(release, 'command', return_value=dict(must_stop=True)) as run:
            with self.assertRaises(ValueError):
                release.preview(self.root, RELEASE, RUN)
            run.assert_called_once_with(self.root, 'trackerctl.py', 'config-status')

    def test_wrong_run_or_applied_stops_before_preview(self):
        for change in (dict(run_id='another'), dict(application_state=dict(state='applied'))):
            run, _ = fixtures()
            with patch.object(release, 'command', side_effect=[dict(status='tracker-config-ready', must_stop=False),
                                                              dict(run, **change)]) as command:
                with self.assertRaises(ValueError):
                    release.preview(self.root, RELEASE, RUN)
                self.assertEqual(command.call_count, 2)

    def test_export_import_bound_to_file_and_actual_query(self):
        payload = json.dumps([dict(key='ABC-1', status='done')])
        raw = envelope(payload).encode()
        path = self.root / 'old.json'
        path.write_bytes(raw)
        journal = self.root / 'old.jsonl'
        request = dict(name=TOOL, arguments=dict(query=release.query(['ABC-1'])))
        output = f'<persisted-output>\nFull output sha256: {sha(raw)}'
        parts = [dict(functionCall=dict(id='test', name='tool_call', args=request)),
                 dict(functionResponse=dict(id='test', name='tool_call', response=dict(output=output)))]
        journal.write_text(json.dumps(dict(sessionId='s', cwd=str(self.root), message=dict(parts=parts),
                                           timestamp='2026-01-01T00:00:00Z')))
        def load(keys):
            return release.previous_exports(journal, 's', self.root, TOOL, keys, self.root, self.out)
        self.assertEqual(load({'ABC-2'}), [])
        item, = load({'ABC-1'})
        self.assertEqual(item['sha256'], sha(payload.encode()))
        path.write_bytes(b'different')
        self.assertEqual(load({'ABC-1'}), [])

    def test_changed_request_or_receipt_prevents_reuse(self):
        self.results.append(BODY)
        receipt, _ = self.batch().one('read', CALL, len)
        with self.assertRaises(ValueError):
            self.batch().one('read', dict(CALL, arguments={}), len)
        (self.out / receipt['attempt'] / 'response').write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            self.batch().one('read', CALL, len)
        self.assertEqual(len(self.calls), 1)

    @unittest.skipUnless(os.name == 'posix', 'fixture uses executable shebang')
    def test_cli_reuses_complete_run_and_keeps_history_review_open(self):
        scripts = self.out / 'scripts'
        scripts.mkdir()
        run, data = fixtures()
        (scripts / 'trackerctl.py').write_text("import sys,json\nprint(json.dumps(" + repr({
            'config-status': dict(status='tracker-config-ready', must_stop=False),
            'resume': run, 'release-preview': data}) + "[sys.argv[1]]))")
        (scripts / 'workspace.py').write_text("print('docs')")
        cli = self.root / 'gigacode'
        cli.write_text("""#!/usr/bin/env python3
import sys, json, uuid
from pathlib import Path
with (Path.home() / 'calls').open('a') as f:
    f.write('call\\n')
p = json.loads(sys.stdin.buffer.read().decode().splitlines()[-1])
if 'packet' in p:
    p = p['packet']
    if p['role'] == 'plan':
        result = dict(jobs=1, parts=[dict(id='A', goal='Compare', check='Verify', sources=p['sources'])])
    elif p['role'] == 'read':
        result = dict(answer='Compared', references=[
            dict(path=k,line=1,quote=v[0][1][:10]) for k,v in p['files'].items()])
    else:
        result = dict(checks=dict(A=dict(passed=True, reason='ok')),summary='verified'*300)
    text = json.dumps(result)
else:
    if 'linkedUnitsOf' in p['arguments'].get('query', ''):
        value = json.dumps([dict(key='ABC-2', status='new')])
    else:
        value = ('History (1 entry, page 0, has_next: False)\\n- **event**' if 'key' in p['arguments']
             else json.dumps([dict(key='ABC-1',status='done')]))
    for item in (dict(type='tool_use', name='tool_call', id='id', input=p),
                 dict(type='tool_result', tool_use_id='id', content=value)):
        print(json.dumps(dict(message=dict(content=[item]))))
    text='OK'
print(json.dumps(dict(type='result', subtype='success', session_id=uuid.uuid4().hex, result=text)))
""")
        cli.chmod(0o700)
        env = dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / 'state'),
                   PATH=str(self.root) + os.pathsep + os.environ['PATH'])
        first = ['--release', RELEASE, '--run-id', RUN, '--cards-read', TOOL,
                 '--relation', 'Contains', '--history-read', 'mcp__demo__history']
        for options in (first, ['--resume']):
            result = subprocess.run([sys.executable, str(Path(__file__).with_name('sdd')), 'release-read',
                                     'demo', *options], env=env, cwd=self.out,
                                    timeout=45, capture_output=True, encoding='utf-8')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads(result.stdout.splitlines()[-1])
            self.assertEqual(report['status'], 'comparison_reviewed')
            self.assertFalse(report['history_reviewed'])
            self.assertEqual(report['next_action'], 'verify-membership')
            lines = list(map(json.loads, result.stdout.splitlines()))
            membership, = [line for line in lines if line['status'] == 'membership_observed']
            self.assertEqual(membership['new_keys'], ['ABC-2'])
            self.assertEqual(membership['not_returned'], ['ABC-1'])
            self.assertEqual(report['summary'], 'verified' * 300)
            self.assertEqual(len((self.root / 'calls').read_text().splitlines()), 6)
