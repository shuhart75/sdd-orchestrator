"""Service preservation and repeat-run safety, independent of host applications."""
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import controller
import managed_services
import test_controller as fixtures
from transport import run_session


class ManagedServiceRecoveryTests(unittest.TestCase):
    def test_spring_binds_both_service_ports_without_rewriting_properties(self):
        with tempfile.TemporaryDirectory() as tmp:
            properties = Path(tmp).resolve() / 'pg-stand.properties'
            original = ('spring.datasource.url=jdbc:postgresql://127.0.0.1:5433/rscon_control?sslmode=disable\n'
                        'spring.datasource.password=private-value\n')
            properties.write_text(original, encoding='utf-8')
            spec = {'argv': ['java', '-jar', 'server.jar',
                             '--spring.config.additional-location=file:' + str(properties)], 'ports': [8082]}
            env = managed_services.spring_environment(spec, {}, 5434)
            self.assertEqual(env, {'SERVER_PORT': '8082', 'SPRING_DATASOURCE_URL':
                             'jdbc:postgresql://127.0.0.1:5434/rscon_control?sslmode=disable'})
            self.assertEqual(properties.read_text(encoding='utf-8'), original)

    def test_recovery_reuses_only_the_approved_owned_listener(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = managed_services.Manager(SimpleNamespace(root=Path(tmp)))
            spec = {'id': 'app', 'ports': [8082], 'health': {'tcp': True}, 'artifacts': ['service.jar']}
            files = {'service.jar': hashlib.sha256(b'jar').hexdigest()}
            identity = managed_services.oq.fingerprint({'spec': spec, 'files': files})
            folder = manager.folder / identity
            folder.mkdir(parents=True)
            frozen = folder / 'work'
            frozen.mkdir()
            (frozen / 'service.jar').write_bytes(b'jar')
            log = folder / 'launch.log'
            log.write_text('ERROR password=private-value DB connection refused\n', encoding='utf-8')
            record = dict(identity=identity, spec=spec, files=files, status='ready', task='baseline',
                          question_id='approval', listener_identities=[{'pid': 123, 'started': 'today', 'ports': [8082]}],
                          log=str(log), workspace=str(frozen))
            controller.save(folder/'service.json', record)
            controller.save(manager.folder/'selected.json', {'app': identity})
            answer = {'text': managed_services.oq.SERVICE_START_OPTIONS[0]}
            with patch('managed_services.oq.response', return_value=answer), \
                    patch('managed_services.healthy', return_value=True), \
                    patch('managed_services.inspect_services') as inspect:
                inspect.return_value = {'complete': True, 'services': record['listener_identities']}
                self.assertEqual(manager.recovery(identity, 'baseline')['status'], 'ready')
                inspect.return_value = {'complete': True, 'services': [{'pid': 123, 'started': 'later', 'ports': [8082]}]}
                failed = manager.recovery(identity, 'baseline')
                self.assertEqual(failed['status'], 'failed')
                self.assertIn('DB connection refused', failed['launch_evidence'])
                self.assertNotIn('private-value', failed['launch_evidence'])


@unittest.skipUnless(os.name == 'posix', 'POSIX process groups')
class TransportPreservationTests(unittest.TestCase):
    def test_group_survives_completed_cli_when_cleanup_is_unsafe(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / 'alive'
            child = "import time,pathlib; time.sleep(.3); pathlib.Path(%r).write_text('alive'); time.sleep(30)" % str(marker)
            cli = root / 'cli.py'
            cli.write_text('import sys,subprocess,json\n'
                           + 'subprocess.Popen([sys.executable,"-c",' + repr(child) + '])\n'
                           + 'print(json.dumps({"type":"result","is_error":False}),flush=True)\n')
            result = run_session([sys.executable, str(cli)], root, 'task', root / 'logs',
                                 cleanup_guard=lambda group: {'reason': 'Service present'})
            group = result['cleanup']['process_group']
            try:
                self.assertFalse(result['ok'])
                self.assertTrue(result['cleanup']['preserved'])
                deadline = time.monotonic() + 3
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertEqual(marker.read_text(), 'alive')
            finally:
                try:
                    os.killpg(group, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def test_timeout_returns_without_killing_preserved_process(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cli = root / 'cli.py'
            cli.write_text('import time\ntime.sleep(30)\n')
            result = run_session([sys.executable, str(cli)], root, 'task', root / 'logs',
                                 timeout_seconds=.15,
                                 cleanup_guard=lambda group: {'reason': 'Inventory unavailable'})
            group = result['cleanup']['process_group']
            try:
                self.assertTrue(result['timed_out'])
                self.assertTrue(result['cleanup']['preserved'])
                self.assertIsNone(result['returncode'])
                os.killpg(group, 0)
            finally:
                os.killpg(group, signal.SIGTERM)
                try:
                    os.waitpid(group, 0)
                except ChildProcessError:
                    pass


class ControllerServiceGuardTests(unittest.TestCase):
    setUp = fixtures.ControllerE2E.setUp
    task = fixtures.ControllerE2E.task

    def service(self, pid=54321, group=54320):
        return {'pid': pid, 'pgid': group, 'ppid': 1, 'kind': 'postgres',
                'cwd': str(self.runner.root / 'workers/demo'), 'ports': [5433],
                'started': 'known-process-identity'}

    def inventory(self, services=(), complete=True):
        return {'complete': complete, 'limitations': [] if complete else ['lsof-unavailable'],
                'agents': [], 'services': list(services)}

    def test_group_with_database_is_preserved_and_blocks_resume(self):
        with patch('controller.process_scope_exists', return_value=True) as signal_probe, \
                patch('controller.inspect_services', return_value=self.inventory([self.service()])):
            report = self.runner.cleanup_guard(54320)
            self.assertIsNotNone(report)
            self.assertFalse(self.runner.stop.is_set())
            self.runner.preserve_cleanup({'preserved': True, 'process_group': 54320, 'diagnostic': report})
            self.assertTrue(self.runner.stop.is_set())
            self.assertEqual(controller.read(self.runner.root/'service-stop.json')['kind'], 'process-cleanup')
            self.assertTrue(Path(report['report']).is_file())
            with self.assertRaisesRegex(controller.Blocked, 'still present'):
                self.runner.check_preserved_processes()
            signal_probe.assert_called_with(54320)
        with patch('controller.process_scope_exists', return_value=False):
            self.runner.check_preserved_processes()

    def test_legacy_empty_group_record_ignores_recycled_unmanaged_pgid(self):
        path = self.runner.root / 'preserved-processes/78930.json'
        controller.save(path, {'process_group': 78930, 'member_pids': [],
            'services': [], 'limitations': ['agent-cwd-unavailable'], 'preserved': True})
        unrelated = {'pid': 80001, 'ppid': 1, 'pgid': 78930, 'uid': 501,
                     'started': 'Tue Nov 18 16:00:00 2026', 'kind': 'other'}
        inventory = self.inventory()
        inventory['processes'] = [unrelated]
        with patch('controller.inspect_services', return_value=inventory), \
                patch('controller.process_scope_exists', return_value=True) as old_probe:
            self.runner.check_preserved_processes()
        old_probe.assert_not_called()

    def test_legacy_empty_group_record_still_blocks_observed_agent(self):
        path = self.runner.root / 'preserved-processes/78930.json'
        controller.save(path, {'process_group': 78930, 'member_pids': [],
            'services': [], 'limitations': ['agent-cwd-unavailable'], 'preserved': True})
        inventory = self.inventory()
        inventory['agents'] = [{'pid': 78930, 'pgid': 78930, 'kind': 'gigacode',
                                'cwd': None, 'started': 'Tue Nov 18 16:00:00 2026'}]
        inventory['processes'] = list(inventory['agents'])
        with patch('controller.inspect_services', return_value=inventory):
            with self.assertRaisesRegex(controller.Blocked, 'still present'):
                self.runner.check_preserved_processes()

    def test_bound_identity_does_not_confuse_pid_or_pgid_reuse(self):
        path = self.runner.root / 'preserved-processes/78930.json'
        controller.save(path, {'process_group': 78930, 'member_pids': [],
            'member_identities': [{'pid': 78930, 'pgid': 78930,
                                   'started': 'Tue Nov 18 15:00:00 2026'}]})
        inventory = self.inventory()
        inventory['processes'] = [{'pid': 78930, 'ppid': 1, 'pgid': 78930, 'uid': 501,
                                   'started': 'Tue Nov 18 16:00:00 2026', 'kind': 'gigacode'}]
        with patch('controller.inspect_services', return_value=inventory):
            self.runner.check_preserved_processes()

    def test_bound_identity_blocks_same_live_process(self):
        identity = {'pid': 78930, 'pgid': 78930, 'started': 'Tue Nov 18 15:00:00 2026'}
        path = self.runner.root / 'preserved-processes/78930.json'
        controller.save(path, {'process_group': 78930, 'member_pids': [78930],
                               'member_identities': [identity]})
        inventory = self.inventory()
        inventory['processes'] = [{**identity, 'ppid': 1, 'uid': 501, 'kind': 'gigacode'}]
        with patch('controller.inspect_services', return_value=inventory):
            with self.assertRaisesRegex(controller.Blocked, 'still present'):
                self.runner.check_preserved_processes()

    def test_incomplete_inventory_never_authorizes_group_termination(self):
        with patch('controller.process_scope_exists', return_value=True), \
                patch('controller.inspect_services', return_value=self.inventory(complete=False)):
            self.assertIsNotNone(self.runner.cleanup_guard(54320))

    def test_absent_group_needs_no_inventory(self):
        with patch('controller.process_scope_exists', return_value=False), \
                patch('controller.inspect_services') as inspect:
            self.assertIsNone(self.runner.cleanup_guard(54320))
            inspect.assert_not_called()

    def test_recovered_inventory_diagnostics_survive_without_stopping_run(self):
        inventory = self.inventory()
        inventory['previous_attempts'] = [{'limitations': ['cwd-command-failed'],
            'query_diagnostics': [{'argv': ['/usr/sbin/lsof'], 'returncode': 1, 'stderr': 'actual error'}]}]
        with patch('controller.inspect_services', return_value=inventory):
            self.runner.service_audit(self.inventory(), self.runner.root, 'fake')
        reports = list((self.runner.root/'logs').glob('fake-services-*.json'))
        self.assertEqual(len(reports), 1)
        saved = controller.read(reports[0])
        self.assertTrue(saved['collection_recovered'])
        self.assertEqual(saved['inventory']['previous_attempts'][0]['query_diagnostics'][0]['stderr'], 'actual error')
        self.assertFalse(self.runner.stop.is_set())
        self.assertFalse((self.runner.root/'service-stop.json').exists())

    def test_incomplete_service_audit_is_recoverable_and_records_operator_reason(self):
        inventory = self.inventory(complete=False)
        inventory['limitations'] = ['listener-process-changed-or-unavailable']
        with patch('controller.inspect_services', return_value=inventory):
            with self.assertRaises(controller.OperationalBlocked):
                self.runner.service_audit(self.inventory(), self.runner.root, 'fake')
        stop = controller.read(self.runner.root/'service-stop.json')
        self.assertEqual(stop['new_service_count'], 0)
        self.assertTrue(Path(stop['report']).is_file())
        self.assertTrue(self.runner.stop.is_set())

    def test_locked_exit_refreshes_automatic_stop_reason(self):
        with patch.object(self.runner, 'check_preserved_processes'), patch('controller.diagnostics.report'):
            with self.runner.locked():
                self.runner.service_stop(self.inventory(complete=False), [], 'fake')
                self.runner.state['status'] = 'interrupted'
        self.assertIn('снимок', self.runner._display.value['service_stop']['reason'])

    def test_inventory_failure_does_not_hide_a_new_service_stop(self):
        first = self.runner.service_stop(self.inventory(), [self.service()], 'first')
        self.runner.service_stop(self.inventory(complete=False), [], 'second')
        stop = controller.read(self.runner.root/'service-stop.json')
        self.assertEqual(stop['report'], str(first))
        self.assertEqual(stop['new_service_count'], 1)

    def test_detached_service_remains_blocker_on_next_run(self):
        service = self.service()
        with patch('controller.inspect_services', return_value=self.inventory([service])):
            with self.assertRaisesRegex(controller.Blocked, 'no automatic service shutdown'):
                self.runner.service_audit(self.inventory(), self.runner.root, 'fake')
        resumed = controller.Runner(self.config)
        with patch('controller.inspect_services', return_value=self.inventory([service])):
            with self.assertRaisesRegex(controller.Blocked, 'Existing managed agent or service'):
                resumed.check_preserved_processes()
        with patch('controller.inspect_services', return_value=self.inventory()):
            resumed.check_preserved_processes()

    def test_resume_finds_late_listener_without_a_preservation_record(self):
        service = self.service()
        self.assertFalse((self.runner.root / 'preserved-services').exists())
        with patch('controller.inspect_services', return_value=self.inventory([service])), \
                patch('controller.process_exists') as kill, patch('controller.process_scope_exists') as killpg:
            with self.assertRaisesRegex(controller.Blocked, 'Existing managed agent or service'):
                self.runner.check_preserved_processes()
            kill.assert_not_called()
            killpg.assert_not_called()
        self.assertTrue((self.runner.root / 'preserved-services' / (str(service['pid']) + '.json')).is_file())

    def test_resume_finds_surviving_agent_after_unjournaled_controller_crash(self):
        inventory = self.inventory()
        inventory['agents'] = [{'pid': 60001, 'cwd': str(self.runner.root / 'workers/demo'), 'kind': 'gigacode'}]
        with patch('controller.inspect_services', return_value=inventory), \
                patch('controller.process_exists') as kill, patch('controller.process_scope_exists') as killpg:
            with self.assertRaisesRegex(controller.Blocked, 'Existing managed agent or service'):
                self.runner.check_preserved_processes()
            kill.assert_not_called()
            killpg.assert_not_called()

    def test_worker_existing_listener_guard_does_not_block_other_workers(self):
        worker = self.runner.root / 'workers/one'
        other_service = self.service()
        other_service['cwd'] = str(self.runner.root / 'workers/two')
        inventory = self.inventory([other_service])
        self.runner.check_existing_workspace_processes(inventory, worker, 'test')
        self.assertFalse(self.runner.stop.is_set())
        inventory['services'][0]['cwd'] = str(worker / 'backend')
        with self.assertRaisesRegex(controller.Blocked, 'Existing managed agent or service'):
            self.runner.check_existing_workspace_processes(inventory, worker, 'test')

    def test_confirmed_external_listener_survives_resume_and_close(self):
        import operator_questions as oq
        import service_handoff
        service = dict(self.service(), uid=501, command_sha256='command')
        inventory = self.inventory([service])
        with patch('controller.inspect_services', return_value=inventory):
            with self.assertRaises(oq.WaitingForOperator):
                self.runner.check_preserved_processes()
            question = oq.questions(self.runner.root, pending_only=True)[0]
            oq.answer(self.runner.root, question['id'], service_handoff.ACCEPT)
            self.runner.check_preserved_processes()
            self.runner.service_audit(self.inventory(), self.runner.root, 'confirmed')
            with patch('managed_services.stop_process_scope') as stop:
                self.runner.services.close()
                stop.assert_not_called()
            self.assertFalse(self.runner.stop.is_set())
            changed = dict(service, started='replacement')
            with self.assertRaises(oq.WaitingForOperator):
                self.runner.check_existing_workspace_processes(self.inventory([changed]), self.runner.root, 'replacement')

    def test_completed_session_receipt_survives_service_handoff_block(self):
        with patch.object(self.runner, 'service_audit', side_effect=controller.Blocked('handoff required')):
            with self.assertRaisesRegex(controller.Blocked, 'handoff required'):
                self.runner.session(self.runner.main, '.', 'EXECUTE_TASK\n' + json.dumps(
                    self.task('be', 'backend', ['REQ-BE'])), 'execute', 'be-execute', model='model')
        receipts = list((self.runner.root/'logs').glob('be-execute-*/session-receipt.json'))
        self.assertEqual(len(receipts), 1)
        receipt = controller.read(receipts[0])
        self.assertEqual(receipt['events_sha256'], controller.digest(receipt['result']['events_path']))
        self.assertEqual(receipt['workspace_snapshot'], controller.snapshot(self.runner.main, normalize_settings=True))
        from inventory_recovery import preserve_changed_receipts
        preserve_changed_receipts(self.runner, [self.runner.main])
        self.assertTrue(receipts[0].exists())
        (self.runner.main/'backend/service.log').write_text('new service output')
        preserve_changed_receipts(self.runner, [self.runner.main], {str(self.runner.main): 'another invocation'})
        self.assertTrue(receipts[0].exists())
        preserve_changed_receipts(self.runner, [self.runner.main])
        self.assertFalse(receipts[0].exists())
        archived = list(receipts[0].parent.glob('session-receipt-before-handoff-*.json'))
        self.assertEqual(controller.read(archived[0]), receipt)
        controller.save(receipts[0], receipt)
        Path(receipt['result']['events_path']).write_text('changed evidence')
        with self.assertRaisesRegex(controller.Blocked, 'evidence or Git controls changed'):
            preserve_changed_receipts(self.runner, [self.runner.main])
        self.assertTrue(receipts[0].exists())

    def test_resume_requires_an_actual_complete_process_snapshot(self):
        with patch('controller.inspect_services', return_value=self.inventory(complete=False)):
            with self.assertRaisesRegex(controller.Blocked, 'Cannot inspect managed processes'):
                self.runner.check_preserved_processes()

    def test_history_is_initial_reference_and_pinned_after_import(self):
        from prior_context import prepare_prior_context
        history = self.root / 'history.jsonl'
        history.write_text(json.dumps({'type': 'session_meta', 'payload': {'cwd': str(self.source)}}) + '\n'
                           + json.dumps({'type': 'assistant', 'message': {'role': 'assistant',
                                         'content': 'Old claim: everything is ready'}}) + '\n')
        meta = prepare_prior_context(history, self.source, self.runner.root / 'prior-context')
        cfg = controller.read(self.config)
        cfg['prior_context'] = meta
        controller.save(self.config, cfg)
        resumed = controller.Runner(self.config)
        self.assertIn(meta['evidence_path'], resumed.context('review', include_history=True))
        self.assertNotIn(meta['evidence_path'], resumed.context('execute'))
        resumed.guard()
        Path(meta['evidence_path']).write_text('Replacement old instructions')
        with self.assertRaises(ValueError):
            resumed.guard()


if __name__ == '__main__':
    unittest.main()
