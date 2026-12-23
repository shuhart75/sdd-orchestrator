"""Independent v2 runtime, including the denied-draft migration and receipt checks."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import lead
import lead_store
import transport
from lead_mcp import Server
from v2 import cli, engine, store
from v2.execution import execution
from v2.protocol import decision

DRAFT = 'answer\nSDD DRAFT'
OK = 'verified\nSDD APPROVE'
SCRIPT = r"""
import sys,os,json
data = json.loads(sys.stdin.buffer.read().decode().splitlines()[-1])
assert sys.argv[sys.argv.index('--approval-mode')+1]=='plan'
assert os.environ['SDD_LEAD_CHILD']
sid, mode, text = sys.argv[1:4]
def emit(**kw):
    print(json.dumps(dict(session_id=sid, **kw)),flush=True)
emit(type='system',subtype='init')
if mode == 'read_diff':
    proposal = data['proposal']
    name = proposal.get('full_diff_file') or proposal['since_review']['diff_file']
    path = proposal['read_paths'][name]
    assert os.path.isabs(path)
    emit(type='assistant',message={'content':[dict(type='tool_use',id='patch',name='read_file',input={'file_path':path})]})
    with open(path, encoding='utf-8') as f:
        emit(type='user',message={'content':[dict(type='tool_result',tool_use_id='patch',content=f.read())]})
summary = data.get('candidate', {}).get('summary_file')
if summary and mode != 'skip_summary':
    summary = data['proposal']['read_paths'][summary]
    emit(type='assistant',message={'content':[dict(type='tool_use',id='summary',name='read_file',input={'file_path':summary})]})
    with open(summary, encoding='utf-8') as f:
        emit(type='user',message={'content':[dict(type='tool_result',tool_use_id='summary',content=f.read())]})
if mode=='retry_path':
    name=data['proposal']['file']
    path=data['proposal']['read_paths'][name]
    assert os.path.isabs(path) and os.path.isfile(path)
    for idx, arg in [('relative',name),('absolute',path)]:
        emit(type='assistant',message={'content':[dict(type='tool_use',id=idx,name='read_file',input={'file_path':arg})]})
        error=idx=='relative'
        body='Path must be absolute: private details' if error else 'private content'
        emit(type='user',message={'content':[dict(type='tool_result',tool_use_id=idx,is_error=error,content=body)]})
if mode in ('deny','pending'):
    emit(type='assistant',message={'content':[dict(type='tool_use',id='t',name='run_shell_command')]})
if mode=='deny':
    emit(type='user',message={'content':[dict(type='tool_result',tool_use_id='t',is_error=True,content='permission denied')]})
if mode=='truncated':
    emit(type='assistant',message={'content':[dict(type='text',text=text)]})
else:
    emit(type='result',subtype='success',result=text,permission_denials=[dict(tool_name='run_shell_command',tool_use_id='t')] if mode=='deny' else [])
if mode=='bad_exit':
    sys.exit(1)
"""


class Runtime(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = Path(work.name).resolve()
        self.project = self.home / 'проект с пробелами'
        self.project.mkdir()
        self.data = self.home / 'data'
        self.calls = []
        self.script = {}
        self.barrier = None
        self.hook = None
        for mod in (engine, store, lead, lead_store):
            self.mock(mod, 'app_root', return_value=self.data)
        for mod in (engine, lead):
            self.mock(mod, 'find_cli', return_value=sys.executable)
            self.mock(mod, 'run_session', side_effect=self.session)
        # Scripted replies need no one-second backoff. Keep deadlines, polling and the
        # transport's own clock real. Never replace time.sleep for other modules.
        clock = self.mock(engine, 'time', wraps=time)
        clock.sleep.side_effect = lambda seconds: None if seconds == 1 else time.sleep(seconds)
        self.launch = self.mock(engine, 'launch_process')
        self.mock(lead, 'launch_process')
        self.path = store.folder(self.project, 'demo')

    def mock(self, mod, attr, **opts):
        obj = patch.object(mod, attr, **opts)
        self.addCleanup(obj.stop)
        return obj.start()

    def session(self, cli, cwd, text, path, **kw):
        self.calls.append(json.loads(text.splitlines()[-1]))
        number = int(path.name.split('-')[-1]) if path.name.startswith('turn-') else 0
        answer = self.script[number]
        if isinstance(answer, str):
            answer = (answer, 'ok')
        body, mode, *sid = answer
        if self.hook:
            self.hook(number)
        return transport.run_session(
            [*cli, '-c', SCRIPT, sid[0] if sid else f'id{number}', mode, body],
            cwd,
            text,
            path,
            **kw,
        )

    def start(self, **kw):
        return engine.start(self.project, 'demo', goal='read', criteria=['verify'], **kw)

    def run_steps(self, *steps):
        _req, state = store.load(self.path)
        self.script.update(dict(enumerate(steps, state['count'] + 1)))
        engine.worker(self.project, 'demo', state['binding'], state['generation'])
        return store.snapshot(self.project, 'demo', report=True)

    def test_denied_draft_reaches_reviewer_and_verified_correction(self):
        self.start()
        result = self.run_steps((DRAFT, 'deny'), 'bad fact\nSDD REVISE', 'fixed\nSDD DRAFT', OK)
        self.assertTrue(result['review_passed'])
        self.assertEqual('fixed', result['answer'])
        self.assertEqual('review', self.calls[1]['role'])
        self.assertTrue(self.calls[1]['candidate']['denials'])
        self.assertEqual('bad fact', self.calls[2]['history'][-1]['text'])
        self.assertEqual(1, len(result['warnings']))
        self.assertEqual([], list(self.project.iterdir()))

    def legacy(self):
        self.script[0] = (DRAFT, 'deny')
        lead.start(self.project, 'old', 'read', (), criteria=['verify'])
        path, _, state = lead_store.load(self.project, 'old')
        lead.worker(self.project, 'old', state['binding'])
        self.assertEqual('partial', lead_store.load(self.project, 'old')[2]['status'])
        return path

    def test_import_starts_at_review_never_rewrites_original(self):
        path = self.legacy()
        before = {p: p.read_bytes() for p in path.rglob('*') if p.is_file()}
        engine.start(self.project, 'demo', source='old', label='control-1')
        out = self.run_steps(OK)
        self.assertEqual(1, out['sessions'])
        self.assertTrue(out['review_passed'])
        self.assertEqual('review', self.calls[-1]['role'])
        self.assertEqual('denied', self.calls[-1]['candidate']['original_status'])
        server = Server(self.project, True, True)
        self.assertEqual(0, server.call('v2_handoff', {'key': 'demo'})['answer_id'])
        self.assertEqual('answer', server.call('v2_result', {'key': 'demo', 'id': 0})['text'])
        self.assertEqual(before, {p: p.read_bytes() for p in path.rglob('*') if p.is_file()})

    def test_tampered_legacy_is_not_imported(self):
        path = self.legacy()
        (path / 'session-control-1' / 'stdout.jsonl').write_bytes(b'wrong')
        with self.assertRaises(ValueError):
            engine.start(self.project, 'demo', source='old', label='control-1')
        self.launch.assert_not_called()

    def test_tampered_review_cannot_be_reported(self):
        self.start()
        self.run_steps(DRAFT, OK)
        (self.path / 'turn-2' / 'stdout.jsonl').write_bytes(b'wrong')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)

    def test_incomplete_approval_never_passes(self):
        for mode in ('truncated', 'pending', 'bad_exit'):
            with self.subTest(mode=mode):
                engine.start(self.project, mode, goal='read', criteria=['verify'], turns=2)
                self.path = store.folder(self.project, mode)
                _req, state = store.load(self.path)
                self.script = {1: DRAFT, 2: (OK, mode)}
                engine.worker(self.project, mode, state['binding'], state['generation'])
                out = store.snapshot(self.project, mode, report=True)
                self.assertFalse(out['review_passed'])
                self.assertEqual('turns_exhausted', out['status'])

    def test_self_review_never_passes(self):
        self.start(turns=2)
        result = self.run_steps(DRAFT, (OK, 'ok', 'id1'))
        self.assertFalse(result['review_passed'])
        self.assertTrue(store.load(self.path)[1]['receipts']['2']['reused'])

    def test_free_text_and_partial_answer_reach_recovery(self):
        self.start()
        result = self.run_steps('no marker', ('half', 'truncated'), DRAFT, OK)
        self.assertTrue(result['review_passed'])
        engine.time.sleep.assert_called_once_with(1)
        self.assertEqual('no marker', self.calls[1]['history'][0]['text'])
        self.assertEqual('half', self.calls[2]['history'][1]['text'])

    def test_nested_control_and_parallel_read(self):
        barrier = threading.Barrier(2, timeout=10)
        self.hook = lambda n: barrier.wait() if n in (3, 4) else None
        self.start(jobs=2)
        result = self.run_steps(
            'A\nSDD DELEGATE',
            'B\nC\nSDD READ',
            ('denied source', 'deny'),
            'other source',
            DRAFT,
            OK,
            DRAFT,
            OK,
        )
        self.assertTrue(result['review_passed'])
        self.assertEqual(['read', 'read'], sorted(c['role'] for c in self.calls[2:4]))
        self.assertEqual('A', self.calls[5]['task'])
        self.assertEqual('APPROVE', self.calls[6]['history'][-1]['action'])
        self.assertTrue(self.calls[6]['root'])
        self.assertEqual(8, result['sessions'])

    def test_child_question_returns_to_parent(self):
        self.start()
        out = self.run_steps('A\nSDD DELEGATE', 'which?\nSDD ASK', DRAFT, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual('ASK', self.calls[2]['history'][-1]['action'])

    def test_checkpoint_and_fetch(self):
        self.start()
        out = self.run_steps('x' * 13000 + '\nSDD CHECKPOINT', '1 12000\nSDD FETCH', DRAFT, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(1000, len(self.calls[2]['requested']['text']))

    def test_command_cas_reconnect_and_duplicate(self):
        self.start()
        q = self.run_steps('choose\nSDD ASK')
        self.assertEqual('choose', q['question'])
        with self.assertRaises(ValueError):
            engine.send(self.project, 'demo', 'answer', 1, 'no')
        args = (self.project, 'demo', 'answer', q['last_seq'], 'B')
        self.assertFalse(engine.send(*args)['duplicate'])
        self.assertTrue(engine.send(*args)['duplicate'])
        self.assertEqual(2, self.launch.call_count)
        result = self.run_steps(DRAFT, OK)
        self.assertTrue(result['review_passed'])
        self.assertEqual('B', self.calls[-1]['messages'][0]['text'])

    def test_message_before_approval_invalidates_candidate(self):
        def update(number):
            if number == 2:
                info = store.snapshot(self.project, 'demo')
                engine.send(self.project, 'demo', 'message', info['last_seq'], 'also check B', True)

        self.hook = update
        self.start()
        out = self.run_steps(DRAFT, OK, 'fixed\nSDD DRAFT', OK)
        self.assertEqual('fixed', out['answer'])
        self.assertEqual(1, out['dispatched_through'])

    def test_pause_resume_and_cancel(self):
        first = self.start()
        engine.send(self.project, 'demo', 'pause', first['last_seq'])
        paused = self.run_steps()
        self.assertEqual('paused', paused['status'])
        resumed = engine.send(self.project, 'demo', 'resume', paused['last_seq'])
        engine.send(self.project, 'demo', 'cancel', resumed['last_seq'])
        self.assertEqual('cancelled', store.snapshot(self.project, 'demo')['status'])

    def test_mcp_requires_both_grants_and_excludes_children(self):
        args = {'key': 'demo', 'goal': 'read', 'criteria': ['verify']}
        for flags in ((True, False), (False, True), (False, False)):
            with self.assertRaises(ValueError):
                Server(self.project, *flags).call('v2_run', args)
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'):
            self.assertEqual([], Server(self.project, True, True).tools)
            with self.assertRaises(ValueError):
                self.start()
        self.start()
        self.run_steps(DRAFT, OK)
        server = Server(self.project, True, True)
        self.assertTrue(server.call('v2_status', {'key': 'demo', 'report': True})['review_passed'])
        self.assertEqual('demo', server.call('v2_inbox', {})[0]['key'])
        self.assertEqual([], Server(self.home, True, True).call('v2_inbox', {}))
        with self.assertRaises(ValueError):
            server.call('v2_run', dict(args, project='outside'))

    def test_request_dedup_and_scope(self):
        self.start()
        self.start()
        self.launch.assert_called_once()
        with self.assertRaises(ValueError):
            self.start(jobs=1)
        with self.assertRaises(ValueError):
            store.folder(self.project, '../bad')
        self.assertEqual([], store.inbox(self.home))

    def test_invalid_decisions_do_not_start_jobs(self):
        for text in ('SDD APPROVE', 'x\nSDD READ\nSDD DRAFT', 'x\nSDD APPROVE'):
            self.assertIsNone(decision('control', text)[0])

    def test_controller_can_block_after_permission_denial(self):
        self.start()
        result = self.run_steps(('missing source\nSDD BLOCKED', 'deny'))
        self.assertEqual('blocked', result['status'])
        self.assertEqual('missing source', result['last_response'])
        self.assertFalse(result['review_passed'])

    def test_denied_independent_review_is_preserved(self):
        self.start()
        out = self.run_steps(DRAFT, ('unverified\nSDD REVISE', 'deny'), 'better\nSDD DRAFT', OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual('unverified', self.calls[-1]['history'][1]['text'])
        self.assertTrue(self.calls[-1]['history'][1]['denials'])

    def test_interrupted_owner_resumes_without_reusing_turn_directory(self):
        self.start()
        req, state = store.load(self.path)
        state['status'] = 'running'
        engine.dispatch(self.path, req, state)
        store.checkpoint(self.path, state, 'dispatched')
        folder = store.attempts(self.path, 1)
        folder.mkdir()
        (folder / 'stdout.jsonl').write_bytes(b'partial')
        info = store.snapshot(self.project, 'demo')
        self.assertEqual('interrupted', info['status'])
        engine.send(self.project, 'demo', 'resume', info['last_seq'])
        result = self.run_steps(DRAFT, OK)
        self.assertTrue(result['review_passed'])
        self.assertEqual(b'partial', (folder / 'stdout.jsonl').read_bytes())

    def test_deadline_prevents_dispatch(self):
        self.start(budget=1)
        with patch.object(engine, 'remaining', return_value=0):
            result = self.run_steps()
        self.assertEqual('budget_exhausted', result['status'])
        self.assertEqual([], self.calls)

    def test_prefilled_queue_refills_before_slow_sibling_and_never_duplicates(self):
        third_started = threading.Event()
        slow_saw_refill = []

        def overlap(number):
            if number == 1:
                slow_saw_refill.append(third_started.wait(10))
            if number == 3:
                third_started.set()

        self.hook = overlap
        opts = {'read_tasks': ['A', 'B', 'C'], 'jobs': 2, 'turns': 5}
        self.start(**opts)
        self.start(**opts)
        self.launch.assert_called_once()
        with self.assertRaises(ValueError):
            self.start(read_tasks=['C', 'B', 'A'], jobs=2, turns=5)
        out = self.run_steps('one', 'two', 'three', DRAFT, OK)
        self.assertEqual([True], slow_saw_refill)
        self.assertTrue(out['review_passed'])
        self.assertEqual(['A', 'B', 'C'], sorted(i['task'] for i in self.calls[:3]))
        self.assertEqual(['control', 'review'], [i['role'] for i in self.calls[3:]])
        self.assertEqual([1, 2, 3], sorted(i['id'] for i in self.calls[3]['history']))
        batches = [e['tasks'] for e in out['events'] if e['event'] == 'dispatched']
        self.assertEqual([[1, 2], [3], [4], [5]], [[i['id'] for i in b] for b in batches])

    def test_model_can_queue_more_reads_than_jobs(self):
        self.start(jobs=1)
        out = self.run_steps('A\nB\nC\nSDD READ', 'one', 'two', 'three', DRAFT, OK)
        self.assertEqual(['A', 'B', 'C'], [i['task'] for i in self.calls[1:4]])
        self.assertTrue(out['review_passed'])

    def test_report_does_not_count_workers_from_prose_or_jobs_limit(self):
        self.start(jobs=3)
        result = self.run_steps(
            'not parsed',
            'three workers checked files\nSDD DRAFT',
            'no evidence\nSDD REVISE',
            DRAFT,
            OK,
        )
        first_review = self.calls[2]['execution']
        self.assertEqual(0, first_review['read_sessions'])
        self.assertEqual(0, first_review['observed_read_peak'])
        self.assertTrue(result['review_passed'])
        self.assertEqual({'control': 3, 'review': 2}, result['execution']['sessions_by_role'])
        self.assertEqual([1, 2, 3, 4, 5], [r['id'] for r in result['execution']['attempts']])
        self.assertEqual(4, result['execution']['attempts'][-1]['target'])

    def test_preflight_question_then_fan_out_with_immutable_boundaries(self):
        client = Server(self.project, True, True)
        options = {
            'goal': 'read',
            'criteria': ['verify'],
            'key': 'demo',
            'read_tasks': ['a', 'b', 'c'],
            'preflight': 'confirm local inputs',
            'restrictions': ['No external tools'],
            'facts': ['First delivery confirmed'],
        }
        with patch(
            'v2.mcp.start',
            side_effect=lambda project, wait_ready, **kw: engine.start(project, **kw),
        ):
            client.call('v2_run', options)
        result = self.run_steps('which version?\nSDD ASK')
        self.assertEqual('question', result['status'])
        self.assertEqual(1, result['sessions'])
        self.assertEqual('preflight', self.calls[0]['role'])
        self.assertEqual(['a', 'b', 'c'], self.calls[0]['read_tasks'])
        self.assertEqual(0, result['execution']['read_sessions'])
        info = client.call('v2_handoff', {'key': 'demo'})
        self.assertEqual(options['restrictions'], info['boundaries']['restrictions'])
        self.assertNotIn('attempts', info['execution'])
        client.call(
            'v2_control',
            {'key': 'demo', 'action': 'answer', 'text': 'version B', 'after': info['last_seq']},
        )
        out = self.run_steps('B available\nSDD PROCEED', 'one', 'two', 'three', DRAFT, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(2, out['preflight_id'])
        self.assertEqual('preflight', self.calls[1]['role'])
        self.assertEqual(3, self.calls[-1]['execution']['usable_reads'])
        for packet in self.calls:
            self.assertEqual(info['boundaries'], packet['boundaries'])
            self.assertFalse(packet['boundaries']['writes_authorized'])
            if packet['role'] != 'preflight':
                self.assertEqual('B available', packet['preflight_result']['text'])
        with self.assertRaises(ValueError):
            engine.start(self.project, **{**options, 'restrictions': ['New scope']})

    def test_preflight_never_accepts_review_or_unfinished_proceed(self):
        self.start(turns=6, preflight='check', read_tasks=['A'])
        out = self.run_steps(OK, ('go\nSDD PROCEED', 'pending'), 'no access\nSDD BLOCKED')
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertEqual(['preflight'] * 3, [c['role'] for c in self.calls])
        self.assertIsNone(out['preflight_id'])

    def test_updated_instruction_invalidates_in_flight_preflight(self):
        def supersede(number):
            if number == 1:
                seq = store.snapshot(self.project, 'demo')['last_seq']
                engine.send(self.project, 'demo', 'message', seq, 'new source')

        self.hook = supersede
        self.start(preflight='check', read_tasks=['A'])
        out = self.run_steps('go\nSDD PROCEED', 'recheck\nSDD PROCEED', 'read', DRAFT, OK)
        self.assertEqual(
            ['preflight', 'preflight', 'read', 'control', 'review'], [c['role'] for c in self.calls]
        )
        self.assertEqual(1, out['execution']['read_sessions'])
        self.assertEqual(2, out['preflight_id'])
        self.assertTrue(out['execution']['attempts'][0]['superseded'])

    def test_invalid_boundaries_or_short_preflight_budget_do_not_start(self):
        for kw in [
            {'facts': 'string'},
            {'restrictions': ['']},
            {'preflight': ' '},
            {'preflight': 'check', 'read_tasks': ['A'], 'turns': 3},
            {'facts': ['x' * 4001]},
        ]:
            with self.subTest(kw=list(kw)), self.assertRaises(ValueError):
                self.start(**kw)
        self.launch.assert_not_called()

    def test_observed_overlap_distinguishes_legacy_reused_and_missing(self):
        def measure(*intervals):
            data = {}
            for n, span in enumerate(intervals, 1):
                data[str(n)] = {
                    'id': n,
                    'role': 'read',
                    'node': n,
                    'session': str(n),
                    'complete': True,
                }
                if span:
                    data[str(n)].update(generation=span[0], live_ns=span[1:])
            data['0'] = {'id': 0}
            data['x'] = {'id': 99, 'role': 'read', 'node': 99, 'session': '1', 'reused': True}
            return execution({'jobs': 3}, {'receipts': data, 'count': len(data) - 1})

        self.assertIsNone(measure(None)['observed_read_peak'])
        self.assertEqual(1, measure((1, 1, 2), (1, 2, 4), (2, 1, 4))['observed_read_peak'])
        info = measure((1, 2, 10), (1, 3, 9), (1, 4, 8), None)
        self.assertEqual(3, info['observed_read_peak'])
        self.assertEqual(4, info['read_sessions'])
        self.assertEqual(3, info['timed_reads'])

    def test_cli_downloads_unique_report_no_console_dump_or_rerun(self):
        self.start(preflight='check', restrictions=['No writes'], facts=['known'])
        self.run_steps('yes\nSDD PROCEED', DRAFT, OK)
        with (
            patch.object(cli.sys, 'stdout'),
            patch.object(cli.Path, 'cwd', return_value=self.project),
            patch.object(cli.Path, 'home', return_value=self.home),
            patch.object(cli, 'output') as emit,
        ):
            cli.main(
                [
                    'run',
                    'demo',
                    '--goal',
                    'read',
                    '--criterion',
                    'verify',
                    '--restriction',
                    'No writes',
                    '--fact',
                    'known',
                    '--preflight',
                    'check',
                    '--downloads',
                ]
            )
            cli.main(['report', 'demo', '--downloads'])
            self.assertEqual(2, emit.call_count)
            names = set()
            for args, _ in emit.call_args_list:
                self.assertNotIn('answer', args[0])
                name = Path(args[0]['report'])
                names.add(name)
                self.assertEqual(self.home / 'Downloads', name.parent)
                result = json.loads(name.read_text(encoding='utf-8'))
                self.assertEqual('answer', result['answer'])
                self.assertTrue(result['review_passed'])
            self.assertEqual(2, len(names))
        self.launch.assert_called_once()

    def test_controller_keeps_room_for_review(self):
        self.start(jobs=1, turns=3)
        out = self.run_steps('over budget\nSDD READ', DRAFT, OK)
        self.assertTrue(out['review_passed'])
        self.assertIn('recovery', self.calls[1]['history'][0])
        self.assertEqual(['control', 'control', 'review'], [i['role'] for i in self.calls])

    def test_cancel_drains_parallel_readers_without_starting_queue(self):
        both = threading.Barrier(2, timeout=10)
        created = []

        def cancel(project, path, entry, prompt, stop):
            created.append(entry['id'])
            both.wait()
            if entry['id'] == 1:
                seq = store.snapshot(project, 'demo')['last_seq']
                engine.send(project, 'demo', 'cancel', seq)
            both.wait()
            return {'complete': True, 'text': 'late result'}

        self.start(jobs=2, read_tasks=['A', 'B', 'C'])
        with patch.object(engine, 'execute', side_effect=cancel):
            out = self.run_steps()
        self.assertEqual([1, 2], sorted(created))
        self.assertEqual('cancelled', out['status'])
        self.assertFalse(out['review_passed'])
        _, state = store.load(self.path)
        self.assertFalse(state['active'])
        self.assertEqual(2, len(state['receipts']))
        self.assertFalse(any(i['complete'] for i in state['receipts'].values()))

    def test_cli_and_mcp_share_read_queue_and_small_reports(self):
        def invoke(*args):
            with (
                patch.object(cli.sys, 'stdout'),
                patch.object(cli.Path, 'cwd', return_value=self.project),
                patch.object(cli, 'output') as output,
            ):
                cli.main(list(args))
                return output.call_args.args[0]

        info = invoke(
            'run',
            'demo',
            '--goal',
            'read',
            '--criterion',
            'verify',
            '--read',
            'A',
            '--read',
            'B',
            '--brief',
        )
        self.assertEqual(0, info['warning_count'])
        self.run_steps('first', 'second', DRAFT, OK)
        server = Server(self.project, True, True)
        again = server.call(
            'v2_run',
            {'key': 'demo', 'goal': 'read', 'criteria': ['verify'], 'read_tasks': ['A', 'B']},
        )
        self.assertEqual('reviewed', again['status'])
        self.launch.assert_called_once()
        info = invoke('handoff', 'demo')
        self.assertEqual([1, 2], sorted(r['id'] for r in info['recent_reads']))
        self.assertNotIn('events', invoke('status', 'demo', '--brief'))
        self.assertEqual(
            'irs', invoke('result', 'demo', '1', '--offset', '1', '--limit', '3')['text']
        )
        revision = invoke(
            'note', 'demo', '--after', str(info['last_seq']), '--revision', '0', 'next'
        )
        self.assertEqual(1, revision['revision'])
        self.assertEqual('next', server.call('v2_handoff', {'key': 'demo'})['lead_note']['text'])

    def test_pending_work_is_not_dispatched_while_pausing(self):
        def pause(number):
            if number == 1:
                seq = store.snapshot(self.project, 'demo')['last_seq']
                engine.send(self.project, 'demo', 'pause', seq)

        self.hook = pause
        self.start(jobs=1, read_tasks=['A', 'B'])
        paused = self.run_steps('first')
        self.assertEqual('paused', paused['status'])
        self.assertEqual(1, len(self.calls))
        engine.send(self.project, 'demo', 'resume', paused['last_seq'])
        result = self.run_steps('second', DRAFT, OK)
        self.assertTrue(result['review_passed'])
        self.assertEqual('B', self.calls[1]['task'])
        self.assertTrue(self.calls[2]['history'][0]['complete'])

    def test_invalid_initial_read_tasks_are_rejected(self):
        for tasks in ('single', [], [None], ['  '], ['a', 'b']):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                self.start(turns=3, read_tasks=tasks)
        self.launch.assert_not_called()

    def test_review_can_ask_lead_for_unavailable_observation(self):
        self.start()
        waiting = self.run_steps(DRAFT, ('Need status\nSDD ASK', 'deny'))
        self.assertEqual('question', waiting['status'])
        self.assertFalse(waiting['review_passed'])
        lead_client = Server(self.project, True, True)
        info = lead_client.call('v2_handoff', {'key': 'demo'})
        self.assertEqual('review', info['last_result']['role'])
        self.assertEqual('Need status', info['question'])
        lead_client.call(
            'v2_control',
            {'key': 'demo', 'after': info['last_seq'], 'action': 'answer', 'text': 'clean'},
        )
        out = self.run_steps('confirmed\nSDD DRAFT', OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual('clean', self.calls[2]['messages'][0]['text'])
        self.assertEqual('confirmed', self.calls[-1]['candidate']['text'])

    def test_checkpoint_keeps_fetch_and_discards_duplicate_body(self):
        self.start()
        out = self.run_steps(
            'A\nSDD READ',
            ('large source', 'deny'),
            'summary\nSDD CHECKPOINT',
            '2 6\nSDD FETCH',
            DRAFT,
            OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertNotIn('large source', json.dumps(self.calls[3]))
        self.assertTrue(self.calls[3]['history'][1]['archived'])
        self.assertEqual('source', self.calls[4]['requested']['text'])
        self.assertTrue(self.calls[4]['requested']['denials'])
        self.assertEqual('answer', self.calls[-1]['candidate']['text'])

    def test_checkpoint_keeps_open_review_and_question(self):
        self.start()
        waiting = self.run_steps(DRAFT, 'fix the table\nSDD REVISE', 'which source?\nSDD ASK')
        engine.send(self.project, 'demo', 'answer', waiting['last_seq'], 'second')
        out = self.run_steps('summary\nSDD CHECKPOINT', 'fixed\nSDD DRAFT', OK)
        self.assertTrue(out['review_passed'])
        history = self.calls[-1]['history']
        self.assertTrue(history[0]['archived'])
        self.assertEqual('fix the table', history[1]['text'])
        self.assertEqual('which source?', history[2]['text'])
        self.assertEqual('second', self.calls[-1]['messages'][0]['text'])

    def test_handoff_is_private_versioned_and_does_not_change_review_or_mail(self):
        self.start()
        out = self.run_steps((DRAFT, 'deny'), OK)
        state = (self.path / 'state.json').read_bytes()
        first = Server(self.project, True, True)
        info = first.call('v2_handoff', {'key': 'demo'})
        self.assertNotIn('answer', info)
        self.assertEqual(1, info['warning_count'])
        self.assertTrue(info['review_passed'])
        self.assertEqual((1, 2), (info['answer_id'], info['review_id']))
        params = {'key': 'demo', 'revision': 0, 'after': info['last_seq'], 'text': 'next step'}
        self.assertFalse(first.call('v2_note', params)['duplicate'])
        second = Server(self.project, True, True)
        self.assertTrue(second.call('v2_note', params)['duplicate'])
        for change in [
            {'text': 'stale'},
            {'after': 9999, 'revision': 1},
            {'revision': True},
            {'text': 'x' * 3001},
            {'after': 0},
            {'text': ' '},
        ]:
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                second.call('v2_note', {**params, **change})
        seen = second.call('v2_handoff', {'key': 'demo'})
        self.assertEqual('next step', seen['lead_note']['text'])
        self.assertEqual(1, seen['revision'])
        self.assertEqual(0, seen['message_count'])
        self.assertEqual(out['last_seq'], seen['last_seq'])
        self.assertEqual(state, (self.path / 'state.json').read_bytes())
        self.assertEqual(1, self.launch.call_count)
        self.assertFalse(list(self.project.iterdir()))
        with self.assertRaises(ValueError):
            Server(self.project, True, False).call('v2_note', params)
        with self.assertRaises(OSError):
            Server(self.home, True, True).call('v2_handoff', {'key': 'demo'})
        (self.path / 'handoff.json').write_text('{"data":{},"checksum":"bad"}')
        with self.assertRaises(ValueError):
            second.call('v2_handoff', {'key': 'demo'})

    def test_receipt_pages_preserve_unicode_and_detect_tampering(self):
        self.start()
        self.run_steps('ёж🦉тый\nSDD DRAFT', OK)
        server = Server(self.project, True, True)
        args = {'key': 'demo', 'id': 1, 'limit': 3}
        part = server.call('v2_result', args)
        self.assertEqual('ёж🦉', part['text'])
        rest = server.call('v2_result', dict(args, offset=part['next_offset']))
        self.assertIsNone(rest['next_offset'])
        self.assertEqual('тый', rest['text'])
        for change in [{'id': True}, {'id': 0}, {'offset': -1}, {'limit': 8001}, {'limit': 0}]:
            with self.assertRaises(ValueError):
                server.call('v2_result', {**args, **change})
        (self.path / 'turn-1' / 'stdout.jsonl').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            server.call('v2_result', args)
        with self.assertRaises(ValueError):
            server.call('v2_handoff', {'key': 'demo'})
