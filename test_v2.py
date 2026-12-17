"""Independent v2 runtime, including the denied-draft migration and receipt checks."""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import lead
import lead_store
import transport
from lead_mcp import Server
from v2 import engine, store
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
            [*cli, '-c', SCRIPT, sid[0] if sid else f'id{number}', mode, body], cwd, text, path, **kw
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
