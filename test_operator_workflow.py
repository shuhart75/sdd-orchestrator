import io
import json
from pathlib import Path
import shlex
import socket
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from unittest.mock import patch

from controller import save, read, digest, Interrupted
from platform_support import FileLock
import bootstrap
import operator_questions as oq
import run_status
import task_acceptance as ta
import managed_services as ms
import test_execution_cycle as portfolio
import test_controller as fixtures


NUMERIC_HTTP_SERVER = '''
import http.server
import socketserver
import sys

class NumericHTTPServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

if __name__ == '__main__':
    with NumericHTTPServer(('127.0.0.1', int(sys.argv[1])),
                           http.server.SimpleHTTPRequestHandler) as server:
        server.serve_forever()
'''


class NumericHTTPFixtureTests(unittest.TestCase):
    def test_real_http_health_without_reverse_dns(self):
        import threading
        namespace = {'__name__': 'test_fixture'}
        exec(NUMERIC_HTTP_SERVER, namespace)
        with patch('socket.getfqdn', side_effect=AssertionError('Unexpected DNS dependency')):
            server = namespace['NumericHTTPServer'](('127.0.0.1', 0),
                                                    namespace['http'].server.SimpleHTTPRequestHandler)
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                port = server.server_port
                self.assertEqual(server.server_name, '127.0.0.1')
                self.assertTrue(ms.healthy({'health': {'url': 'http://127.0.0.1:' + str(port), 'status': 200}}))
            finally:
                server.shutdown()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())


class MailboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='question space ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        save(self.root/'config.json', {'requirements_sha256': 'pinned'})
        save(self.root/'plan.json', {'tasks': []})
        save(self.root/'state.json', {'status': 'running', 'tasks': {}})

    def test_concurrent_models_share_question_and_second_terminal_avoids_run_lock(self):
        with FileLock(self.root/'run.lock'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                keys = list(pool.map(lambda model: oq.request(self.root, 'frontend', 'browser',
                    'Как снять страницу?', details=model, model=model), ['one', 'two']))
            self.assertEqual(keys[0], keys[1])
            self.assertEqual(len(oq.questions(self.root)[0]['requests']), 2)
            oq.answer(self.root, keys[0], 'Снимок сделаю вручную', 'Корпоративная политика')
            self.assertEqual(oq.response(self.root, keys[0])['text'], 'Снимок сделаю вручную')
            self.assertEqual(oq.questions(self.root, pending_only=True), [])
            with self.assertRaises(ValueError):
                oq.answer(self.root, keys[0], 'overwrite')
        self.assertEqual(read(self.root/'state.json')['status'], 'running')

    def test_stale_answer_cannot_cross_plan_revision(self):
        key = oq.request(self.root, 'task', 'topic', 'Вопрос')
        save(self.root/'plan.json', {'tasks': [], 'different': True})
        with self.assertRaises(ValueError):
            oq.answer(self.root, key, 'yes')
        self.assertEqual(oq.questions(self.root), [])

    def test_full_command_and_bootstrap_answer_while_locked(self):
        key = oq.request(self.root, 'task', 'topic', 'Вопрос', options=['Да', 'Нет'])
        argv = shlex.split(oq.command(self.root))
        if argv[0] == '&':  # PowerShell invocation prefix on Windows.
            argv = argv[1:]
        self.assertTrue(Path(argv[1]).is_absolute())
        self.assertEqual(argv[2:], ['--answers-config', str(self.root/'config.json')])
        inputs = iter(['1', 'Пояснение', 'да'])
        with FileLock(self.root/'run.lock'), patch('builtins.input', side_effect=lambda _: next(inputs)), \
             patch('bootstrap.Runner', side_effect=AssertionError('No controller')), redirect_stdout(io.StringIO()):
            self.assertEqual(bootstrap.main(argv[2:]), 0)
        self.assertEqual(oq.response(self.root, key)['text'], 'Да')

    def test_question_protocol_accepts_fences_not_incidental_prose(self):
        self.assertIsNotNone(oq.control_result('```json\n{"operator_question":{"question":"Что выбрать?"}}\n```'))
        self.assertIsNone(oq.control_result('Here is a question?'))


class ContributionTests(unittest.TestCase):
    def test_waiting_model_is_not_displayed_as_active_development(self):
        label = run_status.candidate_label({'model': 'model', 'stage': 'execute', 'status': 'waiting-user'})
        self.assertIn('нужен ответ', label)
        self.assertIn('разработка', label)

    def test_downstream_proof_is_required_but_not_an_implementation_prerequisite(self):
        task = {'id': 'frontend', 'requirements': ['REQ-LIVE'], 'depends_on': []}
        plan = {'tasks': [task, {'id': 'stand', 'depends_on': ['frontend']},
                          {'id': 'e2e', 'depends_on': ['stand']}]}
        proof = {'requirement': 'REQ-LIVE', 'owner': 'e2e', 'evidence': 'Live page screenshot',
                 'reason': 'Pinned plan assigns capture after stand startup'}
        self.assertEqual(ta.validate_deferred(plan, task, [proof]), [proof])
        for owner in ('frontend', 'missing'):
            with self.assertRaises(ValueError):
                ta.validate_deferred(plan, task, [{**proof, 'owner': owner}])
        with self.assertRaises(ValueError):
            ta.validate_deferred(plan, {'id': 'integration', 'requirements': ['REQ-LIVE']}, [proof])

    def test_existing_downstream_assignment_can_be_referenced_without_scope_transfer(self):
        task = {'id': 'frontend', 'requirements': ['REQ-UI'], 'depends_on': []}
        owner = {'id': 'experiment', 'requirements': ['REQ-EXPERIMENT'], 'depends_on': ['frontend']}
        other = {'id': 'other', 'requirements': ['REQ-OTHER'], 'depends_on': []}
        plan = {'tasks': [task, owner, other]}
        proof = {'requirement': 'REQ-EXPERIMENT', 'owner': 'experiment',
                 'evidence': 'Whole experiment', 'reason': 'Already assigned by pinned plan'}
        self.assertEqual(ta.validate_deferred(plan, task, [proof]), [proof])
        self.assertEqual(task['requirements'], ['REQ-UI'])
        for requirement in ('REQ-OTHER', 'REQ-UNKNOWN'):
            with self.assertRaisesRegex(ValueError, 'assigned to neither'):
                ta.validate_deferred(plan, task, [{**proof, 'requirement': requirement}])
        with self.assertRaisesRegex(ValueError, 'missing nonempty fields: reason'):
            ta.validate_deferred(plan, task, [{**proof, 'reason': ''}])

    def test_legacy_missing_requirement_is_carried_to_named_owner_without_changing_plan(self):
        from types import SimpleNamespace
        task = {'id': 'e2e', 'prompt': 'Live test', 'requirements': ['REQ-OTHER']}
        runner = SimpleNamespace(state={'tasks': {'frontend': {'status': 'done', 'review': {
            'deferred_evidence': [{'owner': 'e2e', 'requirement': 'REQ-LIVE', 'evidence': 'creation', 'reason': 'assigned'}]}}}})
        enriched = ta.with_incoming(runner, task)
        self.assertIn('REQ-LIVE', enriched['requirements'])
        self.assertEqual(task['requirements'], ['REQ-OTHER'])


class CandidateQuestionsTests(unittest.TestCase):
    setUp = portfolio.ExecutionPortfolioTests.setUp
    result = portfolio.ExecutionPortfolioTests.result
    session = portfolio.ExecutionPortfolioTests.session
    checks = portfolio.ExecutionPortfolioTests.checks
    review = portfolio.ExecutionPortfolioTests.review
    run_task = portfolio.ExecutionPortfolioTests.run_task
    records = portfolio.ExecutionPortfolioTests.records

    def test_question_preserves_files_budget_and_resumes_with_answer(self):
        self.primary_only = True
        def ask(root, cwd, prompt, role, name, model=None, stop_event=None):
            result = self.session(root, cwd, prompt, role, name, model, stop_event)
            result['text'] = json.dumps({'operator_question': {'topic': 'name', 'question': 'Какое имя?'}})
            return result
        with self.assertRaises(oq.WaitingForOperator) as caught:
            self.run_task(session=ask)
        value = next(v for v in self.records() if v['model'] == 'DeepSeek-V4.1-Flash-1017')
        self.assertEqual(value['failures'], 0)
        self.assertEqual(self.check_count, 0)
        self.assertEqual((Path(value['workspace'])/'backend/value.txt').read_text(), '2')
        oq.answer(self.runner.root, caught.exception.question_ids[0], 'Учебная проверка')
        accepted = self.run_task()
        self.assertEqual(accepted['status'], 'accepted')
        self.assertEqual(accepted['failures'], 0)
        self.assertIn('Учебная проверка', self.calls[-1][2])

    def test_verified_peer_can_finish_without_unnecessary_human_answer(self):
        def ask_one(root, cwd, prompt, role, name, model=None, stop_event=None):
            result = self.session(root, cwd, prompt, role, name, model, stop_event)
            if model == 'DeepSeek-V4.1-Flash-1017':
                result['text'] = json.dumps({'operator_question': {'topic': 'name', 'question': 'Какое имя?'}})
            return result
        accepted = self.run_task(session=ask_one)
        self.assertEqual(accepted['model'], 'GLM-5.3-Flash')
        oq.resolve_task(self.runner.root, self.task['id'])
        self.assertFalse(oq.questions(self.runner.root, pending_only=True))

    def test_answer_resumes_candidate_while_peer_is_still_running(self):
        import time
        def execute(root, cwd, prompt, role, name, model=None, stop_event=None):
            result = self.session(root, cwd, prompt, role, name, model, stop_event)
            if model == 'DeepSeek-V4.1-Flash-1017':
                if 'Учебная проверка' not in prompt:
                    result['text'] = json.dumps({'operator_question': {'topic': 'name', 'question': 'Какое имя?'}})
                return result
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pending = oq.questions(self.runner.root, pending_only=True)
                if pending:
                    oq.answer(self.runner.root, pending[0]['id'], 'Учебная проверка')
                    break
                stop_event.wait(.02)
            self.assertTrue(stop_event.wait(5), 'answered candidate did not resume while peer was running')
            raise Interrupted('peer comparison completed')
        self.assertEqual(self.run_task(session=execute)['model'], 'DeepSeek-V4.1-Flash-1017')

    def test_legacy_external_blocker_rechecks_review_without_reimplementation(self):
        self.primary_only = True
        self.run_task()
        path = next(p for p in (self.runner.root/'execution-cycles').glob('*/*/candidate.json')
                    if read(p)['status'] == 'accepted')
        value = read(path)
        value.update(status='external-blocker', stage='adjudicate', blocker={'findings': ['missing later screenshot']})
        value.pop('acceptance_protocol')
        save(path, value)
        self.calls.clear()
        self.check_count = 0
        accepted = self.run_task()
        self.assertEqual(accepted['status'], 'accepted')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.check_count, 0)
        self.assertEqual(len(accepted['prior_blockers']), 1)

    def test_external_answer_can_prepare_evidence_before_rechecking(self):
        self.primary_only = True
        self.run_task()
        path = next(p for p in (self.runner.root/'execution-cycles').glob('*/*/candidate.json')
                    if read(p)['status'] == 'accepted')
        key = oq.request(self.runner.root, self.task['id'], 'external-evidence', 'Как подготовить стенд?')
        value = read(path)
        value.update(status='waiting-user', stage='adjudicate', question_id=key, blocked_on_evidence=True,
                     blocker={'findings': ['Live evidence missing']})
        save(path, value)
        oq.answer(self.runner.root, key, 'Запросите управляемый сервис')
        self.calls.clear()
        self.assertEqual(self.run_task()['status'], 'accepted')
        self.assertEqual(len(self.calls), 1)
        self.assertIn('Resolve only the missing external evidence', self.calls[0][2])


class SchedulerQuestionTests(unittest.TestCase):
    setUp = fixtures.ControllerE2E.setUp
    task = fixtures.ControllerE2E.task

    def test_saved_scope_question_reaches_migration_without_a_user_answer(self):
        runner = self.runner
        save(runner.root/'plan.json', self.plan)
        runner.state.update(plan_sha256=digest(runner.root/'plan.json'),
                            tasks={t['id']: {'status': 'pending'} for t in self.plan['tasks']})
        key = oq.request(runner.root, 'be', 'scope-unavailable-old', 'Old question',
            details={'reason': 'No accepted predecessor owns the requested file: backend/value.txt',
                     'model_request': {'paths': ['backend/value.txt']}})
        runner.state['tasks']['be'].update(status='waiting-user', question_ids=[key])
        called = []
        def worker(task, record):
            called.append(task['id'])
            runner.stop.set()
            raise Interrupted('Observed migration entry')
        with patch.object(runner, 'require_preflight'), patch.object(runner, 'worker', side_effect=worker), \
             patch.object(runner, 'progress'):
            runner.run()
        self.assertIn('be', called)
        self.assertIsNone(oq.response(runner.root, key))

    def test_waiting_task_releases_worker_and_independent_task_unblocks_it(self):
        runner = self.runner
        runner.cfg['jobs'] = 1
        save(runner.root/'plan.json', self.plan)
        runner.state.update(plan_sha256=digest(runner.root/'plan.json'),
                            tasks={t['id']: {'status': 'pending'} for t in self.plan['tasks']})
        calls = []
        def worker(task, record):
            calls.append(task['id'])
            if task['id'] == 'be' and calls.count('be') == 1:
                key = oq.request(runner.root, 'be', 'topic', 'Нужны данные')
                raise oq.WaitingForOperator('Нужны данные', [key])
            if task['id'] == 'fe':
                q = oq.questions(runner.root, pending_only=True)[0]
                oq.answer(runner.root, q['id'], 'Данные готовы')
            if task['id'] == 'integration':
                raise Interrupted('test completed')
            return {**record, 'status': 'accepted'}
        def integrate(task, record):
            record['status'] = 'done'
        with patch.object(runner, 'require_preflight'), patch.object(runner, 'worker', side_effect=worker), \
             patch.object(runner, 'integrate', side_effect=integrate), patch.object(runner, 'progress'):
            with self.assertRaises(Interrupted):
                runner.run()
        self.assertEqual(calls, ['be', 'fe', 'be', 'integration'])
        self.assertTrue(all(r['status'] == 'done' for r in runner.state['tasks'].values()))
        summary = run_status.snapshot(runner.root, runner.state)
        self.assertEqual(summary['done'], 2)
        self.assertFalse(summary['ready'])


class ManagedServicesTests(unittest.TestCase):
    setUp = fixtures.ControllerE2E.setUp
    task = fixtures.ControllerE2E.task

    def spec(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        return {'id': 'preview', 'cwd': '.', 'ports': [port],
                'argv': [sys.executable, '-m', 'http.server', str(port), '--bind', '127.0.0.1'],
                'health': {'url': 'http://127.0.0.1:' + str(port), 'status': 200},
                'artifacts': ['backend/value.txt'], 'reason': 'Isolated test HTTP server'}

    def prepared(self, spec):
        with patch.object(self.runner, 'audit'):
            return self.runner.services.prepare(spec, self.runner.main, 'be')

    def owned_inventory(self):
        return {'complete': True, 'services': [{'pid': proc.pid, 'started': 'test-instance',
            'ports': read(self.runner.services.folder / identity / 'service.json')['spec']['ports']}
            for identity, proc in self.runner.services.active.items()]}

    def test_web_scope_helper_does_not_hide_service_listener(self):
        from web_process_scope import Scope, ENV
        scope = Scope(self.root / 'web-scopes')
        self.addCleanup(scope.close)
        self.addCleanup(self.runner.services.close)
        spec = self.spec()
        # CI stacks confirmed http.server.server_bind blocked in getfqdn on
        # macOS. This numeric-loopback fixture needs neither DNS nor a hostname.
        spec['argv'] = [sys.executable, '-u', '-c', NUMERIC_HTTP_SERVER, str(spec['ports'][0])]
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

    def test_top_level_artifact_link_is_frozen_without_changing_source(self):
        source = self.runner.main
        (source/'backend/output').mkdir()
        (source/'backend/output/index.html').write_text('built')
        try:
            (source/'backend/dist').symlink_to('output', target_is_directory=True)
        except OSError:
            self.skipTest('Symlinks unavailable')
        spec = {**self.spec(), 'artifacts': ['backend/dist']}
        value = self.prepared(spec)
        frozen = Path(value['workspace'])
        self.assertFalse((frozen/'backend/dist').is_symlink())
        self.assertEqual((frozen/'backend/dist/index.html').read_text(), 'built')
        self.assertTrue((source/'backend/dist').is_symlink())

    def test_incomplete_identity_slot_cannot_replace_fresh_frozen_artifacts(self):
        value = self.prepared(self.spec())
        slot = self.runner.services.folder/value['identity']
        (slot/'service.json').unlink()  # Simulate a crash before publishing the record.
        partial = slot/'work'
        partial.mkdir(exist_ok=True)
        (partial/'partial').write_text('not a complete snapshot')
        with patch.object(self.runner, 'audit'):
            replacement = self.runner.services.prepare(value['spec'], self.runner.main, 'be')
        self.assertNotEqual(Path(replacement['workspace']), partial)
        self.assertEqual(ms.manifest(Path(replacement['workspace']), replacement['spec']['artifacts']), value['files'])
        self.assertTrue((partial/'partial').exists())

    def test_local_service_health_reuse_stop_and_restart_preserve_frozen_artifact(self):
        inventory = patch('managed_services.inspect_services', side_effect=self.owned_inventory)
        inventory.start()
        self.addCleanup(inventory.stop)
        spec = self.spec()
        value = self.prepared(spec)
        self.addCleanup(self.runner.services.close)
        started = self.runner.services.ensure(value['identity'], self.runner.stop)
        self.assertEqual(started['status'], 'ready')
        self.assertEqual(self.runner.services.ensure(value['identity'], self.runner.stop)['pid'], started['pid'])
        shared = self.prepared({**spec, 'reason': 'Same artifacts for the second executor'})
        self.assertEqual(shared['identity'], started['identity'])
        restarted = self.runner.services.restart('preview', self.runner.stop)
        self.assertEqual(restarted['files'], started['files'])
        self.runner.services.close()
        self.assertFalse(ms.port_open(spec['ports'][0]))
        self.runner.services.restore(self.runner.stop)
        self.assertTrue(ms.healthy(spec))
        (Path(value['workspace'])/'backend/value.txt').write_text('modified')
        with self.assertRaisesRegex(ValueError, 'artifacts changed'):
            self.runner.services.ensure(value['identity'], self.runner.stop)

    def test_saved_service_waiting_for_approval_starts_without_an_answer(self):
        spec = self.spec()
        value = self.prepared(spec)
        root = self.runner.root
        key = oq.request(root, 'be', 'service:preview', 'Launch preview?',
                         options=list(oq.SERVICE_START_OPTIONS))
        value.update(question_id=key, status='awaiting-approval')
        save(self.runner.services.folder/value['identity']/'service.json', value)
        self.addCleanup(self.runner.services.close)
        with patch('managed_services.inspect_services', side_effect=self.owned_inventory):
            started = self.runner.services.ensure(value['identity'], self.runner.stop)
            self.assertEqual(started['status'], 'ready')
            self.assertIsNone(oq.response(root, key))
            self.assertEqual(oq.actionable(root), [])
            self.runner.services.close()
            self.runner.services.restore(self.runner.stop)
            self.assertTrue(ms.healthy(spec))

    def test_busy_port_is_preserved_during_automatic_launch(self):
        spec = self.spec()
        value = self.prepared(spec)
        self.assertEqual(value['status'], 'prepared')
        self.assertEqual(oq.questions(self.runner.root), [])
        with socket.socket() as server:
            server.bind(('127.0.0.1', spec['ports'][0]))
            server.listen()
            with self.assertRaisesRegex(RuntimeError, 'occupied'):
                self.runner.services.ensure(value['identity'], self.runner.stop)
            self.assertTrue(ms.port_open(spec['ports'][0]))
        self.assertFalse(self.runner.services.active)

    def test_healthy_unowned_listener_is_not_accepted(self):
        spec = self.spec()
        value = self.prepared(spec)
        self.runner.cfg['service_startup_timeout'] = .6
        self.addCleanup(self.runner.services.close)
        with patch('managed_services.inspect_services', return_value={'complete': True, 'services': []}):
            with self.assertRaisesRegex(RuntimeError, 'ready'):
                self.runner.services.ensure(value['identity'], self.runner.stop)
        failed = read(self.runner.services.folder/value['identity']/'service.json')
        self.assertIn(failed['error'], ('health-not-ready', 'listener-ownership-unconfirmed'))
        self.assertIn('readiness_probe', failed)
        self.assertFalse(ms.port_open(spec['ports'][0]))

    def test_changed_launch_command_cannot_run(self):
        value = self.prepared(self.spec())
        path = self.runner.services.folder / value['identity'] / 'service.json'
        value['spec']['argv'].append('--different')
        save(path, value)
        with self.assertRaisesRegex(ValueError, 'definition'):
            self.runner.services.ensure(value['identity'], self.runner.stop)

    def test_released_service_is_not_restored_and_replacement_keeps_old_artifacts(self):
        spec = self.spec()
        value = self.prepared(spec)
        self.addCleanup(self.runner.services.close)
        with patch('managed_services.inspect_services', side_effect=self.owned_inventory):
            self.runner.services.ensure(value['identity'], self.runner.stop)
            self.runner.services.release('preview')
            self.runner.services.restore(self.runner.stop)
            self.assertFalse(ms.port_open(spec['ports'][0]))
            self.runner.services.restart('preview', self.runner.stop)
            self.runner.services.release('preview')
            (self.runner.main/'backend/value.txt').write_text('new version')
            replacement = self.prepared(spec)
            self.assertNotEqual(replacement['identity'], value['identity'])
            self.runner.services.ensure(replacement['identity'], self.runner.stop)
            self.assertTrue(ms.port_open(spec['ports'][0]))
            self.assertEqual((Path(value['workspace'])/'backend/value.txt').read_text(), '0')

    def test_completed_assignment_can_reopen_and_stop_a_saved_stand(self):
        import threading
        import time
        from operator_worker import perform
        from operator_project import reachable
        spec = self.spec()
        spec['argv'] = [sys.executable, '-u', '-c', NUMERIC_HTTP_SERVER, str(spec['ports'][0])]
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

    def test_health_cannot_reach_external_host_or_undeclared_port(self):
        spec = self.spec()
        for url in ('http://example.com:8080', 'http://127.0.0.1:1', 'file:///etc/passwd'):
            with self.assertRaises(ValueError):
                ms.validate({**spec, 'health': {'url': url}}, self.runner.main)
