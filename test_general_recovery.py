import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from controller import read, save


class GeneralRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / 'materials'
        self.source.mkdir()

    def new_task(self):
        # Start at the saved request. The web application creates these via a separate API.
        key = uuid.uuid4().hex
        save(self.root / 'control' / key / 'request.json', {
            'action': 'new',
            'intent': {'brief': {'project': str(self.source), 'description': 'Подготовить документ'}},
            'workspace': {'source_mode': 'folder', 'project': 'example'},
        })
        return key

    def test_general_read_only_planning_recovers_from_classification_refusal(self):
        for denial in (
            'Plan mode could not determine whether this shell command is read-only, and no approval '
            'surface is available. The command was not run; Plan mode remains active.',
            'Plan mode blocked this shell command because it was classified as state-modifying. '
            'Do not retry it through wrappers or obfuscation; continue read-only investigation and include the action in the plan.',
        ):
            with self.subTest(denial=denial):
                self.check_general_plan_retry(denial)

    def check_general_plan_retry(self, denial):
        import json
        from operator_worker import perform
        from transport import parse_events

        task = self.new_task()
        folder = self.root/'control'/task
        replies = iter([
            {'sources': ['AGENTS.md'], 'steps': [{'id': 'a', 'title': 'Read source', 'mode': 'read',
                'depends_on': [], 'check': 'Find source'}]},
            {'result': 'Found source'}, {'accepted': True}, {'result': 'Result verified'},
        ])
        denied_logs = []

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            self.assertEqual(approval_mode, 'plan')
            if not denied_logs:
                denied_logs.append(log)
                log.mkdir(parents=True)
                rows = [
                    {'type': 'assistant', 'message': {'content': [
                        {'type': 'tool_use', 'id': 'shell', 'name': 'run_shell_command'},
                        {'type': 'tool_use', 'id': 'read', 'name': 'read_file'}]}},
                    {'type': 'user', 'message': {'content': [
                        {'type': 'tool_result', 'tool_use_id': 'shell', 'is_error': True, 'content': denial},
                        {'type': 'tool_result', 'tool_use_id': 'read', 'is_error': True,
                         'content': 'File not found: .workspace-state/source-import.json'}]}},
                    {'type': 'result', 'subtype': 'success', 'result': '{"result":"unverified"}',
                     'permission_denials': [{'tool_use_id': 'shell', 'tool_name': 'run_shell_command'}]},
                ]
                events = log/'stdout.jsonl'
                events.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
                return {**parse_events(events), 'returncode': 0}
            if log.name.startswith('planning-'):
                self.assertIn('Не повторяй отклонённую команду', prompt)
            return {'ok': True, 'text': json.dumps(next(replies))}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session) as invoke:
            self.assertEqual(perform(folder), 0)
        self.assertEqual(invoke.call_count, 5)
        self.assertEqual(read(folder/'state.json')['result'], 'Result verified')
        self.assertEqual(read(denied_logs[0]/'session-status.json')['outcome'], 'failed')

    def test_general_interrupted_write_reconciles_saved_command_stdout(self):
        from operator_worker import perform
        from transport import parse_events

        task = self.new_task()
        folder = self.root/'control'/task
        report = '{"status":"fully-synchronized","next_action":null}'
        writable = {'sources':[], 'steps':[dict(id='c',title='Синхронизация',mode='write',
                                                depends_on=[],check='Подтвердить состояние репозиториев')]}
        modes = []

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            modes.append(approval_mode)
            if 'Спланируй только' in prompt:
                return {'ok':True,'text':json.dumps(writable)}
            if approval_mode == 'auto-edit':
                self.assertEqual(modes.count('auto-edit'), 1)
                rows = [
                    {'type':'assistant','message':{'content':[
                        {'type':'tool_use','id':'sync','name':'run_shell_command'},
                        {'type':'tool_use','id':'inspect','name':'run_shell_command'}]}},
                    {'type':'user','message':{'content':[
                        {'type':'tool_result','tool_use_id':'sync','is_error':False,'content':report},
                        {'type':'tool_result','tool_use_id':'inspect','is_error':True,
                         'content':'Shell security policy denied this command: inline Python is blocked.'}]}},
                    {'type':'result','subtype':'success','permission_denials':[
                        {'tool_use_id':'inspect','tool_name':'run_shell_command'}]},
                ]
                log.mkdir(parents=True)
                events = log/'stdout.jsonl'
                events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
                return {**parse_events(events), 'returncode':0}
            if 'Предыдущая попытка записи' in prompt:
                data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
                self.assertEqual(data['saved_evidence'][0]['text'], report)
                return {'ok':True,'text':'{"result":"Синхронизация сверена по отчёту"}'}
            if 'Проверь критерий шага' in prompt:
                return {'ok':True,'text':'{"accepted":true}'}
            return {'ok':True,'text':'{"result":"Все шаги подтверждены"}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session):
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(modes, ['plan', 'auto-edit', 'plan', 'plan', 'plan'])
        step, = read(folder/'general-plan.json')['steps']
        self.assertEqual(step['status'], 'done')
        self.assertIn('command_evidence_sha256', step['attempts'][0])

    def test_general_questions_are_researched_before_asking_the_operator(self):
        from operator_worker import perform, WebUI
        task = self.new_task()
        folder = self.root/'control'/task
        responses = ['{"question":"Где данные?"}', '{"answer":"В папке input"}',
                     '{"question":"Какой выбор утверждён?"}', '{"needs_user":true}',
                     '{"sources":[],"steps":[{"id":"a","mode":"read","depends_on":[],"title":"Отчёт","check":"указан источник"}]}',
                     '{"result":"Готово"}', '{"correction":"Укажите источник"}',
                     '{"result":"Источник input"}', '{"accepted":true}', '{"result":"Источник input"}']
        with patch('bootstrap.find_cli', return_value='gigacode'), patch(
                'general_assignment.run_session', side_effect=[dict(ok=True, text=s) for s in responses]), patch.object(
                WebUI, 'ask', return_value='Вариант Б') as ask:
            self.assertEqual(perform(folder), 0)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(ask.call_args.args, ('text', 'Какой выбор утверждён?'))
        self.assertEqual(read(folder/'state.json')['result'], 'Источник input')
        self.assertEqual(read(folder/'state.json')['answers'][0]['operator'], 'Вариант Б')

    def test_step_decision_retries_partial_search_using_the_saved_check_receipt(self):
        from general_evidence import step_binding
        from general_plan import FINAL
        from operator_worker import perform, WebUI
        from transport import parse_events

        folder = self.root/'control'/self.new_task()
        prerequisite = dict(id='check', mode='read', title='Проверить источник', check='Источник подтверждён',
                            depends_on=[], status='done', result='Проверка прошла',
                            operation='fixture.read', operation_revision='a'*64, arguments={},
                            check_attempt='b'*32)
        step = dict(id='reviewed', mode='write', title='Проверить запись', check='Запись подтверждена',
                    depends_on=['check'], status='question', resume_phase='review',
                    candidate='Запись выполнена', question='Где точный источник?')
        save(folder/'general-plan.json', dict(steps=[prerequisite, step], sources=[], answers=[]))
        save(folder/'registered-checks'/('b'*32+'.json'), dict(
            status='passed', operation='fixture.read', attempt='b'*32, after='a'*64,
            binding=step_binding(prerequisite), arguments={}, data={'proof': 'receipt fixture'}))
        sessions = []

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            role = log.name.partition('-')[0]
            sessions.append(log.name)
            self.assertEqual(approval_mode, 'plan')
            if FINAL in prompt:
                return {'ok': True, 'text': '{"result":"Проверено"}'}
            data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
            if role == 'decision':
                self.assertEqual(data['step']['question'], step['question'])
                self.assertIn('receipt fixture', data['registered_check_reports']['check']['data'])
                self.assertNotIn('plan', data)
                if len(sessions) == 2:
                    self.assertIn('Поиск прервался и вернул частичные совпадения', prompt)
                    return {'ok': True, 'text': '{"use_check":"check"}'}
                log.mkdir(parents=True)
                events = log/'stdout.jsonl'
                rows = [
                    {'type':'assistant', 'message':{'content':[
                        {'type':'tool_use','id':'search','name':'grep_search'}]}},
                    {'type':'user', 'message':{'content':[
                        {'type':'tool_result','tool_use_id':'search','is_error':True,
                         'content': ('Found 10 matches\n[Search stopped early — partial result: 10 matches collected '
                                     'before the search timed out. More matches may exist; narrow the '
                                     'search (a more specific path, pattern, or glob filter) to complete it.]')}]}},
                    {'type':'result', 'subtype':'success', 'result':'{"answer":"Непроверенное совпадение"}'},
                ]
                events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
                return {**parse_events(events), 'returncode':0}
            self.assertEqual(role, 'review')
            self.assertEqual(data['step']['candidate'], step['candidate'])
            self.assertIn('Сверь критерий по принятой штатной проверке check', data['step_answers'][0]['auditor'])
            return {'ok': True, 'text': '{"accepted":true}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session), \
                patch.object(WebUI, 'poll_answer') as ask:
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
            ask.assert_not_called()
        self.assertEqual([name.partition('-')[0] for name in sessions], ['decision', 'decision', 'review', 'review'])
        plan = read(folder/'general-plan.json')
        self.assertEqual(plan['steps'][0], prerequisite)
        self.assertEqual(plan['steps'][1]['result'], step['candidate'])
        self.assertEqual(plan['steps'][1]['recovery_history'][0]['session'], sessions[0])
        self.assertEqual([item['phase'] for item in plan['steps'][1]['attempts']], ['decision', 'decision', 'review'])

    def test_saved_tool_outcomes_are_checked_independently_after_resume(self):
        from controller import Interrupted
        from general_plan import FINAL, RECONCILE
        from operator_worker import perform
        from transport import parse_events

        url = 'https://example.org/modules'
        navigate, snapshot, screenshot = ('mcp__playwright__browser_' + suffix
                                          for suffix in ('navigate', 'snapshot', 'take_screenshot'))
        for missing in (None, navigate, snapshot):
            with self.subTest(missing=missing):
                task = self.new_task()
                folder = self.root/'control'/task
                observed = []

                def agent(cli, cwd, prompt, log, *, approval_mode, **kwargs):
                    role = log.name.partition('-')[0]
                    observed.append(role)
                    if role == 'planning':
                        plan = dict(sources=[], steps=[
                            dict(id='open', title='Открыть страницу', check='Адрес и заголовок подтверждены',
                                 mode='write', depends_on=[], required_tools=[navigate, snapshot]),
                            dict(id='follow', title='Подготовить итог упорядоченной проверки',
                                 check='Итог готов', mode='read', depends_on=['open']),
                        ])
                        return dict(ok=True, text=json.dumps(plan))
                    if role == 'execution':
                        rows, denials = [], []
                        for index, name in enumerate((navigate, snapshot, screenshot)):
                            key = str(index)
                            denied = name in (missing, screenshot)
                            if denied:
                                denials.append(dict(tool_name='tool_call', tool_use_id=key))
                            rows.extend([
                                {'type':'assistant','message':{'content':[
                                    dict(type='tool_use', id=key, name='tool_call',
                                         input=dict(name=name, arguments={'url':url} if name == navigate else {}))]}},
                                {'type':'user','message':{'content':[
                                    dict(type='tool_result', tool_use_id=key, is_error=denied,
                                         content='Permission denied: command was not run' if denied else
                                         'Page URL: ' + url + '\nPage Title: Modules')]}},
                            ])
                        rows.append(dict(type='result', subtype='success', permission_denials=denials,
                                         result='{"result":"Unverified prose"}'))
                        log.mkdir(parents=True)
                        events = log/'stdout.jsonl'
                        events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
                        return dict(parse_events(events), returncode=0)
                    self.assertEqual(approval_mode, 'plan')
                    data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
                    report = data['tool_reports']['open']
                    self.assertEqual(report['actions'][2]['status'], 'denied')
                    if missing:
                        self.assertIn(RECONCILE, prompt)
                        self.assertIn(missing, report['missing_required_tools'])
                        # A premature result from the verifier cannot unlock the dependent step.
                        return dict(ok=True, text='{"result":"Claimed complete"}')
                    self.assertNotIn(RECONCILE, prompt)
                    self.assertEqual(report['missing_required_tools'], [])
                    raise Interrupted('Остановлено до завершения ревью')

                with patch('bootstrap.find_cli', return_value='gigacode'), patch(
                        'general_assignment.run_session', side_effect=agent):
                    self.assertEqual(perform(folder), 2 if missing else 130, read(folder/'state.json'))
                saved = read(folder/'general-plan.json')
                self.assertEqual(saved['steps'][0]['status'], 'blocked' if missing else 'review')
                self.assertEqual(saved['steps'][1]['status'], 'pending')
                self.assertEqual(observed.count('execution'), 1)
                if missing:
                    self.assertNotIn('research', observed)
                    continue

                observed.clear()
                def resumed(cli, cwd, prompt, log, *, approval_mode, **kwargs):
                    role = log.name.partition('-')[0]
                    observed.append(role)
                    self.assertEqual(approval_mode, 'plan')
                    if FINAL in prompt:
                        self.assertIn('Page Title: Modules', prompt)
                        return dict(ok=True, text='{"result":"Проверено"}')
                    data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
                    if data['step']['id'] == 'open' or role == 'research':
                        self.assertIn('Page Title: Modules', data['tool_reports']['open']['actions'][1]['result'])
                    return dict(ok=True, text='{"accepted":true}' if role == 'review'
                                else '{"result":"Итог сохранён"}')

                with patch('bootstrap.find_cli', return_value='gigacode'), patch(
                        'general_assignment.run_session', side_effect=resumed):
                    self.assertEqual(perform(folder), 0, read(folder/'state.json'))
                self.assertEqual(observed, ['review', 'research', 'review', 'review'])
                self.assertEqual([step['status'] for step in read(folder/'general-plan.json')['steps']],
                                 ['done', 'done'])
