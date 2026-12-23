import json
from pathlib import Path
import unittest
from unittest.mock import patch

from controller import digest, read, save
import managed_services as ms
from test_operator_workflow import ManagedServicesFixture


class WebServiceTests(ManagedServicesFixture, unittest.TestCase):
    def test_web_scope_helper_does_not_hide_service_listener(self):
        from web_process_scope import Scope, ENV
        scope = Scope(self.root / 'web-scopes')
        self.addCleanup(scope.close)
        self.addCleanup(self.runner.services.close)
        spec = self.spec()
        value = self.prepared(spec)
        self.runner.env[ENV] = str(scope.folder)
        self.runner.cfg['service_startup_timeout'] = 15
        try:
            started = self.runner.services.ensure(value['identity'], self.runner.stop)
        except RuntimeError as exc:
            # Only synthetic test-server output, never arbitrary user service logs.
            # TemporaryDirectory cleanup would otherwise destroy the root cause.
            failed = read(self.runner.services.folder/value['identity']/'service.json')
            log = Path(failed['log'])
            tail = log.read_bytes()[-8192:].decode('utf-8', errors='replace') if log.is_file() else '(missing)'
            scope_errors = {name: read(scope.folder/name) for name in ('error.json', 'guardian.json')
                            if (scope.folder/name).is_file()}
            self.fail(str(exc) + '\nSynthetic server launch output:\n' + tail
                      + '\nScope diagnostics: ' + json.dumps(scope_errors))
        self.assertEqual(started['status'], 'ready')
        self.assertTrue(started['listener_identities'])

    def test_completed_assignment_can_reopen_and_stop_a_saved_stand(self):
        import threading
        import time
        from operator_worker import perform
        from operator_project import reachable
        spec = self.spec()
        runner = self.runner
        value = self.prepared(spec)
        self.addCleanup(runner.services.close)
        with patch('managed_services.inspect_services', side_effect=self.owned_inventory):
            runner.services.ensure(value['identity'], runner.stop)
            runner.services.release('preview')
            runner.state.update(status='complete', tasks={'be': {
                'status': 'done', 'requested_services': [value['identity']]}})
            runner.persist()
            save(runner.root/'readiness.json', {'required_complete': True})
            folder = self.root/'preview-op'
            save(folder/'request.json', {'action': 'preview', 'config': str(self.config),
                                         'config_sha256': digest(self.config)})
            outcomes = []
            with patch('operator_worker.Runner', return_value=runner):
                thread = threading.Thread(target=lambda: outcomes.append(perform(folder)))
                thread.start()
                try:
                    deadline = time.monotonic() + 12
                    status = folder/'state.json'
                    while thread.is_alive() and time.monotonic() < deadline:
                        if status.is_file() and read(status).get('phase') == 'preview-ready':
                            break
                        time.sleep(.025)
                    self.assertEqual(read(status).get('phase'), 'preview-ready', read(status))
                    self.assertTrue(reachable(spec['health']['url']))
                    self.assertEqual(read(runner.root/'state.json')['status'], 'complete')
                finally:
                    runner.stop.set()
                    thread.join(15)
            self.assertEqual(outcomes, [0])
            self.assertFalse(ms.port_open(spec['ports'][0]))
