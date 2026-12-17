"""Interactive leader, fake CLI with real transport and disk journals."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import lead
import lead_store as store
import transport
from controller import save
from platform_support import FileLock

CLI = r"""
import sys,json,uuid,time
assert sys.argv[sys.argv.index('--approval-mode')+1]=='plan'
request = json.loads(sys.stdin.buffer.read().decode().split('\n')[-1])
task, mode = request['task'], request['instruction']
if mode == 'slow':
    time.sleep(20)
if mode == 'tool-error':
    print(json.dumps(dict(type='user',message=dict(content=[
        dict(type='tool_result',tool_use_id='1',is_error=True,content='missing file')]))))
if mode == 'bad-stream':
    print('not JSON')
if task=='review':
    assert request['answers']
session = 'shared' if mode=='same' else uuid.uuid4().hex
text = 'answer for '+task if mode!='big' else 'ы'*20000
print(json.dumps(dict(type='result',subtype='success',session_id=session,
    result=text, permission_denials=['denied'] if mode=='deny' else [])))
if mode=='exit':
    sys.exit(2)
"""


class LeadTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'рабочая папка'
        self.project.mkdir()
        self.home = self.root / 'data'
        self.mock(lead, 'app_root', return_value=self.home)
        self.mock(store, 'app_root', return_value=self.home)
        self.mock(lead, 'find_cli', return_value=sys.executable)
        self.launch = self.mock(lead, 'launch_process')

        def run(cli, *args, **kwargs):
            return transport.run_session([*cli, '-c', CLI], *args, **kwargs)

        self.sessions = self.mock(lead, 'run_session', side_effect=run)

    def mock(self, obj, name, **kwargs):
        context = patch.object(obj, name, **kwargs)
        self.addCleanup(context.stop)
        return context.start()

    def submit(self, tasks=(('A', 'read'),), key='demo', **kwargs):
        lead.start(self.project, key, 'private goal', tasks, **kwargs)
        return store.load(self.project, key)

    def work(self, key='demo'):
        _, _, state = store.load(self.project, key)
        lead.worker(self.project, key, state['binding'])
        return store.snapshot(self.project, key)

    def command(self, *args):
        with (
            patch.object(sys, 'argv', ['lead', *args]),
            patch.object(Path, 'cwd', return_value=self.project),
            patch.object(lead, 'emit') as output,
            patch.object(sys, 'stdout'),
        ):
            lead.main()
        return output.call_args.args[0]

    def test_submit_once_and_bind(self):
        folder, _, state = self.submit()
        self.submit()
        self.launch.assert_called_once()
        with self.assertRaises(ValueError):
            self.submit([('A', 'changed')])
        with self.assertRaises(ValueError):
            lead.worker(self.project, 'demo', 'wrong')
        self.assertEqual([], store.inbox(self.root))
        self.work()
        with self.assertRaises(ValueError):
            lead.worker(self.project, 'demo', state['binding'])
        self.assertEqual(1, self.sessions.call_count)
        self.assertTrue((folder / 'session-A' / 'stdout.jsonl').is_file())
        self.assertEqual([], list(self.project.iterdir()))

    def test_invalid(self):
        for kwargs in (
            {'key': '../outside'},
            {'tasks': []},
            {'jobs': 4},
            {'budget': 0},
            {'tasks': [('a', 'one'), ('A', 'two')]},
            {'tasks': [('Review', 'dup')]},
        ):
            with self.assertRaises(ValueError):
                self.submit(**kwargs)
        self.launch.assert_not_called()

    def test_no_observer_then_watch_review_and_ack(self):
        folder, _, _ = self.submit([('A', 'read'), ('B', 'other')], review='check')
        self.assertFalse(store.inbox(self.project)[0]['needs_lead'])
        info = self.work()
        self.assertEqual('returned', info['status'])
        self.assertTrue(info['needs_lead'])
        self.assertNotIn('review_passed', info)
        self.assertEqual('delivered', info['tasks']['review'])
        prompt = (folder / 'session-review' / 'prompt.txt').read_text(encoding='utf8')
        self.assertEqual(['A', 'B'], [a['task'] for a in json.loads(prompt.splitlines()[-1])['answers']])
        self.assertEqual('answer for review', store.result(self.project, 'demo', 'review')['text'])
        with patch.object(lead, 'emit') as emit:
            lead.watch(self.project, 'demo', 3)
        rows = [c.args[0] for c in emit.call_args_list]
        self.assertEqual(list(range(4, info['last_seq'] + 1)), [row['seq'] for row in rows[:-1]])
        for value in ['answer for', 'private goal', 'prompt_hash', 'session', 'stream']:
            self.assertNotIn(value, json.dumps(rows))
        self.assertEqual(1, len(store.inbox(self.project)))
        with self.assertRaises(ValueError):
            self.command('ack', 'demo', '--after', '3')
        self.command('ack', 'demo', '--after', str(info['last_seq']))
        self.assertEqual([], store.inbox(self.project))
        self.assertEqual('private goal', self.command('brief', 'demo')['goal'])
        self.assertEqual(3, self.sessions.call_count)

    def test_denial_keeps_progress_and_only_reuses_complete_input(self):
        self.submit([('A', 'read'), ('B', 'deny')], review='check')
        info = self.work()
        self.assertEqual('partial', info['status'])
        self.assertEqual({'A': 'delivered', 'B': 'denied', 'review': 'missing_inputs'}, info['tasks'])
        self.assertTrue(store.result(self.project, 'demo', 'B', partial=True)['partial'])
        with self.assertRaises(ValueError):
            self.submit(key='bad', use=[('demo', 'B')])
        _, req, _ = self.submit(key='next', use=[('demo', 'A')])
        self.assertEqual('answer for A', req['materials'][0]['text'])
        self.work('next')
        self.assertEqual(3, self.sessions.call_count)

    def test_tool_warnings_go_to_reviewer(self):
        folder, _, _ = self.submit([('A', 'tool-error')], review='check')
        self.assertEqual('returned', self.work()['status'])
        prompt = (folder / 'session-review' / 'prompt.txt').read_text(encoding='utf8')
        self.assertEqual(1, json.loads(prompt.splitlines()[-1])['answers'][0]['tool_errors'])

    def test_bad_stream_and_failed_process(self):
        self.submit([('A', 'bad-stream'), ('B', 'exit')])
        self.assertEqual({'A': 'incomplete', 'B': 'incomplete'}, self.work()['tasks'])

    def test_reviewer_needs_fresh_session(self):
        self.submit([('A', 'same')], review='same')
        self.assertEqual('session_reused', self.work()['tasks']['review'])

    def test_tamper(self):
        folder, _, _ = self.submit()
        self.work()
        for path in [folder / 'session-A' / file for file in ['prompt.txt', 'stdout.jsonl']] + [
            folder / 'request.json'
        ]:
            old = path.read_bytes()
            path.write_bytes(old + b' ')
            with self.assertRaises(ValueError):
                store.result(self.project, 'demo', 'A')
            path.write_bytes(old)

    def test_cancel_before_launch(self):
        self.submit(review='check')
        self.command('cancel', 'demo')
        self.assertEqual('cancelled', self.work()['status'])
        self.sessions.assert_not_called()

    def test_overall_budget_includes_queue(self):
        folder, _, state = self.submit(budget=10)
        state['events'][0]['at'] -= 15
        save(folder / 'state.json', state)
        self.assertEqual('budget_exhausted', self.work()['status'])
        self.sessions.assert_not_called()

    def test_running_deadline(self):
        self.submit([('A', 'slow'), ('B', 'read')], jobs=1, budget=1)
        self.assertEqual(dict.fromkeys(['A', 'B'], 'budget_exhausted'), self.work()['tasks'])
        self.assertEqual(1, self.sessions.call_count)

    def test_silence_and_lost_owner(self):
        folder, _, state = self.submit(quiet_after=10)
        with FileLock(folder / 'owner.lock'):
            store.log_event(folder, state, 'running')
            with patch.object(time, 'time', return_value=time.time() - 100):
                store.log_event(folder, state, 'running', 'A')
            info = store.snapshot(self.project, 'demo')
            self.assertTrue(info['active']['A']['quiet'])
            self.assertFalse(info['needs_lead'])
        self.assertEqual('interrupted', store.inbox(self.project)[0]['status'])

    def test_cancel_running_and_queued(self):
        folder, _, state = self.submit([('A', 'slow'), ('B', 'read')], jobs=1, budget=25)
        thread = threading.Thread(target=lead.worker, args=(self.project, 'demo', state['binding']))
        thread.start()
        try:
            for _ in range(200):
                if (folder / 'session-A' / 'activity.json').exists():
                    break
                time.sleep(0.05)
            self.assertTrue((folder / 'session-A' / 'activity.json').exists())
        finally:
            (folder / 'cancel').touch()
            thread.join(30)
        info = store.snapshot(self.project, 'demo')
        self.assertEqual({'A': 'cancelled', 'B': 'cancelled'}, info['tasks'])
        self.assertEqual(1, self.sessions.call_count)
        self.assertTrue(self.command('result', 'demo', 'A', '--partial')['errors'])

    def test_late_owner_cannot_restart_cancelled_work(self):
        folder, _, state = self.submit()
        state['events'][0]['at'] -= 61
        save(folder / 'state.json', state)
        self.assertEqual('launch_unconfirmed', store.snapshot(self.project, 'demo')['status'])
        self.command('cancel', 'demo')
        self.assertEqual('cancelled', store.snapshot(self.project, 'demo')['status'])
        with self.assertRaises(ValueError):
            self.work()
        self.sessions.assert_not_called()

    def test_review_input_failure_keeps_other_results(self):
        self.submit(review='check')
        with patch.object(lead, 'result', side_effect=ValueError):
            info = self.work()
        self.assertEqual('invalid_inputs', info['tasks']['review'])
        self.assertEqual('delivered', info['tasks']['A'])
        self.assertEqual('partial', info['status'])

    def test_pages(self):
        self.submit([('A', 'big')])
        self.work()
        page = self.command('result', 'demo', 'A')
        self.assertEqual(8000, page['next_offset'])
        last = self.command('result', 'demo', 'A', '--offset', '8000', '--limit', '12000')
        self.assertIsNone(last['next_offset'])
        self.assertEqual('ы' * 20000, page['text'] + last['text'])

    @unittest.skipIf(os.name == 'nt', 'POSIX fixture executable')
    def test_detached_cli(self):
        binary = self.root / 'gigacode'
        binary.write_text('#!/usr/bin/env python3\n' + CLI, encoding='utf8')
        binary.chmod(0o700)
        env = dict(
            os.environ,
            HOME=str(self.root),
            XDG_STATE_HOME=str(self.home),
            PATH=str(self.root) + os.pathsep + os.environ['PATH'],
        )

        def invoke(*args):
            return subprocess.check_output(
                [sys.executable, str(Path(lead.__file__).with_name('sdd')), 'lead', *args],
                cwd=self.project,
                env=env,
                encoding='utf8',
                timeout=35,
            )

        first = json.loads(
            invoke(
                'start',
                'example',
                '--goal',
                'read',
                '--task',
                'A',
                'one',
                '--task',
                'B',
                'two',
                '--review',
                'verify',
                '--budget',
                '25',
            )
        )
        final = json.loads(
            invoke('watch', 'example', '--after', str(first['last_seq'])).splitlines()[-1]
        )
        self.assertEqual('returned', final['status'], final)
        self.assertTrue(final['needs_lead'])
        self.assertEqual('answer for review', json.loads(invoke('result', 'example', 'review'))['text'])

    def auto(self, replies, **options):
        self.submit(tasks=(), criteria=['check sources'], **options)

        def run(cli, project, prompt, log, **kwargs):
            label = log.name.removeprefix('session-')
            data = json.loads(prompt.split('\n')[-1])
            text = replies[label]
            self.assertEqual(['check sources'], data['criteria'])
            self.assertEqual('1', kwargs['env']['SDD_LEAD_CHILD'])
            self.assertEqual('plan', kwargs['approval_mode'])
            code = """import sys,json
sys.stdin.buffer.read()
print(json.dumps(dict(type='result',subtype='success',session_id=sys.argv[1],
    result=sys.argv[2], permission_denials=['blocked'] if sys.argv[2]=='deny' else [])))
"""
            return transport.run_session([*cli, '-c', code, label, text], project, prompt, log, **kwargs)

        self.sessions.side_effect = run
        self.work()
        return self.command('report', 'demo', '--follow')

    def test_control_reads_revises_and_verifies_fresh_draft(self):
        answer = self.auto(
            {
                'control-1': 'Read A\nRead B\nSDD READ',
                'read-2': 'A',
                'read-3': 'B',
                'control-4': 'draft\nSDD DRAFT',
                'review-5': 'wrong evidence\nSDD REVISE',
                'control-6': 'Read only C\nSDD READ',
                'read-7': 'C',
                'control-8': 'fixed\nSDD DRAFT',
                'review-9': 'all correct\nSDD APPROVE',
            }
        )
        self.assertEqual('reviewed', answer['status'])
        self.assertEqual('fixed', answer['answer'])
        self.assertTrue(answer['review_passed'])
        self.assertEqual('all correct', answer['review'])
        self.assertEqual(9, self.sessions.call_count)
        prompt = json.loads(self.sessions.call_args.args[2].split('\n')[-1])
        self.assertEqual('fixed', prompt['history'][-1]['text'])
        self.assertIn('wrong evidence', [h['text'] for h in prompt['history']])
        self.assertEqual(['check sources'], self.command('brief', 'demo')['criteria'])
        self.command('ack', 'demo', '--after', str(answer['last_seq']))
        status = self.command('status', 'demo')
        self.assertFalse(status['needs_lead'])
        self.assertTrue(status['acknowledged'])
        self.assertEqual([], self.command('inbox'))
        self.assertEqual('fixed', self.command('report', 'demo')['answer'])
        self.assertEqual(9, self.sessions.call_count)

    def test_negative_review_is_not_delivery_success(self):
        answer = self.auto(
            {
                'control-1': 'draft\nSDD DRAFT',
                'review-2': 'need input\nSDD REVISE',
                'control-3': 'Which source?\nSDD ASK',
            }
        )
        self.assertEqual('question', answer['status'])
        self.assertFalse(answer['review_passed'])
        self.assertEqual('Which source?', answer['last_response'])
        self.assertNotIn('answer', answer)

    def test_ambiguous_review_cannot_approve(self):
        answer = self.auto(
            {
                'control-1': 'draft\nSDD DRAFT',
                'review-2': 'error\nSDD REVISE\nSDD APPROVE',
                'control-3': 'no evidence\nSDD BLOCKED',
            }
        )
        self.assertFalse(answer['review_passed'])
        self.assertEqual('blocked', answer['status'])

    def test_denial_visible_to_controller(self):
        answer = self.auto(
            {'control-1': 'read\nSDD READ', 'read-2': 'deny', 'control-3': 'no access\nSDD BLOCKED'}
        )
        self.assertEqual('blocked', answer['status'])
        self.assertEqual('denied', answer['tasks']['read-2'])
        self.assertIn('denied', self.sessions.call_args.args[2])

    def test_malformed_output_allows_one_clarification(self):
        answer = self.auto({'control-1': 'one\ntwo\nSDD READ', 'control-2': 'no marker'}, jobs=1)
        self.assertEqual('invalid_decision', answer['status'])
        self.assertEqual(2, self.sessions.call_count)

    def test_autonomous_uses_same_deadline_and_cancel(self):
        self.submit(tasks=(), criteria=['test'])
        self.command('cancel', 'demo')
        self.assertEqual('cancelled', self.work()['status'])
        self.sessions.assert_not_called()

    def test_report_rechecks_receipts(self):
        self.auto({'control-1': 'text\nSDD DRAFT', 'review-2': 'yes\nSDD APPROVE'})
        folder = store.location(self.project, 'demo')
        (folder / 'session-control-1' / 'stdout.jsonl').write_text('broken')
        with self.assertRaises(ValueError):
            self.command('report', 'demo')

    def test_combined_old_reports_keep_transport_semantics(self):
        self.submit([('A', 'big'), ('B', 'read')], review='check')
        self.work()
        answer = self.command('report', 'demo')
        self.assertEqual(3, len(answer['answers']))
        self.assertNotIn('review_passed', answer)
        self.assertEqual(20000, len(answer['answers'][0]['text']))

    def test_mcp_scope_and_deduplication(self):
        from lead_mcp import Server

        server = Server(self.project, True)
        args = {'key': 'demo', 'goal': 'read', 'criteria': ['evidence']}
        for extra in [
            {'project': '/tmp'},
            {'jobs': True},
            {'budget': 0},
            {'criteria': []},
            {'key': '../bad'},
        ]:
            with self.assertRaises(ValueError):
                server.call('lead_run', {**args, **extra})
        for _ in range(2):
            self.assertEqual('queued', server.call('lead_run', args)['status'])
        self.launch.assert_called_once()
        with self.assertRaises(ValueError):
            server.call('lead_run', {**args, 'goal': 'different'})
        self.assertEqual('queued', Server(self.project).call('lead_report', {'key': 'demo'})['status'])
        self.assertEqual([], Server(self.root).call('lead_inbox', {}))
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'):
            self.assertEqual([], Server(self.project, True).tools)
            with self.assertRaises(ValueError):
                self.submit(key='recursive')

    def test_mcp_protocol_default_read_only(self):
        messages = [
            {'id': 1, 'method': 'tools/list'},
            {'id': 2, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26'}},
            {'method': 'notifications/initialized'},
            {'id': 3, 'method': 'tools/list'},
            {'id': 4, 'method': 'tools/call', 'params': {'name': 'lead_run'}},
            {
                'id': 5,
                'method': 'tools/call',
                'params': {'name': 'lead_report', 'arguments': {'key': '../bad'}},
            },
            {'id': 6, 'method': 'ping'},
        ]
        lines = ['bad'] + [json.dumps({'jsonrpc': '2.0', **msg}) for msg in messages]
        out = subprocess.check_output(
            [
                sys.executable,
                str(Path(lead.__file__).with_name('sdd')),
                'lead-mcp',
                '--project',
                str(self.project),
            ],
            input='\n'.join(lines) + '\n',
            encoding='utf-8',
            timeout=15,
        )
        rows = list(map(json.loads, out.splitlines()))
        self.assertEqual(7, len(rows))
        self.assertEqual(-32700, rows[0]['error']['code'])
        self.assertIn('error', rows[1])
        self.assertEqual('2025-03-26', rows[2]['result']['protocolVersion'])
        self.assertEqual(
            ['lead_inbox', 'lead_report', 'lead_status'], [t['name'] for t in rows[3]['result']['tools']]
        )
        self.assertEqual(-32602, rows[4]['error']['code'])
        self.assertTrue(rows[5]['result']['isError'])
        self.assertEqual({}, rows[6]['result'])

    def test_ready_requires_live_owner_and_root_signal(self):
        from session_activity import SessionActivity

        folder, _, state = self.submit()
        self.assertEqual('preparing', store.wait_ready(self.project, 'demo', 0)['phase'])
        with FileLock(folder / 'owner.lock'):
            store.log_event(folder, state, 'running')
            store.log_event(folder, state, 'running', 'A')
            self.assertEqual('preparing', store.snapshot(self.project, 'demo')['phase'])
            path = store.attempt(folder, 'A')
            path.mkdir()
            activity = SessionActivity(path / 'stdout.jsonl')
            event = {'type': 'system', 'subtype': 'init', 'session_id': 'private'}
            activity.observe(dict(event, parent_tool_use_id='nested'))
            activity.save(activity.summary())
            self.assertEqual('preparing', store.snapshot(self.project, 'demo')['phase'])
            activity.observe(event)
            activity.save(activity.summary())
            self.assertEqual('autonomous', store.wait_ready(self.project, 'demo', 1)['phase'])
        self.assertEqual('attention', store.snapshot(self.project, 'demo')['phase'])

    def test_permission_after_start_recorded(self):
        out = self.auto(
            {'control-1': 'read\nSDD READ', 'read-2': 'deny', 'control-3': 'no access\nSDD BLOCKED'}
        )
        self.assertEqual('attention', out['phase'])
        self.assertTrue(out['permission_incidents'][0]['after_start'])
        self.assertEqual('read-2', out['permission_incidents'][0]['task'])

    def test_answer_reconnects_with_same_receipts(self):
        from lead_mcp import Server

        replies = {
            'control-1': 'Which files?\nSDD ASK',
            'control-2': 'answer\nSDD DRAFT',
            'review-3': 'checked\nSDD APPROVE',
        }
        first = self.auto(replies)
        server = Server(self.project, allow_control=True)
        info = server.call('lead_status', {'key': 'demo'})
        self.assertEqual('Which files?', info['question'])
        args = {'key': 'demo', 'after': first['last_seq'], 'text': 'only A'}
        with self.assertRaises(ValueError):
            Server(self.project, True).call('lead_answer', args)
        with self.assertRaises(ValueError):
            server.call('lead_answer', dict(args, after=2))
        self.assertEqual('queued', server.call('lead_answer', args)['status'])
        self.assertTrue(server.call('lead_answer', args)['duplicate'])
        self.assertEqual(2, self.launch.call_count)
        self.assertEqual('reviewed', self.work()['status'])
        data = json.loads(self.sessions.call_args.args[2].splitlines()[-1])
        self.assertEqual('only A', data['messages'][0]['text'])
        self.assertEqual('Which files?', data['history'][0]['text'])
        self.assertEqual(3, self.sessions.call_count)

    def test_pause_priority_and_resume(self):
        self.submit(tasks=(), criteria=['check sources'])
        self.command('pause', 'demo', '--after', '1')
        self.assertEqual('paused', self.work()['status'])
        self.sessions.assert_not_called()
        info = self.command('progress', 'demo')
        self.command('message', 'demo', 'first A', '--priority', '--after', str(info['last_seq']))
        self.command('resume', 'demo', '--after', str(info['last_seq']))
        self.assertEqual('queued', self.command('status', 'demo')['status'])
        self.assertTrue(self.command('progress', 'demo')['messages'][1]['priority'])
        self.command('cancel', 'demo')
        self.assertEqual('cancelled', self.work()['status'])

    def test_new_instruction_during_review_prevents_stale_approval(self):
        from lead_mcp import Server

        run = lead.run_one

        def hook(folder, project, label, prompt, stop):
            if label == 'review-2':
                srv = Server(project, allow_control=True)
                srv.call(
                    'lead_message', {'key': 'demo', 'text': 'check B', 'after': 2, 'priority': True}
                )
            return run(folder, project, label, prompt, stop)

        with patch.object(lead, 'run_one', side_effect=hook):
            final = self.auto(
                {
                    'control-1': 'old\nSDD DRAFT',
                    'review-2': 'yes\nSDD APPROVE',
                    'control-3': 'new\nSDD DRAFT',
                    'review-4': 'yes\nSDD APPROVE',
                }
            )
        self.assertEqual('new', final['answer'])
        self.assertEqual(1, final['dispatched_through'])
        self.assertNotIn('check B', json.dumps(store.snapshot(self.project, 'demo')))

    def test_pause_during_draft_resumes_at_review(self):
        run = lead.run_one

        def hook(folder, project, label, prompt, stop):
            if label == 'control-1':
                lead.command(project, 'demo', 'pause', 1)
            return run(folder, project, label, prompt, stop)

        with patch.object(lead, 'run_one', side_effect=hook):
            pause = self.auto({'control-1': 'text\nSDD DRAFT', 'review-2': 'yes\nSDD APPROVE'})
        self.assertEqual('paused', pause['status'])
        lead.command(self.project, 'demo', 'resume', pause['last_seq'])
        self.assertEqual('reviewed', self.work()['status'])
        self.assertEqual(2, self.sessions.call_count)

    def test_cancel_paused_no_relaunch(self):
        self.submit(tasks=(), criteria=['required'])
        lead.command(self.project, 'demo', 'pause', 1)
        state = self.work()
        lead.command(self.project, 'demo', 'cancel', state['last_seq'])
        self.assertEqual('cancelled', store.snapshot(self.project, 'demo')['status'])
        self.launch.assert_called_once()

    def test_local_review_edit_needs_independent_approval(self):
        from lead_mcp import Server

        out = self.auto(
            {
                'control-1': 'v1\nwrong ref\nSDD DRAFT',
                'review-2': 'v1\ncorrect ref\nSDD EDIT',
                'review-3': 'verified\nSDD APPROVE',
            }
        )
        self.assertEqual('v1\ncorrect ref', out['answer'])
        preview = Server(self.project).call('lead_status', {'key': 'demo', 'preview': True})
        self.assertEqual(out['answer'], preview['preview']['text'])
        self.assertEqual('review-2', preview['preview']['task'])
        prompt = json.loads(self.sessions.call_args.args[2].splitlines()[-1])
        self.assertEqual(2, prompt['changed_lines'][0]['line'])
        self.assertEqual(['EDIT'], [h['decision'] for h in prompt['history']])
        self.assertTrue(out['review_passed'])

    def test_rejected_review_edit_returns_to_controller(self):
        out = self.auto(
            {
                'control-1': 'draft\nSDD DRAFT',
                'review-2': 'edit\nSDD EDIT',
                'review-3': 'invalid\nSDD REVISE',
                'control-4': 'no source\nSDD BLOCKED',
            }
        )
        self.assertFalse(out['review_passed'])
        self.assertEqual('blocked', out['status'])
        self.assertNotIn('answer', out)

    def test_compact_history_keeps_all_objections(self):
        from lead_control import context

        texts = [
            {'text': str(i), 'decision': d}
            for i, d in enumerate(['DRAFT', 'REVISE', 'DRAFT', 'REVISE', 'DRAFT'])
        ]
        items, _ = context(texts)
        self.assertEqual(['1', '3', '4'], [x['text'] for x in items])

    def test_operator_incident_does_not_enter_model_or_public_events(self):
        from lead_mcp import Server

        out = self.auto({'control-1': 'draft\nSDD DRAFT', 'review-2': 'ok\nSDD APPROVE'})
        srv = Server(self.project, allow_control=True)
        args = {'key': 'demo', 'after': out['last_seq'], 'text': 'private explanation'}
        self.assertTrue(srv.call('lead_incident', args)['recorded'])
        self.assertTrue(srv.call('lead_incident', args)['duplicate'])
        info = store.snapshot(self.project, 'demo')
        self.assertEqual('operator', info['permission_incidents'][0]['source'])
        self.assertNotIn('private explanation', json.dumps(info))
        self.assertEqual(2, self.sessions.call_count)
        self.assertTrue(self.command('report', 'demo')['review_passed'])

    def test_paused_deadline_and_stale_resume(self):
        self.submit(tasks=(), criteria=['check sources'], budget=30)
        lead.command(self.project, 'demo', 'pause', 1)
        state = self.work()
        with patch.object(time, 'time', return_value=time.time() + 40):
            self.assertEqual('budget_exhausted', store.snapshot(self.project, 'demo')['status'])
            with self.assertRaises(ValueError):
                lead.command(self.project, 'demo', 'resume', state['last_seq'])
        self.launch.assert_called_once()
