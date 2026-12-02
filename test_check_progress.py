import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from check_progress import Journal, publishing
from controller import save, validate_checks, Blocked


class CheckProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.work = self.root/'work'
        self.work.mkdir()
        (self.work/'input').write_text('one')
        (self.root/'logs').mkdir()
        self.log = self.root/'logs/check.log'
        self.log.write_text('passed')
        import sys
        self.runner = Mock(root=self.root, env={'PATH': ''})
        self.check = {'argv': [sys.executable, 'test.py'], 'resume_safe': True, 'resume_inputs': ['input']}
        self.report = {'check': self.check, 'ok': True, 'returncode': 0, 'timed_out': False, 'log': str(self.log)}
        self.state = {'head': 'one', 'files': {}}
        self.patcher = patch('workspace.snapshot', side_effect=lambda *a, **k: self.state)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        controls = patch('controller.git_controls', return_value={})
        controls.start()
        self.addCleanup(controls.stop)

    def batch(self, checks=None):
        return Journal(self.runner, self.work, checks or [self.check], 'candidate-check')

    def complete(self):
        journal = self.batch()
        self.assertIsNone(journal.begin(0, self.check))
        journal.finish(self.report)
        return journal

    def test_completed_step_survives_interruption_on_next_step_and_two_restarts(self):
        checks = [self.check, {**self.check, 'argv': self.check['argv']+['two']}]
        value = {}
        persisted = []
        with publishing(value, lambda: persisted.append(json.loads(json.dumps(value)))):
            journal = self.batch(checks)
            journal.begin(0, self.check)
            journal.finish(self.report)
            journal.begin(1, checks[1])  # Crash before any outcome is recorded.
        self.assertEqual(persisted[-1]['check_progress']['steps'][0]['report']['ok'], True)
        restarted = self.batch(checks)
        self.assertIsNotNone(restarted.begin(0, self.check))
        # Another crash must not lose the old success receipt either.
        restarted = self.batch(checks)
        self.assertTrue(restarted.begin(0, self.check)['reused'])
        self.assertIsNone(restarted.begin(1, checks[1]))

    def test_changed_input_environment_snapshot_or_log_cannot_reuse(self):
        for change in ('input', 'environment', 'snapshot', 'log'):
            with self.subTest(change=change):
                self.complete()
                if change == 'input':
                    (self.work/'input').write_text('changed')
                elif change == 'environment':
                    self.runner.env = {'PATH': '', 'NEW_INPUT': 'changed'}
                elif change == 'snapshot':
                    self.state = {'head': 'changed', 'files': {}}
                else:
                    self.log.write_text('tampered')
                self.assertIsNone(self.batch().begin(0, self.check))

    def test_failed_unknown_and_input_mutating_checks_are_not_reused(self):
        for state in ('failed', 'unknown', 'mutation'):
            with self.subTest(state=state):
                journal = self.batch()
                journal.begin(0, self.check)
                if state == 'mutation':
                    (self.work/'input').write_text(state)
                journal.finish({**self.report, 'ok': state != 'failed'}, interrupted=state == 'unknown')
                self.assertIsNone(self.batch().begin(0, self.check))

    def test_legacy_and_live_checks_are_saved_but_never_implicitly_cached(self):
        check = {'argv': self.check['argv']}
        journal = self.batch([check])
        journal.begin(0, check)
        journal.finish({**self.report, 'check': check})
        saved = json.loads(journal.path.read_text())
        self.assertIsNone(self.batch([check]).begin(0, check))
        self.assertEqual(saved['steps'][0]['report']['ok'], True)

    def test_resume_contract_requires_explicit_safe_inputs(self):
        for check in ({**self.check, 'resume_inputs': []}, {**self.check, 'resume_safe': 'yes'},
                      {**self.check, 'resume_inputs': ['../escape']}):
            with self.assertRaises((Blocked, ValueError)):
                validate_checks([check], self.work)

    def test_candidate_workspaces_do_not_share_receipts(self):
        self.complete()
        other = self.root/'other'
        other.mkdir()
        (other/'input').write_text('one')
        journal = Journal(self.runner, other, [self.check], 'candidate-check')
        self.assertIsNone(journal.begin(0, self.check))

    def test_new_failure_or_unknown_outcome_supersedes_old_success(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.log.write_text('passed')
                self.complete()
                journal = self.batch()
                # Changed log forces a real new invocation with identical inputs.
                self.log.write_text('invalid old log ' + str(interrupted))
                self.assertIsNone(journal.begin(0, self.check))
                journal.finish({**self.report, 'ok': False, 'returncode': 1}, interrupted=interrupted)
                self.assertIsNone(self.batch().begin(0, self.check))

    def test_outcome_survives_audit_failure_without_becoming_reusable(self):
        journal = self.batch()
        journal.begin(0, self.check)
        journal.observe(self.report)
        restarted = self.batch()
        self.assertEqual(restarted.value['steps'][0]['status'], 'unknown')
        self.assertEqual(restarted.value['steps'][0]['report'], self.report)
        self.assertIsNone(restarted.begin(0, self.check))

    def test_changed_batch_cannot_resurrect_receipt_when_old_batch_returns(self):
        self.complete()
        different = Journal(self.runner, self.work, [self.check, {'argv': ['other']}], 'candidate-check')
        self.assertIsNone(different.begin(0, self.check))
        different.finish({**self.report, 'ok': False, 'returncode': 1})
        self.assertIsNone(self.batch().begin(0, self.check))


class RunnerCheckResumeTests(unittest.TestCase):
    def test_real_runner_persists_first_result_when_second_check_is_interrupted(self):
        import sys
        import threading
        import test_controller as fixtures
        from check_progress import publishing
        from controller import Interrupted, read
        fixture = fixtures.ControllerE2E('test_init_preserves_source_and_rejects_changed_packet')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        runner, work = fixture.runner, fixture.runner.main
        stopping = threading.Event()
        checks = [{'argv': [sys.executable, '-c', 'print("first pass")'],
                   'resume_safe': True, 'resume_inputs': ['check.py']},
                  {'argv': [sys.executable, '-c', 'print("second pass")']}]
        value = {}
        original_finish = Journal.finish
        def finish(journal, report, **kwargs):
            original_finish(journal, report, **kwargs)
            if journal.active == 1:
                stopping.set()
        with patch.object(runner, 'audit'), patch.object(runner, 'service_audit'), \
                patch.object(runner, 'check_existing_workspace_processes'), \
                patch.object(runner, 'inspect_inventory', return_value={'complete': True}), \
                patch.object(runner, 'progress'), \
                patch('controller.finish_process', return_value={'preserved': False}), \
                publishing(value, lambda: save(runner.root/'test-candidate.json', value)):
            with patch.object(Journal, 'finish', finish), self.assertRaises(Interrupted):
                runner.checks(work, checks, 'resume-check', stop_event=stopping)
            saved = read(runner.root/'test-candidate.json')
            self.assertTrue(saved['check_progress']['steps'][0]['report']['ok'])
            stopping.clear()
            reports = runner.checks(work, checks, 'resume-check', stop_event=stopping)
        self.assertTrue(reports[0]['reused'])
        self.assertFalse(reports[1].get('reused', False))
        self.assertTrue(all(report['ok'] for report in reports))
