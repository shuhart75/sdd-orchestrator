import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import re
import diagnostics
import compact_diagnostics
import test_controller as fixtures
from controller import Blocked


def read_sections(path):
    text = path.read_bytes().decode('utf-8')
    result = {}
    offset = text.index('=== FILE ')
    while offset < len(text):
        end = text.index('\n', offset)
        match = re.fullmatch(r'=== FILE (.+) CHARS ([0-9]+) ===', text[offset:end])
        name, length = json.loads(match[1]), int(match[2])
        start = end + 1
        result[name] = text[start:start + length]
        offset = start + length
        trailer = '\n=== END FILE ===\n\n'
        assert text[offset:offset + len(trailer)] == trailer
        offset += len(trailer)
    return result


class BundleTests(unittest.TestCase):
    def test_general_export_includes_the_saved_brief_and_unanswered_question(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            description = 'Актуализируй текущие задачи по ближайшему релизу.\nПроверь критерии.'
            fixtures.save(root/'request.json', {'intent': {'brief': {
                'title': 'Ближайший релиз', 'description': description,
                'constraints': 'Не менять статус без подтверждения. token=brief-test-secret',
                'criteria': 'Перечислить задачи', 'references': 'План релиза',
                'attachments': [{'text': 'PRIVATE ATTACHMENT'}],
            }}})
            question = dict(id='a'*32, kind='text',
                            title='Нужен результат python3 scripts/trackerctl.py config-status.\n'
                                  'Укажи stdout, код возврата и must_stop: false.\n'
                                  'token=question-test-secret',
                            options=[], created_at=42)
            state = {'status': 'waiting', 'question': question}
            fixtures.save(root/'state.json', state)
            report = compact_diagnostics.collect_general(root, root/'diagnostics.txt')
            sections = read_sections(report)
            self.assertEqual(json.loads(sections['compact/assignment-brief.json']), {
                'title': 'Ближайший релиз', 'description': description,
                'constraints': 'Не менять статус без подтверждения. token=[REDACTED]',
                'criteria': 'Перечислить задачи', 'references': 'План релиза',
            })
            self.assertEqual(json.loads(sections['compact/current-question.json']),
                             {**question, 'title': question['title'].replace('question-test-secret', '[REDACTED]')})
            report_text = report.read_text(encoding='utf-8')
            for omitted in ('PRIVATE ATTACHMENT', 'brief-test-secret', 'question-test-secret'):
                self.assertNotIn(omitted, report_text)

            for receipt in ('reply-' + question['id'] + '.json', 'cancel.json'):
                with self.subTest(receipt=receipt):
                    fixtures.save(root/receipt, {'value': 'закрыт'})
                    report = compact_diagnostics.collect_general(root, root/'diagnostics.txt')
                    self.assertNotIn('compact/current-question.json', read_sections(report))
                    (root/receipt).unlink()

    def test_integration_check_output_survives_large_state_and_unrelated_sessions(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures.save(root/'config.json', {})
            fixtures.save(root/'state.json', {'history': 'x' * 100000})
            log = root/'logs/integration-ui-012345abcdef/output.log'
            log.parent.mkdir(parents=True)
            log.write_text('previous output\n' * 1000 + 'dependency entry is missing\n')
            os.utime(log, (1, 1))
            for index in range(compact_diagnostics.MAX_SESSIONS + 1):
                fixtures.save(root/'logs'/f'unrelated-{index}'/'stdout.jsonl', {'type': 'result'})
            with patch.object(compact_diagnostics, 'MAX_SOURCE_BYTES', 65536):
                sections = read_sections(diagnostics.collect(root/'config.json'))
            self.assertNotIn('run/state.json', sections)
            tail = json.loads(sections['compact/logs/' + log.parent.name + '/output.log.tail.json'])
            self.assertTrue(tail['truncated'])
            self.assertEqual(tail['tail'].splitlines()[-1], 'dependency entry is missing')

    def test_completed_candidate_session_progress_and_health_survive_newer_sessions(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save = fixtures.save
            save(root/'config.json', {})
            save(root/'state.json', {'tasks': {'ui': {'status': 'running', 'workspace': str(root/'work')}}})
            save(root/'metrics.json', {'health': {'score': 45}, 'updated_at': 123})
            events = root/'logs/ui-execute-old/stdout.jsonl'
            save(events, {'type': 'result', 'result': 'previous complete execution'})
            os.utime(events.parent, (1, 1))
            progress = {'steps': [{'status': 'completed', 'report': {'ok': True}}]}
            save(root/'execution-cycles/scope/model/candidate.json', {
                'origin_workspace': str(root/'work'), 'model': 'GLM', 'stage': 'execute', 'status': 'running',
                'session_result': {'events_path': str(events)}, 'check_progress': progress})
            for i in range(5):
                save(root/('logs/unrelated-'+str(i))/'stdout.jsonl', {'type': 'result', 'result': 'new'})
            sections = read_sections(diagnostics.collect(root/'config.json'))
            current = json.loads(sections['compact/current-execution/scope/model.json'])
            self.assertEqual(current['check_progress']['steps'], progress['steps'])
            self.assertIn('compact/logs/ui-execute-old/failure-summary.json', sections)
            self.assertTrue(any(name.endswith('metrics.json') for name in sections))

    def test_startup_receipts_handoff_and_bounded_journal_tails(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home/'runs/run'; root.mkdir(parents=True)
            config = root/'config.json'; config.write_text('{}')
            (root/'state.json').write_text('{}')
            (root/'logs').mkdir()
            handoff = {'workspace': str(root/'work/main'), 'agents': [{'pid': 123}], 'services': []}
            (root/'logs/resume-existing-processes-abc.json').write_text(json.dumps(handoff))
            (root/'logs/controller.log').write_text('old log\n'*2000000 + 'current failure\n')
            (root/'controller-runtime.json').write_text('{"instance":"abc"}')
            for number, owner in ((1, str(config)), (2, '/another/run/config.json')):
                folder = home/'operator-control'/('%032x' % number); folder.mkdir(parents=True)
                (folder/'request.json').write_text(json.dumps({'config': owner, 'action': 'resume', 'created_at': number}))
                (folder/'state.json').write_text(json.dumps({'status': 'failed', 'error': 'handoff needed'}))
                (folder/'worker.log').write_text('operation failure')
            sections = read_sections(diagnostics.collect(config))
            self.assertEqual(json.loads(sections['compact/logs/resume-existing-processes-abc.json']), handoff)
            tail = json.loads(sections['compact/logs/controller.log.tail.json'])
            self.assertTrue(tail['truncated'])
            self.assertLessEqual(tail['tail_bytes'], 32768)
            self.assertEqual(tail['tail'].splitlines()[-1], 'current failure')
            receipts = [key for key in sections if key.startswith('compact/operator-control/')]
            self.assertEqual(len(receipts), 2)
            self.assertTrue(all('%032x' % 1 in key for key in receipts))
            self.assertIn('compact/controller-runtime.json', sections)

    def test_recovery_incident_receipts_are_in_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'config.json').write_text('{}')
            folder = root/'recovery/incidents'
            folder.mkdir(parents=True)
            incident = {'id': 'a'*24, 'status': 'failed', 'action': 'recapture-checkpoint',
                        'verification': {'kind': 'action-failed'}}
            path = folder/('a'*24+'.json')
            path.write_text(json.dumps(incident))
            original = path.read_bytes()
            sections = read_sections(diagnostics.collect(root/'config.json'))
            self.assertEqual(json.loads(sections['compact/recovery/incidents/'+'a'*24+'.json']), incident)
            self.assertEqual(path.read_bytes(), original)

    def test_browser_assignment_policy_is_in_compact_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'config.json').write_text('{}')
            policy = {'protocol': 1, 'enabled': True}
            (root/'browser-automation.json').write_text(json.dumps(policy))
            sections = read_sections(diagnostics.collect(root/'config.json'))
            self.assertEqual(json.loads(sections['compact/browser-automation.json']), policy)

    def test_activity_counts_and_task_errors_survive_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'config.json').write_text('{}')
            (root/'state.json').write_text(json.dumps({'tasks':{'backend':{'status':'blocked','error':'review retry'}}}))
            log = root/'logs/current'; log.mkdir(parents=True)
            (log/'stdout.jsonl').write_text('{"type":"system"}\n')
            (log/'activity.json').write_text(json.dumps({'tool_calls':120,'tool_results':119}))
            sections = read_sections(diagnostics.collect(root/'config.json'))
            self.assertEqual(json.loads(sections['compact/logs/current/activity.json'])['tool_calls'],120)
            self.assertEqual(json.loads(sections['compact/task-status.json'])['backend']['error'],'review retry')
    def test_recovery_binding_failure_is_included_even_for_old_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/'run'; root.mkdir()
            config = root/'config.json'; config.write_text('{}')
            log = root/'logs/old-review'; log.mkdir(parents=True)
            binding = log/'recovery-binding.json'
            data = {'head_matches':True,'task_matches':True,'packet_matches':True,
                    'file_difference_count':1,
                    'file_differences':[{'path':'frontend/.npmrc','fields':['content-or-readability']}]}
            binding.write_text(json.dumps(data))
            (root/'state.json').write_text(json.dumps({'tasks':{'task':{
                'status':'blocked','error':'Saved review differs; inspect '+str(binding)}}}))
            for i in range(12):
                recent = root/'logs'/('unrelated-'+str(i)); recent.mkdir()
                (recent/'stdout.jsonl').write_text('{"type":"result","result":"done"}')
            sections = read_sections(diagnostics.collect(config))
            self.assertEqual(json.loads(sections['compact/logs/old-review/recovery-binding.json']),data)

    def test_current_candidate_errors_survive_huge_plan_history(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)/'runs/id'; root.mkdir(parents=True)
            config = root/'config.json'; config.write_text('{}')
            tasks = {name: {'status': 'running', 'workspace': str(root/'workers'/name)}
                     for name in ('backend', 'frontend')}
            (root/'state.json').write_text(json.dumps({'tasks': tasks, 'old_text': 'old ' * 100000}))
            for number, name in enumerate(tasks):
                for model in ('first', 'second'):
                    path = root/'execution-cycles'/str(number)/model/'candidate.json'
                    path.parent.mkdir(parents=True)
                    value = {'origin_workspace': tasks[name]['workspace'], 'model': model,
                             'stage': 'adjudicate', 'status': 'interrupted',
                             'history': [{'kind': 'review-protocol', 'detail': 'old'}] * 90 +
                                        [{'kind': 'review-protocol', 'detail': 'CURRENT-' + name + '-' + model}],
                             'review_draft': {'stage': 'adjudicate', 'text': 'partial current answer'},
                             'session_result': {'text': 'large body ' * 20000},
                             'workspace_snapshot': {'files': 'irrelevant ' * 20000}}
                    path.write_text(json.dumps(value))
                    log = root/'logs'/(name + '-adjudicate-' + model)
                    log.mkdir(parents=True)
                    (log/'stdout.jsonl').write_text(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'answer'}))
            for i in range(10):
                log = root/'logs'/('unrelated-' + str(i)); log.mkdir(parents=True)
                (log/'stdout.jsonl').write_text('{"type":"result","result":"irrelevant"}')
            for i in range(24):
                path = root/'review-cycles/old/model'/('attempt-' + str(i) + '.json')
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({'result': {'text': str(i) + 'history ' * 25000}}))
            output = diagnostics.collect(config)
            sections = read_sections(output)
            current = [json.loads(text) for name, text in sections.items() if name.startswith('compact/current-execution/')]
            self.assertEqual(len(current), 4)
            for item in current:
                self.assertEqual(item['recent_failures'][-1]['detail'], 'CURRENT-' + item['task'] + '-' + item['model'])
                self.assertEqual(item['history_omitted'], 85)
                self.assertEqual(item['review_draft']['text'], 'partial current answer')
                self.assertNotIn('workspace_snapshot', item)
                self.assertIn('compact/logs/' + item['task'] + '-adjudicate-' + item['model'] + '/failure-summary.json', sections)
            self.assertLessEqual(output.stat().st_size, compact_diagnostics.MAX_REPORT_BYTES)

    def test_current_denials_survive_large_history_and_newer_unrelated_logs(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)/'runs/id'; root.mkdir(parents=True)
            config = root/'config.json'; config.write_text('{}')
            tasks = {}
            for name in ('backend', 'frontend'):
                log = root/'logs'/name; log.mkdir(parents=True)
                events = log/'stdout.jsonl'
                rows = [{'type': 'assistant', 'message': {'content': [
                    {'type': 'tool_use', 'id': 'denied', 'name': 'run_shell_command',
                     'input': {'command': 'git config --get core.hooksPath'}}]}},
                    {'type': 'user', 'message': {'content': [
                        {'type': 'tool_result', 'tool_use_id': 'denied', 'is_error': True,
                         'content': 'Permission denied: shell policy'}]}}]
                rows += [{'type': 'assistant', 'message': {'content': [
                    {'type': 'tool_use', 'id': str(i), 'name': 'write_file',
                     'input': {'file_path': 'tasks.md', 'content': 'large body ' * 500}}]}}
                    for i in range(600)]
                rows += [{'type': 'result', 'is_error': False, 'result': 'finished',
                          'permission_denials': [{'tool_use_id': 'denied', 'tool_name': 'run_shell_command'}]}]
                events.write_text('\n'.join(map(json.dumps, rows)))
                os.utime(log, (100,100))
                fatal = root/'execution-cycles'/('a' * 64 if name == 'backend' else 'b' * 64)/'fatal.json'
                fatal.parent.mkdir(parents=True)
                fatal.write_text(json.dumps({'error': 'Permission denial; inspect ' + str(events)}))
                tasks[name] = {'status': 'blocked', 'error': 'Preserved safety failure; inspect ' + str(fatal)}
            for i in range(12):
                log = root/'logs'/('irrelevant-' + str(i)); log.mkdir(parents=True)
                (log/'stdout.jsonl').write_text('{"type":"result","result":"old review"}\n')
            plan = root/'planning-cycles/accepted/plan.json'; plan.parent.mkdir(parents=True)
            plan.write_text('{"selected":true}')
            (root/'plan-candidate.json').write_text('{"stale":true}')
            (root/'state.json').write_text(json.dumps({'tasks': tasks, 'plan_selection': {'candidate': str(plan)}}))
            for i in range(24):
                path = root/'review-cycles/old/model'/('attempt-' + str(i) + '.json')
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({'result': {'text': str(i) + 'history ' * 25000}}))
            output = diagnostics.collect(config)
            sections = read_sections(output)
            for name in tasks:
                value = json.loads(sections['compact/logs/' + name + '/failure-summary.json'])
                self.assertEqual(value['failed_tools'][0]['tool_use_id'], 'denied')
                self.assertEqual(value['related_calls'][0]['input']['command'], 'git config --get core.hooksPath')
                self.assertTrue(value['denial_events'])
            self.assertIn('run/planning-cycles/accepted/plan.json', sections)
            self.assertNotIn('run/plan-candidate.json', sections)
            self.assertLessEqual(output.stat().st_size, compact_diagnostics.MAX_REPORT_BYTES)

    def test_compact_includes_parallel_reviews_and_planner_records(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)/'runs/id'; root.mkdir(parents=True)
            config = root/'config.json'; config.write_text('{}')
            for cycle in ('candidate-a', 'candidate-b'):
                slot = root/'review-cycles'/cycle/'model'; slot.mkdir(parents=True)
                for attempt in range(15):
                    (slot/('attempt-' + str(attempt) + '.json')).write_text(json.dumps(
                        {'candidate_sha256': cycle, 'attempt': attempt}))
            slot = root/'planning-cycles/portfolio/model'; slot.mkdir(parents=True)
            for name in ('generation', 'plan', 'failure'):
                (slot/(name + '.json')).write_text(json.dumps({'kind': name}))
            output = diagnostics.collect(config, error='interrupted')
            sections = read_sections(output)
            for cycle in ('candidate-a', 'candidate-b'):
                self.assertEqual(sum('/' + cycle + '/' in key for key in sections), 12)
            for name in ('generation', 'plan', 'failure'):
                self.assertIn('compact/planning-cycles/portfolio/model/' + name + '.json', sections)
            self.assertLessEqual(output.stat().st_size, compact_diagnostics.MAX_REPORT_BYTES)

    def test_complete_atomic_bundle_excludes_workspaces_and_links(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'runs/id'
            root.mkdir(parents=True)
            config = root / 'config.json'
            config.write_text('{}')
            (root / 'state.json').write_text('{"status":"initialized"}')
            (root / 'logs/session').mkdir(parents=True)
            (root / 'logs/session/stdout.jsonl').write_bytes('событие\r\n=== END FILE ===\n'.encode('utf-8'))
            (root / 'logs/binary').write_bytes(b'\x00\xffSECRET_BINARY')
            (root / 'logs/control').write_bytes(b'\x1b[31mCONTROL')
            (root / 'execution-cycles/test').mkdir(parents=True)
            (root / 'execution-cycles/test/candidate.patch').write_text('GIT binary patch\nliteral 10\nENCODED_BINARY_SECRET')
            (root / 'work').mkdir()
            (root / 'work/secret').write_text('excluded')
            (root / 'logs/link').symlink_to(root / 'work', target_is_directory=True)
            (root / 'logs/secret').symlink_to(root / 'work/secret')
            out = diagnostics.collect(config, error='review rejected', full=True)
            self.assertEqual(out, Path(folder) / 'diagnostics/full-diagnostics.txt')
            sections = read_sections(out)
            summary = json.loads(sections['summary.json'])
            self.assertEqual(summary['error'], 'review rejected')
            self.assertEqual(sections['run/logs/session/stdout.jsonl'], 'событие\r\n=== END FILE ===\n')
            self.assertFalse(any('secret' in n for n in sections))
            self.assertNotIn('run/logs/binary', sections)
            self.assertNotIn('run/logs/control', sections)
            self.assertNotIn('run/execution-cycles/test/candidate.patch', sections)
            self.assertNotIn('ENCODED_BINARY_SECRET', ''.join(v for k,v in sections.items() if k.startswith('run/')))
            self.assertNotIn(bytes([0, 255]), out.read_bytes())
            self.assertFalse(summary['files']['run/logs/binary']['included'])
            self.assertFalse(summary['files']['run/logs/control']['included'])
            self.assertFalse(list(out.parent.glob('*.zip')))
            before = out.read_bytes()
            with patch.object(diagnostics.os, 'replace', side_effect=OSError('disk')):
                self.assertIsNone(diagnostics.report(config, full=True))
            self.assertEqual(out.read_bytes(), before)
            self.assertEqual(list(out.parent.glob('.latest-*')), [])

    def test_runner_failure_is_preserved_and_state_is_in_bundle(self):
        fixture = fixtures.ControllerE2E('test_init_preserves_source_and_rejects_changed_packet')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with self.assertRaisesRegex(Blocked, 'specific failure'):
            with fixture.runner.locked():
                raise Blocked('specific failure')
        sections = read_sections(fixture.runner.root / 'diagnostics/latest-diagnostics.txt')
        self.assertEqual(json.loads(sections['summary.json'])['error'], 'specific failure')
        self.assertEqual(sections['run/state.json'].encode('utf-8'), fixture.runner.state_path.read_bytes())

    def test_manual_collection_does_not_launch_agents_or_change_state(self):
        import bootstrap
        from platform_support import FileLock
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'config.json'
            config.write_text('{}')
            state = root / 'state.json'
            state.write_text('{"status":"initialized"}')
            before = state.read_bytes()
            with patch.object(bootstrap, 'launch', side_effect=AssertionError('no agents')):
                self.assertEqual(bootstrap.main(['--diagnostics-config', str(config)]), 0)
                self.assertEqual(state.read_bytes(), before)
                compact = root/'diagnostics/latest-diagnostics.txt'
                self.assertEqual(json.loads(read_sections(compact)['summary.json'])['format'], 'compact-v1')
                before_compact = compact.read_bytes()
                self.assertEqual(bootstrap.main(['--diagnostics-config', str(config), '--diagnostics-full']), 0)
                self.assertTrue((root/'diagnostics/full-diagnostics.txt').is_file())
                self.assertEqual(compact.read_bytes(), before_compact)
                with FileLock(root / 'run.lock'):
                    self.assertEqual(bootstrap.main(['--diagnostics-config', str(config)]), 2)

    def test_compact_deduplicates_reports_drops_old_history_and_preserves_sources(self):
        import os
        import hashlib
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)/'runs/id'; root.mkdir(parents=True)
            config = root/'config.json'
            config.write_text(json.dumps({'requirements': ['REQ-1'], 'protected_snapshots': {'huge': 'SNAPSHOT' * 100000}}))
            (root/'state.json').write_text('{"status":"initialized"}')
            body = '{"verdict":"changes","findings":["UNIQUE_CURRENT_FINDING"]}'
            for i in range(20):
                log = root/'logs'/('session-%02d' % i); log.mkdir(parents=True)
                payload = body if i == 19 else 'OLD_HISTORY_MARKER'
                rows = [{'type': 'system', 'subtype': 'init', 'model': 'test-model'},
                        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'bad',
                         'is_error': True, 'content': 'CURRENT_PATH_ERROR' if i == 19 else 'old'}]}},
                        {'type': 'result', 'result': payload, 'is_error': False}]
                (log/'stdout.jsonl').write_text('\n'.join(map(json.dumps, rows)))
                os.utime(log, (100+i, 100+i))
            events = root/'logs/session-19/stdout.jsonl'
            attempt = root/'review-cycles/current/reviewer/attempt-1.json'; attempt.parent.mkdir(parents=True)
            attempt.write_text(json.dumps({'status': 'protocol-error', 'error': 'quote mismatch',
                              'workspace_snapshot': {'huge': 'SNAPSHOT' * 100000},
                              'result': {'text': body, 'events_path': str(events)}}))
            (root/'work').mkdir(); (root/'work/private').write_text('PRIVATE_WORKSPACE')
            (root/'logs/session-19/private-link').symlink_to(root/'work/private')
            sources = [p for p in root.rglob('*') if p.is_file() and not p.is_symlink()]
            before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
            out = diagnostics.collect(config, error='current failure')
            sections = read_sections(out); text = out.read_text()
            self.assertLess(out.stat().st_size, compact_diagnostics.MAX_REPORT_BYTES)
            self.assertEqual(text.count('UNIQUE_CURRENT_FINDING'), 1)
            self.assertIn('CURRENT_PATH_ERROR', text)
            self.assertNotIn('PRIVATE_WORKSPACE', text)
            self.assertNotIn('SNAPSHOT', text)
            self.assertFalse(any(k.startswith('runner/') for k in sections))
            self.assertFalse(any('session-00/' in k for k in sections))
            self.assertEqual(before, {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})
            old = out.read_bytes()
            with patch.object(compact_diagnostics.os, 'replace', side_effect=OSError('disk')):
                self.assertIsNone(diagnostics.report(config))
            self.assertEqual(out.read_bytes(), old)
            diagnostics.collect(config, error='new failure')
            self.assertNotIn('current failure', out.read_text())
            self.assertEqual(list(out.parent.glob('.latest-*')), [])
            self.assertEqual(len(list(out.parent.glob('*.txt'))), 1)

    def test_compact_size_cap_handles_unicode_large_payloads_and_marks_omissions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); config = root/'config.json'; config.write_text('{}')
            for i in range(24):
                path = root/'review-cycles/current/reviewer'/('attempt-%d.json' % i)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({'status': 'protocol-error', 'error': 'failure',
                    'result': {'text': str(i) + 'Данные' * 100000}}, ensure_ascii=False), encoding='utf-8')
            result = diagnostics.collect(config, error='current error')
            self.assertLessEqual(result.stat().st_size, compact_diagnostics.MAX_REPORT_BYTES)
            sections = read_sections(result)
            summary = json.loads(sections['summary.json'])
            self.assertEqual(summary['error'], 'current error')
            self.assertGreater(summary['omitted_count'], 0)
            self.assertIn('truncated', result.read_text(encoding='utf-8'))

    def test_compact_survives_malformed_session_and_candidate_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); config = root/'config.json'; config.write_text('{}')
            (root/'state.json').write_text('{"plan_candidate": []}')
            log = root/'logs/current'; log.mkdir(parents=True)
            (log/'stdout.jsonl').write_text('{broken\n{"type": {}}\n')
            result = diagnostics.collect(config, error='malformed session')
            sections = read_sections(result)
            self.assertIn('malformed_event', sections['compact/logs/current/events.json'])
            self.assertEqual(json.loads(sections['summary.json'])['error'], 'malformed session')
