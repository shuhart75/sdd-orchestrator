"""Local substitutes for the CLI, with no model, project, or network access."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import delegation
import transport


CLI = r'''
import json, sys, time
from pathlib import Path

assert sys.argv[sys.argv.index("--approval-mode") + 1] == "plan"
assert "stream-json" in sys.argv
task = sys.stdin.buffer.read().decode("utf-8").splitlines()[-1]
assert task not in sys.argv
if task == "hold":
    Path("started").touch()
    for _ in range(400):
        if Path("release").exists():
            break
        time.sleep(.05)
    else:
        sys.exit(3)
if task == "broken":
    print("broken stream")
if task != "unfinished":
    print(json.dumps(dict(type="result", subtype="success", is_error=False,
                          session_id=None if task == "unknown" else "id-" + task,
                          result="private\n" + task,
                          permission_denials=["test"] if task == "denied" else [])))
if task == "error":
    sys.exit(1)
'''


class DelegationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / 'project with spaces'
        self.project.mkdir()
        self.enter_patch('app_root', return_value=self.root / 'app')
        self.enter_patch('find_cli', return_value=sys.executable)
        self.launch = self.enter_patch('launch_process')
        self.sessions = self.enter_patch('run_session', side_effect=self.session)
        self.folder = delegation.folder_for(self.project, 'run')

    def enter_patch(self, attribute, **kwargs):
        substitute = patch.object(delegation, attribute, **kwargs)
        self.addCleanup(substitute.stop)
        return substitute.start()

    def session(self, cli, *args, **kwargs):
        return transport.run_session([*cli, '-c', CLI], *args, **kwargs)

    def start(self, *prompts, jobs=2, timeout=15):
        tasks = [(chr(65 + i), prompt) for i, prompt in enumerate(prompts)]
        return delegation.submit(self.project, 'run', tasks, jobs, timeout)

    def execute(self, state):
        delegation.worker(self.project, 'run', state['binding'])
        return delegation.snapshot(self.folder, self.project, 'run')

    def result(self, task):
        return delegation.result_for(self.folder, self.project, 'run', task)

    def feed(self, after=0):
        sink = io.StringIO()
        with redirect_stdout(sink):
            delegation.watch(self.folder, self.project, 'run', after)
        return [json.loads(line) for line in sink.getvalue().splitlines()]

    def test_idempotency_and_project_binding(self):
        initial = self.start('first', 'second')
        self.assertEqual(initial, self.start('first', 'second'))
        with self.assertRaises(ValueError):
            self.start('first', 'new')
        with self.assertRaises(ValueError):
            self.start('first', 'second', jobs=1)
        self.launch.assert_called_once()
        self.assertNotEqual(self.folder, delegation.folder_for(self.root, 'run'))
        with self.assertRaises(ValueError):
            delegation.snapshot(self.folder, self.root, 'run')
        with self.assertRaises(ValueError):
            delegation.worker(self.project, 'run', 'incorrect')
        self.sessions.assert_not_called()
        state = self.execute(initial)
        self.assertEqual(state, self.start('first', 'second'))
        with self.assertRaises(ValueError):
            self.execute(initial)
        self.launch.assert_called_once()

    def test_invalid_requests_do_not_launch_workers(self):
        for tasks in ([], [('a', '')], [('A', 'x'), ('a', 'y')], [('../bad', 'text')]):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                delegation.submit(self.project, 'run', tasks, 2, 30)
        for options in ({'jobs': 0}, {'jobs': 4}, {'timeout': 0}):
            with self.assertRaises(ValueError):
                self.start('task', **options)
        with self.assertRaises(ValueError):
            delegation.folder_for(self.project, '../run')
        self.launch.assert_not_called()

    def test_parallel_reads_keep_partial_success_and_replay_only_metadata(self):
        barrier = threading.Barrier(2, timeout=10)

        def paired(*args, **kwargs):
            barrier.wait()
            return self.session(*args, **kwargs)

        self.sessions.side_effect = paired
        state = self.execute(self.start('частное задание', 'denied'))
        self.assertEqual(state['status'], 'failed')
        self.assertEqual(state['tasks'], {'A': 'candidate', 'B': 'failed'})
        notices = self.feed()
        self.assertEqual([item['seq'] for item in notices[:-1]], [1, 2])
        self.assertEqual(notices[-1], dict(status='failed', key='run', last_seq=2))
        self.assertEqual(next(e for e in notices if e.get('task') == 'B')['reason'], 'denied')
        for private in ('private', 'частное', 'session_hash', 'sha256'):
            self.assertNotIn(private, json.dumps(notices, ensure_ascii=False))
        self.assertEqual(self.feed(1), notices[1:])
        self.assertEqual(self.feed(2), notices[2:])
        with self.assertRaises(ValueError):
            self.feed(3)
        self.assertEqual(self.result('A')['text'], 'private\nчастное задание')
        with self.assertRaises(ValueError):
            self.result('B')

    def test_failed_cli_or_reused_session_is_not_an_independent_candidate(self):
        state = self.execute(self.start('unknown', 'broken', 'error', 'unfinished', 'same', 'same',
                                        jobs=1))
        self.assertEqual([i['status'] for i in state['events']],
                         ['failed'] * 4 + ['candidate', 'failed'])
        self.assertEqual(state['events'][-1]['reason'], 'session_reused')

    def test_evidence_must_match_input_and_output(self):
        self.execute(self.start('one', 'two'))
        (self.folder / 'session-A/prompt.txt').write_bytes(b'changed')
        (self.folder / 'session-B/stdout.jsonl').write_bytes(b'changed')
        for label in ('A', 'B'):
            with self.assertRaises(ValueError):
                self.result(label)
        state = delegation.read(self.folder / 'state.json')
        state['events'][0]['seq'] = 7
        delegation.save(self.folder / 'state.json', state)
        with self.assertRaises(ValueError):
            self.feed()

    def test_missing_owner_is_not_a_success_or_a_retry(self):
        state = self.start('one')
        state.update(status='running', tasks={'A': 'running'})
        delegation.save(self.folder / 'state.json', state)
        with delegation.FileLock(self.folder / 'worker.lock'):
            self.assertEqual(self.start('one')['status'], 'running')
        self.assertEqual(self.feed()[-1]['status'], 'interrupted')
        self.assertEqual(self.start('one')['tasks'], {'A': 'unknown'})
        self.launch.assert_called_once()

    def test_launch_failure_and_unconfirmed_start_are_distinct(self):
        self.launch.side_effect = OSError()
        with self.assertRaises(OSError):
            self.start('one')
        self.assertEqual(self.start('one')['status'], 'launch_failed')
        self.launch.assert_called_once()

    def test_expired_start_is_uncertain(self):
        state = self.start('one')
        with patch.object(delegation.time, 'time', return_value=state['created'] + 61):
            self.assertEqual(self.start('one')['status'], 'launch_unconfirmed')
        self.launch.assert_called_once()

    def test_timeout_preserves_later_work(self):
        state = self.execute(self.start('hold', 'quick', jobs=1, timeout=2))
        self.assertEqual(state['events'][0]['reason'], 'timeout')
        self.assertEqual(state['tasks']['B'], 'candidate')

    def test_cancel_active_and_pending(self):
        original = self.session

        def cancel_during_call(*args, **kwargs):
            (self.folder / 'cancel').touch()
            return original(*args, **kwargs)

        self.sessions.side_effect = cancel_during_call
        state = self.execute(self.start('hold', 'later', jobs=1))
        self.assertEqual(state['status'], 'cancelled')
        self.assertEqual(state['tasks'], {'A': 'cancelled', 'B': 'cancelled'})
        self.sessions.assert_called_once()

    @unittest.skipUnless(os.name == 'posix', 'uses a shebang for the fake CLI')
    def test_detached_cli_survives_stopped_watch_then_replays(self):
        script = self.root / 'gigacode'
        script.write_text('#!/usr/bin/env python3\n' + CLI, encoding='utf-8')
        script.chmod(0o700)
        env = dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / 'state'),
                   PATH=str(self.root) + os.pathsep + os.environ['PATH'])
        prefix = [sys.executable, str(Path(__file__).resolve().with_name('sdd')), 'delegate']

        def call(*args):
            run = subprocess.run([*prefix, *args], cwd=self.project, env=env,
                                 capture_output=True, encoding='utf-8', timeout=25)
            self.assertEqual(run.returncode, 0, run.stderr)
            return [json.loads(line) for line in run.stdout.splitlines()]

        call('start', 'demo', '--task', 'A', 'hold', '--task', 'B', 'быстро')
        watcher = subprocess.Popen([*prefix, 'watch', 'demo'], cwd=self.project, env=env,
                                   stdout=subprocess.PIPE, encoding='utf-8')
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                state, = call('status', 'demo')
                if state['tasks']['B'] == 'candidate' and (self.project / 'started').exists():
                    break
                time.sleep(.1)
            self.assertEqual(state['tasks'], {'A': 'running', 'B': 'candidate'})
            self.assertIsNone(watcher.poll())
        finally:
            watcher.terminate()
            watcher.communicate(timeout=10)
            (self.project / 'release').touch()
        tail = call('watch', 'demo', '--after', '1')
        self.assertEqual(tail[0]['task'], 'A')
        self.assertEqual(tail[1]['status'], 'finished')
        self.assertEqual(call('watch', 'demo')[0]['task'], 'B')
        self.assertEqual(call('result', 'demo', 'B')[0]['text'], 'private\nбыстро')
        self.assertFalse(call('cancel', 'demo')[0]['cancellation_requested'])
