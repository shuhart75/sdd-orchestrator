from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from bind_read import bind, retry_read
from compact_diagnostics import collect_general
from controller import Interrupted, read, save
from general_evidence import step_binding
from general_plan import GeneralPlan, validate_plan
from operator_worker import WebUI, perform
import project_reads
from project_checks import MODES, STAND, TRACKER, ProjectChecks, register
from test_diagnostics import read_sections
from transport import parse_events, planning_search_timeout_only


class RegisteredProjectChecksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root/'project with spaces'
        scripts = self.project/'scripts'
        scripts.mkdir(parents=True)
        (scripts/'trackerctl.py').write_text('from tracker_workflow import main\nraise SystemExit(main())\n',
                                             encoding='utf-8')
        (scripts/'tracker_sessions.py').write_text('from project_layout import CONFIG_STOP\n', encoding='utf-8')
        (scripts/'project_layout.py').write_text('CONFIG_STOP = 3\n', encoding='utf-8')
        (scripts/'tracker_workflow.py').write_text(
            'import json, os, sys\nfrom pathlib import Path\n'
            'def main():\n'
            '    from tracker_sessions import CONFIG_STOP\n'
            '    assert sys.argv[1:] == ["config-status"]\n'
            '    path = Path(os.environ["ANALYST_HARNESS_STATE_ROOT"]) / "tracker-config.json"\n'
            '    report = {"path": str(path), **json.loads(path.read_text())}\n'
            '    print(json.dumps(report))\n'
            '    print("token=fixture-test-secret", file=sys.stderr)\n'
            '    return CONFIG_STOP if report["must_stop"] else 0\n', encoding='utf-8')
        self.registry_dir = self.root/'registry'
        self.registry_dir.mkdir()
        self.state_root = self.project/'alternate state'
        self.tracker_config = self.state_root/'tracker-config.json'
        save(self.tracker_config, dict(status='tracker-config-ready', must_stop=False, gaps=[],
                                       allowed_next_action='begin'))
        self.folder = self.root/'assignment'
        self.folder.mkdir()
        save(self.folder/'request.json', {'action': 'new', 'intent': {'brief': {
            'project': str(self.project), 'description': 'Проверить Tracker и локальный стенд'}},
            'workspace': {'source_mode': 'folder', 'project': 'example'}})

    def configure(self, **kwargs):
        with patch.dict('os.environ', ANALYST_HARNESS_STATE_ROOT=self.state_root.name):
            return register(self.registry_dir, self.project, **kwargs)

    def run_assignment(self, registry, agent):
        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=agent):
            return perform(self.folder, check_registry=registry)

    def test_saved_denied_check_recovers_without_asking_the_operator(self):
        command = 'python3 scripts/trackerctl.py config-status'
        original_check = f'`{command}` выполнен отдельно без пайпов; при остановке соблюдён контракт.'
        accepted = dict(id='accepted', mode='read', title='Accepted', check='Verified', depends_on=[],
                        status='done', result='Saved evidence')
        gate = dict(id='gate', mode='read', title='Tracker stop gate', check=original_check,
                    depends_on=['accepted'], status='pending')
        save(self.folder/'general-plan.json', dict(sources=[], answers=[], steps=[accepted, gate]))
        registry = self.configure(tracker=True)
        denied_calls = []

        def denied(cli, cwd, prompt, log, **kwargs):
            self.assertEqual(kwargs['approval_mode'], 'plan')
            if log.name.startswith('decision-'):
                raise Interrupted('Stopped after the denied reads')
            self.assertTrue(log.name.startswith('research-'))
            denied_calls.append(log.name)
            rows = [
                {'type':'assistant', 'message':{'content':[
                    {'type':'tool_use', 'id':'call', 'name':'run_shell_command',
                     'input':{'command':command, 'directory':str(self.project)}}]}},
                {'type':'user', 'message':{'content':[
                    {'type':'tool_result', 'tool_use_id':'call', 'is_error':True,
                     'content':'Plan mode could not determine whether this shell command is read-only, '
                               'and no approval surface is available. The command was not run; '
                               'Plan mode remains active.'}]}},
                {'type':'result', 'subtype':'success',
                 'permission_denials':[{'tool_name':'run_shell_command', 'tool_use_id':'call'}],
                 'result':'{"result":"Unverified claim"}'},
            ]
            log.mkdir(parents=True)
            events = log/'stdout.jsonl'
            events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
            return {**parse_events(events), 'returncode':0}

        # Reproduce the legacy state after the model's retry is also denied.
        with patch.object(GeneralPlan, 'recover_registered_check', return_value=False), \
                patch.object(WebUI, 'poll_answer', side_effect=Interrupted('Stopped at old question')):
            self.assertEqual(self.run_assignment(registry, denied), 130)
        legacy_plan = read(self.folder/'general-plan.json')
        parked = legacy_plan['steps'][1]
        failure = parked.pop('resolving_read')
        parked.update(status='question', decision='f'*32, resume_phase='read', question=failure, recovery_note=failure)
        save(self.folder/'general-plan.json', legacy_plan)
        self.assertEqual(len(denied_calls), 2)

        calls = []
        def resumed(cli, cwd, prompt, log, **kwargs):
            self.assertEqual(kwargs['approval_mode'], 'plan')
            self.assertTrue(log.name.startswith('review-'))
            self.assertIn('tracker-config-ready', prompt)
            self.assertIn(original_check, prompt)
            calls.append(log.name)
            return {'ok':True, 'text':('{"accepted":true}' if len(calls) == 1
                                      else '{"result":"Tracker gate confirmed."}')}

        with patch.object(WebUI, 'poll_answer') as ask:
            self.assertEqual(self.run_assignment(registry, resumed), 0, read(self.folder/'state.json'))
            ask.assert_not_called()
        previous, recovered = read(self.folder/'general-plan.json')['steps']
        self.assertEqual(previous, accepted)
        self.assertEqual(recovered['status'], 'done')
        self.assertEqual(recovered['operation'], TRACKER)
        self.assertEqual(recovered['mode'], 'write')
        self.assertEqual(recovered['check'], original_check)
        self.assertEqual(recovered['depends_on'], gate['depends_on'])
        receipts = list((self.folder/'registered-checks').glob('*.json'))
        self.assertEqual(len(receipts), 1)
        self.assertEqual(read(receipts[0])['binding'], step_binding(recovered))
        self.assertEqual(len(calls), 2)

    def test_recovery_matches_only_registered_invocation_and_project(self):
        checks = ProjectChecks(self.configure(tracker=True), self.project)
        command = 'python3 scripts/trackerctl.py config-status'
        criterion = f'`{command}` выполнен'
        self.assertEqual(checks.recovery_operation(criterion, {'command':command}), TRACKER)
        self.assertEqual(checks.recovery_operation(
            criterion, {'command':f'cd "{self.project}" && {command}'}), TRACKER)
        for call in ({'command':command + ' && git status'}, {'command':command, 'directory':str(self.root)},
                     {'command':command, 'is_background':True}):
            self.assertIsNone(checks.recovery_operation(criterion, call))
        self.assertIsNone(checks.recovery_operation('Другой критерий', {'command':command}))
        self.assertIsNone(ProjectChecks(None, self.project).recovery_operation(criterion, {'command':command}))

    def test_project_reads_transfer_checked_data_and_reuse_receipt(self):
        adapter = self.root/'adapter.py'
        adapter.write_text(
            'import json, sys\nfrom pathlib import Path\n'
            'request = json.load(sys.stdin)\n'
            'with Path(request["operation"] + ".calls").open("a") as log: log.write("run\\n")\n'
            'if request["operation"] == "fixture.resolve":\n'
            '    result = {"run_id": "RUN-23"}\n'
            'elif request["operation"] == "fixture.verify":\n'
            '    result = {"evidence": "verified"}\n'
            'else:\n'
            '    assert request["arguments"] == {"run_id": "RUN-23"}\n'
            '    result = {"state": "applied"}\n'
            'print(json.dumps({"message": "Confirmed", "data": result}))\n', encoding='utf-8')
        manifest = self.root/'manifest.json'
        save(manifest, dict(version=1, script=adapter.name, operations={
            'fixture.resolve': dict(title='Resolve', check='Resolved ID', parameters={}),
            'fixture.verify': dict(title='Verify', check='Verified evidence', parameters={}),
            'fixture.status': dict(title='Inspect', check='Confirmed status',
                                   parameters={'run_id':'RUN-[0-9]+'}),
        }))
        registry = self.configure(read_operations=manifest)
        adapter.write_text('raise RuntimeError("source changed after registration")\n', encoding='utf-8')
        proposal = dict(sources=[], steps=[
            dict(id='resolve', title='Resolve', check='Resolved ID', mode='read', depends_on=[],
                 operation='fixture.resolve'),
            dict(id='verify', title='Verify', check='Verified evidence', mode='read', depends_on=[],
                 operation='fixture.verify'),
            dict(id='research', title='Inspect', check='Inspected sources', mode='read', depends_on=[]),
            dict(id='status', title='Inspect', check='Confirmed status', mode='read', depends_on=['resolve', 'verify'],
                 operation='fixture.status', arguments={'run_id':{'step':'resolve','field':'run_id'}}),
        ])
        ready = threading.Barrier(3, timeout=8)
        invoke = project_reads.invoke

        def invoke_with_overlap(registry, operation, config, arguments, project, assignments, cancel):
            if operation in ('fixture.resolve', 'fixture.verify'):
                ready.wait()
            return invoke(registry, operation, config, arguments, project, assignments, cancel)

        def agent(cli, cwd, prompt, log, **kwargs):
            if 'Спланируй только' in prompt:
                self.assertIn('RUN-[0-9]+', prompt)
                calls = [
                    ('list_directory', 'a', "Error listing directory: ENOENT: no such file or directory, stat 'optional'"),
                    ('grep_search', 'b', 'ripgrep timed out'),
                ]
                rows = [
                    {'type':'assistant', 'message':{'content':[
                        {'type':'tool_use', 'id':key, 'name':name} for name, key, _ in calls]}},
                    {'type':'user', 'message':{'content':[
                        {'type':'tool_result', 'tool_use_id':key, 'is_error':True, 'content':error}
                        for _, key, error in calls]}},
                    {'type':'result', 'subtype':'success', 'is_error':False, 'result':json.dumps(proposal)},
                ]
                log.mkdir(parents=True)
                events = log/'stdout.jsonl'
                def write(rows):
                    events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')

                write(rows)
                result = {**parse_events(events), 'returncode':0}
                self.assertTrue(planning_search_timeout_only(result))
                self.assertFalse(planning_search_timeout_only({**result, 'timed_out':True}))
                self.assertFalse(planning_search_timeout_only({**result, 'text':'different draft'}))
                rows[0]['message']['content'][0]['name'] = 'run_shell_command'
                write(rows)
                self.assertFalse(planning_search_timeout_only({**parse_events(events), 'returncode':0}))
                rows[0]['message']['content'][0]['name'] = 'list_directory'
                write(rows)
                return result
            if 'Выполни только указанный шаг' in prompt:
                ready.wait()
                return {'ok':True, 'text':'{"result":"Sources inspected."}'}
            if 'Проверь критерий шага' in prompt:
                return {'ok':True, 'text':'{"accepted":true}'}
            self.assertIn('Независимо проверь', prompt)
            self.assertIn('applied', prompt)
            self.assertIn('RUN-23', prompt)
            return {'ok':True, 'text':'{"result":"Confirmed status."}'}

        with patch('project_reads.invoke', side_effect=invoke_with_overlap):
            self.assertEqual(self.run_assignment(registry, agent), 0, read(self.folder/'state.json'))
        steps = read(self.folder/'general-plan.json')['steps']
        last = steps[-1]
        path = self.folder/'registered-checks'/(last['check_attempt'] + '.json')
        receipt = read(path)
        self.assertEqual(receipt['arguments'], {'run_id':'RUN-23'})
        self.assertEqual(receipt['data'], {'state':'applied'})
        receipts = [read(self.folder/'registered-checks'/(step['check_attempt']+'.json')) for step in steps[:2]]
        self.assertLess(max(item['started_at'] for item in receipts), min(item['finished_at'] for item in receipts))
        self.assertLessEqual(max(item['finished_at'] for item in receipts), receipt['started_at'])

        # Losing the step update after the receipt was saved must not rerun a read.
        receipt['finished_at'] = 1
        save(path, receipt)
        plan = read(self.folder/'general-plan.json')
        plan['steps'][-1]['status'] = 'running'
        save(self.folder/'general-plan.json', plan)
        self.assertEqual(self.run_assignment(registry, agent), 0, read(self.folder/'state.json'))
        for name in ('fixture.resolve', 'fixture.verify', 'fixture.status'):
            self.assertEqual((self.project/(name + '.calls')).read_text().splitlines(), ['run'])

        checks = ProjectChecks(registry, self.project)
        with self.assertRaisesRegex(ValueError, 'Недопустимое значение'):
            validate_plan(dict(sources=[], steps=[dict(
                proposal['steps'][-1], depends_on=[], arguments={'run_id':'RUN-23; touch a'})]),
                checks.plan_operations())

    def test_bind_read_resumes_delivery_layout_with_prior_steps_accepted(self):
        manifest = Path(__file__).with_name('tools')/'project-reads/coda.json'
        scripts = self.project/'scripts'
        (scripts/'workspace.py').write_text(
            'import sys\nfrom pathlib import Path\n'
            'assert sys.argv[1:] == ["project-root"]\nprint(Path.cwd()/"documents")\n', encoding='utf-8')
        quarter = '2026-Q4'
        key = 'feature-v2'
        relative = f'quarters/{quarter}/features/feature/deliveries/v2'
        feature = self.project/'documents'/relative
        (feature/'execution').mkdir(parents=True)
        (feature/'execution/tasks.md').touch()
        (scripts/'project_layout.py').write_text(
            f'def layout(project): return {{"deliveries": {{{key!r}: {{"quarter": {quarter!r}}}}}}}\n'
            f'def feature_root(project, key): return project/{relative!r}\n'
            'def exchange_binding(project, key): return {"delivery_key":key}\n'
            'def quarter_root(project, quarter): return project/"quarters"/quarter\n', encoding='utf-8')
        run_id = '20261209T073817Z-1440b325'
        scope = dict(kind='release', provider='sbertrek', ids=['TEST-7'])
        (scripts/'tracker_workflow.py').write_text(
            f'def verified_result(run_id):\n    assert run_id == {run_id!r}\n'
            f'    return {{"reconciled_sha256": "fixture"}}, {{"scope": {scope!r}}}\n', encoding='utf-8')
        (scripts/'tracker_release.py').write_text(
            'def release_owners(project, result):\n'
            f'    return {{"selected_features":[{key!r}], "items":[], "ownership_ready":True, '
            f'"blockers":[], "ownership_table":"{key}"}}\n', encoding='utf-8')
        previous = dict(id='config', title='Approved source', check='Source available', mode='read',
                        depends_on=[], status='done', result='Source ready')
        question = 'Техническая ошибка чтения.'
        waiting = dict(id='layout', title='Разрешить корни затронутых поставок', check='Paths resolved',
                       mode='read', depends_on=['config'], status='question', resume_phase='read',
                       question=question, recovery_note=question, decision='a'*32)
        save(self.folder/'general-plan.json', dict(sources=[], answers=[], steps=[previous, waiting]))
        save(self.folder/'state.json', dict(status='waiting', question={'id':waiting['decision']}))
        args = dict(run_id=run_id, release='TEST-7')
        replacement = 'coda.release-layout'
        with self.assertRaisesRegex(ValueError, 'технической ошибкой'):
            bind(self.folder, self.project, previous['id'], replacement, args, manifest)
        self.assertEqual(bind(self.folder, self.project, waiting['title'], replacement, args, manifest), 'layout')
        self.assertEqual(bind(self.folder, self.project, waiting['title'], replacement, args, manifest), 'layout')
        self.assertEqual(read(self.folder/'state.json')['status'], 'stopped')
        registry = self.configure(read_operations=manifest)

        def agent(cli, cwd, prompt, log, **kwargs):
            self.assertIn('Независимо проверь', prompt)
            self.assertIn(relative, prompt)
            self.assertIn('Source ready', prompt)
            return {'ok':True, 'text':'{"result":"Checked selected delivery."}'}

        self.assertEqual(self.run_assignment(registry, agent), 0, read(self.folder/'state.json'))
        plan = read(self.folder/'general-plan.json')
        self.assertEqual(plan['steps'][0], previous)
        self.assertEqual(plan['read_replacements'][0]['step'], waiting)
        receipt = read(self.folder/'registered-checks'/(plan['steps'][1]['check_attempt']+'.json'))
        delivery, = receipt['data']['deliveries']
        self.assertEqual(delivery['feature_root'], relative)
        self.assertEqual(delivery['quarter_root'], f'quarters/{quarter}')
        self.assertEqual(delivery['tasks_file'], relative+'/execution/tasks.md')
        self.assertEqual(delivery['limitations'], ['Отсутствует execution/qa-groups.json.'])

    def test_retry_report_receives_large_receipt_from_transitive_read_dependency(self):
        checked = dict(id='comparison', title='Compare evidence', check='Comparison confirmed',
                       status='done', mode='read', depends_on=[], result='Comparison ready',
                       operation='fixture.comparison', operation_revision='a'*64, arguments={},
                       check_attempt='b'*32)
        summary = dict(id='summary', title='Collect conclusions', check='Conclusions confirmed',
                       status='done', mode='read', depends_on=['comparison'], result='Conclusions ready')
        parked = dict(id='report', title='Prepare report', check='Report references actual evidence',
                      status='question', mode='read', depends_on=['summary'], decision='c'*32,
                      question='Technical read failure', recovery_note='Technical read failure',
                      recovery={'read':{'cause':'tool-permission'}}, resume_phase='read',
                      recovery_history=[{'phase':'read','detail':'Technical read failure'}])
        groups = [{'members': ['x'*20]*15, 'fact': 'verified evidence ' + str(i)} for i in range(58)]
        data = {'groups': groups, 'source': 'fixture'}
        self.assertGreater(len(json.dumps(data)), 18_000)
        self.assertLess(len(json.dumps(data)), 32_768)
        receipt = self.folder/'registered-checks'/(checked['check_attempt'] + '.json')
        save(receipt, dict(operation=checked['operation'], attempt=checked['check_attempt'],
                           after=checked['operation_revision'], binding=step_binding(checked),
                           status='passed', arguments={}, data=data))
        saved_receipt = receipt.read_bytes()
        save(self.folder/'general-plan.json', dict(sources=[], answers=[], steps=[checked, summary, parked]))
        save(self.folder/'state.json', dict(status='waiting', question={'id': parked['decision']}))
        with self.assertRaisesRegex(ValueError, 'технической ошибкой'):
            retry_read(self.folder, self.project, checked['id'])
        self.assertEqual(retry_read(self.folder, self.project, parked['title']), 'report')
        self.assertEqual(retry_read(self.folder, self.project, parked['title']), 'report')
        self.assertEqual(read(self.folder/'state.json')['status'], 'stopped')
        self.assertIsNone(read(self.folder/'state.json')['question'])
        pending = read(self.folder/'general-plan.json')['steps'][-1]
        self.assertEqual(pending['recovery_history'], parked['recovery_history'])
        self.assertEqual(pending['status'], 'pending')
        ui = Mock(folder=self.folder)
        with patch('general_plan.REGISTERED_CONTEXT_LIMIT', 1):
            report = GeneralPlan(ui, None, None, {'project':'fixture'}).check_reports([checked])['comparison']
            self.assertTrue(report['data_shortened'])
            self.assertEqual(Path(report['receipt_file']), receipt)
            self.assertNotIn('data', report)
        calls = []

        def agent(cli, cwd, prompt, log, **kwargs):
            self.assertEqual(kwargs['approval_mode'], 'plan')
            self.assertIn('В режиме plan не вызывай shell', prompt)
            self.assertIn('verified evidence 57', prompt)
            self.assertIn('"data_shortened": false', prompt)
            if 'Выполни только указанный шаг' in prompt:
                calls.append('report')
                return {'ok':True, 'text':'{"result":"Report with evidence."}'}
            if 'Проверь критерий шага' in prompt:
                calls.append('report-review')
                return {'ok':True, 'text':'{"accepted":true}'}
            self.assertIn('Независимо проверь', prompt)
            calls.append('final-review')
            return {'ok':True, 'text':'{"result":"Report accepted."}'}

        self.assertEqual(self.run_assignment(None, agent), 0, read(self.folder/'state.json'))
        plan = read(self.folder/'general-plan.json')
        self.assertEqual(plan['steps'][:2], [checked, summary])
        self.assertEqual(plan['answers'], [])
        self.assertEqual(receipt.read_bytes(), saved_receipt)
        self.assertEqual(calls, ['report', 'report-review', 'final-review'])
        self.assertEqual(read(self.folder/'state.json')['status'], 'succeeded')

    def test_two_registered_checks_run_from_normal_assignment_and_reuse_saved_receipt(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(503 if len(requests) == 1 else 200)
                self.end_headers()

            def log_message(self, *args):
                pass

        with patch('socket.getfqdn', return_value='127.0.0.1'):
            server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        registry = self.configure(tracker=True, stand_url=f'http://127.0.0.1:{server.server_port}/ready')
        # Later workspace edits do not replace the registered executable.
        (self.project/'scripts/tracker_workflow.py').write_text('raise ValueError("changed workspace")\n')
        roles = []

        def agent(cli, cwd, prompt, log, **kwargs):
            if 'Спланируй только' in prompt:
                roles.append('planning')
                self.assertIn('"registered_checks"', prompt)
                return {'ok': True, 'text': json.dumps({'sources': [], 'steps': [
                    dict(id='tracker', title='Tracker', check='ready', depends_on=[], mode=MODES[TRACKER],
                         operation=TRACKER),
                    dict(id='stand', title='Стенд', check='ready', depends_on=['tracker'], mode=MODES[STAND],
                         operation=STAND),
                ]})}
            roles.append('review')
            self.assertIn('EXIT=0', prompt)
            self.assertIn('HTTP 200', prompt)
            self.assertIn('"registered_check_reports"', prompt)
            self.assertIn('tracker-config-ready', prompt)
            self.assertIn('"exit_code": 0', prompt)
            return {'ok': True, 'text': '{"result":"Обе проверки прошли."}'}

        self.assertEqual(self.run_assignment(registry, agent), 0, read(self.folder/'state.json'))
        self.assertEqual(requests, ['/ready', '/ready'])
        self.assertEqual(roles, ['planning', 'review'])
        plan = read(self.folder/'general-plan.json')
        tracker, stand = plan['steps']
        self.assertEqual([tracker['status'], stand['status']], ['done', 'done'])
        self.assertNotIn('question', read(self.folder/'state.json'))
        receipts = self.folder/'registered-checks'
        tracker_receipt = read(receipts/(tracker['check_attempt'] + '.json'))
        self.assertEqual(tracker_receipt['exit_code'], 0)
        self.assertEqual(json.loads(tracker_receipt['stdout'])['path'], str(self.tracker_config))
        self.assertEqual([p['http_status'] for p in read(receipts/(stand['check_attempt']+'.json'))['probes']],
                         [503, 200])
        sections = read_sections(collect_general(self.folder, self.folder/'diagnostics.txt'))
        report = json.loads(sections['compact/registered-checks/' + tracker['check_attempt'] + '.json'])
        self.assertEqual(report['stderr'].splitlines(), ['token=[REDACTED]'])

        # There is a durable result, but the worker exited before advancing the step.
        tracker.update(status='running')
        tracker.pop('result')
        save(self.folder/'general-plan.json', plan)
        with patch('project_checks.tracker_status', side_effect=AssertionError('unexpected repeat')):
            self.assertEqual(self.run_assignment(registry, agent), 0, read(self.folder/'state.json'))
        self.assertEqual(read(self.folder/'general-plan.json')['steps'][0]['check_attempt'], tracker['check_attempt'])
        self.assertEqual(roles, ['planning', 'review', 'review'])

    def test_effectful_check_with_missing_receipt_cannot_be_repeated(self):
        step, = validate_plan({'sources': [], 'steps': [
            dict(id='tracker', title='Tracker', check='ready', depends_on=[], mode='write', operation=TRACKER),
        ]}, [TRACKER])
        step.update(status='running', check_attempt='a'*32)
        save(self.folder/'general-plan.json', dict(steps=[step], sources=[], answers=[]))
        agent = Mock(side_effect=AssertionError('no model session expected'))
        with patch('project_checks.tracker_status', side_effect=AssertionError('unexpected repeat')):
            self.assertEqual(self.run_assignment(self.configure(tracker=True), agent), 2)
        self.assertIn('нет квитанции', read(self.folder/'state.json')['error'])
        agent.assert_not_called()

    def test_tracker_asks_its_actual_question_and_checks_the_updated_config(self):
        ready = read(self.tracker_config)
        question = 'Какие проекты SberTrek входят в область чтения?'
        save(self.tracker_config, dict(status='tracker-config-incomplete', gaps=['projects.sbertrek'],
                                       must_stop=True, allowed_next_action='ask-user', next_question=question,
                                       response_contract={'type': 'exact-single-question', 'text': question,
                                                          'additional_text_forbidden': True}))
        step = dict(id='tracker', title='Tracker', check='ready', depends_on=[], mode='write', operation=TRACKER)
        agent = Mock(return_value={'ok': True, 'text': '{"result":"Проверка завершена."}'})

        def answer(key, kind, title):
            self.assertEqual((kind, title), ('text', question))
            current = read(self.folder/'general-plan.json')['steps'][0]
            report = read(self.folder/'registered-checks'/(current['check_attempt'] + '.json'))
            self.assertEqual((current['status'], report['exit_code']), ('question', 3))
            save(self.tracker_config, ready)
            return 'Обновил настройку'

        save(self.folder/'general-plan.json',
             dict(steps=validate_plan({'steps': [step], 'sources': []}, [TRACKER]), sources=[], answers=[]))
        with patch('operator_worker.WebUI.poll_answer', side_effect=answer) as pending:
            self.assertEqual(self.run_assignment(self.configure(tracker=True), agent), 0,
                             read(self.folder/'state.json'))
        pending.assert_called_once()
        agent.assert_called_once()
        self.assertEqual(len(list((self.folder/'registered-checks').glob('*.json'))), 2)

    def test_unregistered_action_or_invalid_mode_cannot_enter_plan(self):
        step = dict(id='a', title='test', mode='read', depends_on=[], check='test', operation=TRACKER)
        with self.assertRaisesRegex(ValueError, 'штатную проверку'):
            validate_plan({'sources': [], 'steps': [step]}, [TRACKER])
        with self.assertRaisesRegex(ValueError, 'штатную проверку'):
            validate_plan({'sources': [], 'steps': [{**step, 'operation': 'python arbitrary.py'}]}, [TRACKER])
        with self.assertRaisesRegex(ValueError, 'HTTP-адрес'):
            self.configure(stand_url='http://example.com:8080/ready')
