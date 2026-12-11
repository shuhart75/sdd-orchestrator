import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import uuid

from controller import read, save
from operator_actions import Actions
from operator_workspace import Workspace, project_key, agent_reply


class ProjectWorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root/'materials'
        self.source.mkdir()
        server = Mock(config=None)
        server.runs.return_value = []
        server.actions = Actions(self.root/'control', scope=Mock())
        self.workspace = Workspace(server, server.actions.folder)
        self.project = self.workspace.command(dict(action='project', name='Материалы', kind='Общий',
                                              source_mode='folder', source=str(self.source)))['project']

    def new_task(self):
        key = uuid.uuid4().hex
        payload = dict(id=key, action='new', project=self.project, text='Подготовить документ')
        self.assertEqual(self.workspace.command(payload), self.workspace.command(payload))
        return key

    def test_template_extract_save_and_replay_pin_the_edited_brief(self):
        key = self.new_task()
        folder = self.workspace.server.actions.path(key)
        save(folder/'state.json', dict(status='succeeded', general=True))
        save(folder/'general-plan.json', dict(steps=[dict(title='Собрать материалы', check='Проверить список')]))
        draft = self.workspace.assignment_section(self.project, key, 'template')
        self.assertEqual(draft['steps'], ['Собрать материалы. Проверка: Проверить список'])
        self.assertNotIn('attachments', draft['brief'])
        identity = uuid.uuid4().hex
        payload = dict(project=self.project, action='save-template', template_id=identity,
                       version=0, template=draft['brief'])
        self.assertEqual(self.workspace.command(payload)['saved']['version'], 1)
        self.assertEqual(self.workspace.command(payload)['saved']['version'], 1)
        restarted = Workspace(self.workspace.server, self.root/'control')
        template, = restarted.view(None, self.project)['templates']
        replay = dict(id=uuid.uuid4().hex, action='new', project=self.project, text='Обновить документ',
                      template={**template, 'criteria': 'Есть источники'})
        task = restarted.command(replay)['task']
        request = read(restarted.server.actions.path(task)/'request.json')
        self.assertEqual(request['intent']['brief']['criteria'], 'Есть источники')
        self.assertEqual(request['intent']['brief']['description'], 'Обновить документ')
        self.assertEqual(request['workspace']['template'], {'id': identity, 'version': 1})
        restarted.command({**payload, 'version': 1, 'template': {**draft['brief'], 'title': 'Новая версия'}})
        self.assertEqual(restarted.command(replay), {'task': task})
        with self.assertRaisesRegex(ValueError, 'обновился'):
            restarted.command({**replay, 'id': uuid.uuid4().hex})
        with self.assertRaisesRegex(ValueError, 'учётные данные'):
            restarted.command({**payload, 'version': 2, 'template': {**draft['brief'], 'constraints': 'password=dummy'}})

    def test_changes_use_saved_assignments_and_task_commits(self):
        from workspace import git
        root = self.root/'runs'/'development'
        work = root/'work'/'main'
        work.mkdir(parents=True)
        git(work, 'init')
        git(work, 'config', 'user.email', 'fixture@example.com')
        git(work, 'config', 'user.name', 'Fixture')
        tracked = work/'result.txt'
        tracked.write_text('baseline\n', encoding='utf-8')
        git(work, 'add', 'result.txt')
        git(work, 'commit', '-m', 'initial')
        base = git(work, 'rev-parse', 'HEAD')
        tracked.write_text('integrated\n', encoding='utf-8')
        git(work, 'add', 'result.txt')
        git(work, 'commit', '-m', 'integrate change')
        head = git(work, 'rev-parse', 'HEAD')
        tracked.write_text('working tree only\n', encoding='utf-8')
        config = root/'config.json'
        save(config, {'source': str(self.source), 'baseline': base})
        save(root/'state.json', {'status': 'running', 'main_head': head, 'tasks': {
            'implementation': {'status': 'done', 'integration_base': base, 'integrated_head': head}}})
        key = project_key(str(config))
        self.workspace.server.runs.return_value = [dict(key=key, name='development', source=str(self.source),
                                                       config=str(config), status='running')]
        current = self.workspace.assignment_section(self.project, key, 'changes')
        self.assertEqual(current['files'], [{'path': 'result.txt', 'status': 'M'}])
        self.assertFalse(current['accepted'])
        task = self.workspace.assignment_section(self.project, key, 'changes', key='implementation')
        self.assertTrue(task['accepted'])
        patch = self.workspace.assignment_section(self.project, key, 'changes', head=head, path='result.txt')
        self.assertIn('+integrated', patch['text'])
        self.assertNotIn('working tree only', patch['text'])
        with self.assertRaisesRegex(ValueError, 'Версия изменилась'):
            self.workspace.assignment_section(self.project, key, 'changes', head=base, path='result.txt')
        with self.assertRaisesRegex(ValueError, 'другому|не найдено'):
            self.workspace.assignment_section('other', key, 'changes')

    def test_template_followup_preserves_inferred_development_project(self):
        source = self.root/'legacy-source'
        config = self.root/'runs'/'legacy'/'config.json'
        save(config, {'source': str(source)})
        save(config.parent/'state.json', {'status': 'complete', 'main_head': 'a'*40})
        save(config.parent/'readiness.json', {'required_complete': True})
        run_key, project = project_key(str(config)), project_key(str(source))
        self.workspace.server.runs.return_value = [dict(key=run_key, name='legacy', source=str(source),
                                                       config=str(config), status='complete')]
        identity = uuid.uuid4().hex
        item = dict(title='Проверить проект', description='Проверить изменения')
        template = self.workspace.command(dict(project=project, action='save-template', template_id=identity,
                                               version=0, template=item))['saved']
        task = self.workspace.command(dict(project=project, action='new', id=uuid.uuid4().hex,
                                          text=item['description'], base=run_key, template=template))['task']
        view = self.workspace.view(task, project)
        record = next(p for p in view['projects'] if p['id'] == project)
        self.assertEqual((record['name'], record['source']), ('legacy-source', str(source)))
        self.assertEqual(view['templates'], [template])

    def test_journal_reports_recorded_candidates_and_fresh_operation_separately(self):
        from operator_journal import development
        import time
        now = time.time()
        root = self.root/'runs'/'journal'
        save(root/'config.json', {'execution_models': ['one']})
        save(root/'state.json', {'status': 'running', 'tasks': {'feature': {'status': 'running'}}})
        save(root/'plan.json', {'tasks': [{'id': 'feature', 'depends_on': []}]})
        save(root/'progress'/'one.json', {'task': 'feature', 'model': 'one', 'stage': 'checks',
                                        'status': 'running', 'attempt': 2,
                                        'metrics_events': [{'at': now, 'attempt': 1, 'stage': 'execute', 'ok': False}]})
        save(root/'console-status.json', {'observed_at': now, 'operations': [
            {'task_id': 'feature', 'title': 'Проверяем результат', 'model': 'one', 'activity': {}},
            {'task_id': 'integration', 'title': 'Не этот шаг'}]})
        journal = development(root, 'feature', True)
        self.assertEqual(journal['variants'][0]['events'][0]['attempt'], 1)
        self.assertEqual([op['title'] for op in journal['operations']], ['Проверяем результат'])
        self.assertEqual(development(root, 'feature', False)['operations'], [])
        self.assertEqual(development(root, 'stage:integration', True)['operations'][0]['title'], 'Не этот шаг')

    def test_parallel_wizards_and_scoped_retries(self):
        first, second = self.new_task(), self.new_task()
        self.assertEqual(self.workspace.server.actions.scope.launch.call_count, 2)
        folder = self.root/'control'/first
        qid = uuid.uuid4().hex
        save(folder/'state.json',dict(status='waiting',question={'id':qid,'kind':'confirm','title':'Продолжить?',
                                                                'created_at': 100, 'options':['Да','Нет']}))
        command = dict(action='reply',task=second,project=self.project,operation=first,question=qid,value=0)
        with self.assertRaises(ValueError):
            self.workspace.command(command)
        command['task'] = first
        self.assertEqual(self.workspace.command(command), {'saved':True})
        self.assertEqual(self.workspace.command(command), {'saved':True})
        restarted = Workspace(self.workspace.server, self.root/'control')
        detail = restarted.view(first,self.project)['detail']
        self.assertIsNone(detail['operations'][0]['question'])
        answer, = detail['answers']
        self.assertEqual((answer['title'], answer['text'], answer['asked_at']), ('Продолжить?', 'Да', 100))
        self.assertGreater(answer['answered_at'], answer['asked_at'])
        self.assertEqual(len(restarted.view(None)['tasks']),2)

    def test_chat_history_keeps_legacy_answers_without_duplicating_receipts(self):
        from operator_workspace import wizard_history

        folder = self.workspace.server.actions.path(self.new_task())
        save(folder/'reply-recorded.json', dict(value='Готово', title='Первый вопрос', text='Готово',
                                              asked_at=10, answered_at=20))
        operation = dict(id=folder.name, answers=[
            dict(question='Первый вопрос', operator='Готово'),
            dict(question='Прежний вопрос', operator='Прежний ответ'),
        ])
        recorded, legacy = wizard_history(folder, operation)
        self.assertEqual((recorded['title'], recorded['text'], recorded['answered_at']),
                         ('Первый вопрос', 'Готово', 20))
        self.assertEqual((legacy['title'], legacy['text'], legacy['answered_at']),
                         ('Прежний вопрос', 'Прежний ответ', None))

    def test_external_attention_follows_live_step_without_waiting_for_observer(self):
        task = self.new_task()
        folder = self.workspace.server.actions.path(task)
        save(folder/'state.json', dict(status='running', general=True))
        step = dict(id='c', title='Синхронизация', mode='write', check='Сверить отчёт',
                    depends_on=[], status='external', wait='Проверить доступ к зеркалу')
        plan = dict(steps=[step], sources=[], answers=[])
        save(folder/'general-plan.json', plan)

        def view():
            result = self.workspace.view(task, self.project)
            return result['detail'], next(row for row in result['tasks'] if row['id'] == task)

        self.assertEqual(view()[1]['attention'], ['Контроллер проверяет внешнее условие'])
        save(self.workspace.monitor.directory/(task+'.json'), {'external-c':dict(
            kind='external', status='attention', updated_at=100, title='Ожидается внешнее действие',
            detail='Проверить доступ к зеркалу', proof='c')})
        step['status'] = 'reconcile'  # Old observer record and saved text still exist.
        save(folder/'general-plan.json', plan)
        detail, row = view()
        self.assertEqual(row['attention'], [])
        self.assertEqual(detail['signals'], [])

    def test_resumed_stand_question_tracks_its_task_and_real_decisions_remain_visible(self):
        import operator_questions as mailbox
        config = self.root/'runs'/'resumed'/'config.json'
        root = config.parent
        save(config, {'source': str(self.source), 'requirements_sha256': 'pinned'})
        save(root/'plan.json', {'tasks': [{'id': 'stand', 'depends_on': []}]})
        key = project_key(str(config))
        self.workspace.server.runs.return_value = [
            dict(key=key, source=str(self.source), name='resumed', config=str(config), status='running')]
        with patch('desktop_notifications.notify_question'):
            old = mailbox.request(root, 'stand', 'service-recovery', 'Как восстановить стенд?')
        record = dict(status='waiting-user', question_ids=[old])
        state = dict(status='running', tasks={'stand': record})
        save(root/'state.json', state)
        self.workspace.monitor.scan()
        initial = self.workspace.view(key, self.project)
        question, = initial['detail']['questions']
        self.assertEqual(initial['tasks'][0]['status'], 'waiting')
        self.assertTrue(initial['tasks'][0]['attention'])

        for status in ('pending', 'running'):
            record['status'] = status
            save(root/'state.json', state)
            current = self.workspace.view(key, self.project)
            self.assertEqual(current['tasks'][0]['attention'], [])
            self.assertNotEqual(current['tasks'][0]['status'], 'waiting')
            self.assertEqual(current['detail']['questions'], [])
            self.assertEqual(current['detail']['service_retries'], ['stand'])
        with self.assertRaisesRegex(ValueError, 'повторно проверит'):
            self.workspace.command(dict(action='answer', task=key, project=self.project,
                                        question=old, revision=question['revision'], text='Устаревший ответ'))
        self.workspace.monitor.scan()
        self.assertEqual(self.workspace.monitor.signals(key)['question-' + old]['status'], 'closed')
        self.assertFalse(mailbox.questions(root)[0]['resolved'])
        with patch('desktop_notifications.notify_question'):
            approval = mailbox.request(root, 'stand', 'service:app', 'Разрешить запуск?',
                                       options=list(mailbox.SERVICE_START_OPTIONS))
        current = self.workspace.view(key, self.project)
        self.assertEqual(current['detail']['questions'], [])
        self.assertNotEqual(current['tasks'][0]['status'], 'waiting')
        self.assertIsNone(mailbox.response(root, approval))
        record['status'] = 'waiting-user'
        save(root/'state.json', state)
        self.assertEqual({q['id'] for q in self.workspace.view(key, self.project)['detail']['questions']},
                         {old})

    def test_candidate_question_is_visible_and_notified_only_when_task_waits(self):
        import operator_questions as mailbox
        from run_status import snapshot
        root = self.root/'runs'/'comparison'
        save(root/'config.json', {'requirements_sha256': 'pinned'})
        save(root/'plan.json', {'tasks': [{'id': 'stand', 'depends_on': []}]})
        record = {'status': 'running'}
        state = {'status': 'running', 'tasks': {'stand': record}}
        save(root/'state.json', state)
        with patch('desktop_notifications.notify_question') as notify:
            key = mailbox.request(root, 'stand', 'input', 'Which fixture?', model='candidate-A')
            notify.assert_not_called()
            self.assertEqual(snapshot(root, state)['questions'], [])
            self.assertEqual([q['id'] for q in mailbox.questions(root)], [key])
            question = mailbox.questions(root)[0]
            with self.assertRaisesRegex(ValueError, 'пока не требует ответа'):
                mailbox.answer(root, key, 'Fixture A', expected_revision=mailbox.question_revision(question))

            record.update(status='waiting-user', question_ids=[key])
            save(root/'state.json', state)
            mailbox.notify_actionable(root, state, [key])
            notify.assert_called_once_with(root, key)
            self.assertEqual([q['id'] for q in snapshot(root, state)['questions']], [key])

            record.update(status='done', error='Previous integration error')
            save(root/'state.json', state)
            mailbox.resolve_task(root, 'stand')
            self.assertEqual(snapshot(root, state)['questions'], [])
            self.assertTrue(mailbox.questions(root)[0]['resolved'])
            task, = snapshot(root, state)['tasks']
            self.assertIsNone(task['error'])
            self.assertEqual(task['resolved_errors'][0]['message'], 'Previous integration error')

    def test_general_task_uses_selected_folder_and_independent_review(self):
        from operator_worker import perform
        (self.source/'AGENTS.md').write_text('Local rules. Пример: открой страницу через Playwright.', encoding='utf-8')
        try:
            (self.source/'Prototipes').symlink_to(self.source/'absent')
        except OSError:
            pass  # Windows accounts may lack symlink privileges.
        task = self.new_task()
        folder = self.root/'control'/task
        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            self.assertEqual(cwd, self.source)
            self.assertIn('AGENTS.md', prompt)
            self.assertFalse((cwd/'.gigacode/settings.json').exists())
            self.assertTrue(log.is_relative_to(folder))
            role = log.name.split('-')[0]
            if role == 'planning':
                self.assertIn('Local rules', prompt)
                answer = json.dumps({'sources':['AGENTS.md'], 'steps':[
                    dict(id=k,title=k,mode='read',depends_on=[],check='find evidence') for k in ('A','B')
                ]+[dict(id='C',title='prepare',mode='write',depends_on=['A','B'],check='document exists')]})
            elif role == 'research':
                answer = '{"result":"local evidence"}'
            elif role == 'execution':
                self.assertIn('local evidence', prompt)
                answer = '{"result":"готово"}'
            else:
                self.assertEqual(role, 'review')
                answer = '{"result":"готово"}' if 'всех шагов' in prompt else '{"accepted":true}'
            self.assertEqual(approval_mode, 'auto-edit' if role == 'execution' else 'plan')
            return dict(ok=True, text=answer)
        with patch('bootstrap.find_cli', return_value='gigacode'), patch('general_assignment.run_session', side_effect=session):
            self.assertEqual(perform(folder), 0)
        result = self.workspace.view(task, self.project)['detail']['operations'][0]
        self.assertEqual((result['status'], result['result']), ('succeeded', 'готово'))
        self.assertFalse((folder/'source').exists())
        self.assertFalse((self.source/'.git').exists())
        self.assertGreater(self.workspace.view(None)['projects'][0]['last_activity'], 0)
        self.workspace.command(dict(action='delete-project', project=self.project))
        self.assertEqual(self.workspace.view(None)['projects'], [])
        self.assertTrue((self.source/'AGENTS.md').is_file())
        self.assertTrue((folder/'state.json').is_file())
        restored = self.workspace.register(dict(kind='Общий', name='Материалы',
                                                source_mode='folder', source=str(self.source)))
        self.assertEqual(restored['project'], self.project)
        self.assertEqual(self.workspace.view(task, self.project)['detail']['operations'][0]['result'], 'готово')

    def test_resume_general_relaunches_same_task_and_deduplicates_the_request(self):
        task = self.new_task()
        folder = self.root/'control'/task
        save(folder/'general-plan.json', dict(steps=[], answers=[], sources=[]))
        save(folder/'state.json', dict(status='stopped',general=True))
        save(folder/'cancel.json', dict(cancel=True))
        payload = dict(action='resume-general', task=task, project=self.project, id=uuid.uuid4().hex)
        self.assertEqual(self.workspace.command(payload), {'saved':True})
        self.assertEqual(self.workspace.command(payload), {'saved':True})
        self.assertEqual(self.workspace.server.actions.scope.launch.call_count, 2)
        self.assertFalse((folder/'cancel.json').exists())
        self.assertEqual(read(folder/'state.json')['status'], 'queued')
        self.assertTrue((folder/'general-plan.json').is_file())

    def test_saved_general_approval_recovers_from_unexecuted_shell_refusals(self):
        from operator_worker import perform, WebUI
        from transport import parse_events

        cases = (
            ('read-only retry', {'answer': 'Штатная процедура описана в AGENTS.md'}, 0, 2),
            ('human decision', {'needs_user': True}, 0, 2),
            ('repeated refusal', None, 2, 2),
            ('unconfirmed execution', None, 2, 1),
        )
        for label, decision, exit_code, expected_attempts in cases:
            with self.subTest(label=label):
                task = self.new_task()
                folder = self.root/'control'/task
                approval = 'Нужно ли согласовать источники отчёта?'
                step = dict(id='a', title='Прочитать AGENTS.md', mode='read',
                            depends_on=[], check='Указано правило', status='pending')
                saved_answer = {'question': 'Какая папка?', 'operator': 'input'}
                save(folder/'general-plan.json', dict(steps=[step], sources=['AGENTS.md'],
                                                     answers=[saved_answer], approval=approval))
                save(folder/'state.json', dict(status='failed', general=True))
                self.workspace.command(dict(action='resume-general', task=task, project=self.project,
                                            id=uuid.uuid4().hex))
                attempts = []
                replies = iter([{'result': 'Правило прочитано'}, {'accepted': True},
                                {'result': 'Поручение завершено'}])

                def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
                    self.assertEqual(approval_mode, 'plan')
                    self.assertFalse(log.name.startswith('planning-'))
                    if not log.name.startswith('decision-'):
                        return {'ok': True, 'text': json.dumps(next(replies))}
                    attempts.append(log)
                    self.assertIn(approval, prompt)
                    self.assertIn('В этой роли не вызывай shell', prompt)
                    if len(attempts) == 2:
                        self.assertIn('Не повторяй отклонённую команду', prompt)
                        if decision:
                            return {'ok': True, 'text': json.dumps(decision)}
                    shell = 'Shell security policy denied this command: Inline interpreter execution via python3 -c is blocked in gigacode mode. Reason: shell.python3.wrapper.'
                    if label == 'unconfirmed execution':
                        shell = 'Permission denied'
                    rows = [
                        {'type': 'assistant', 'message': {'content': [
                            {'type': 'tool_use', 'id': 'shell', 'name': 'run_shell_command'},
                            {'type': 'tool_use', 'id': 'search', 'name': 'grep_search'}]}},
                        {'type': 'user', 'message': {'content': [
                            {'type': 'tool_result', 'tool_use_id': 'shell', 'is_error': True, 'content': shell},
                            {'type': 'tool_result', 'tool_use_id': 'search', 'is_error': True,
                             'content': 'Found matches before the search timed out.'}]}},
                        {'type': 'result', 'subtype': 'success', 'result': '{"answer":"Непроверенный ответ"}'},
                    ]
                    log.mkdir(parents=True)
                    events = log/'stdout.jsonl'
                    events.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
                    return {**parse_events(events), 'returncode': 0}

                with patch('bootstrap.find_cli', return_value='gigacode'), \
                        patch('general_assignment.run_session', side_effect=session) as invoke, \
                        patch.object(WebUI, 'ask', return_value=0) as ask:
                    self.assertEqual(perform(folder), exit_code, read(folder/'state.json'))
                self.assertEqual(len(attempts), expected_attempts)
                plan = read(folder/'general-plan.json')
                self.assertEqual(plan['answers'][0], saved_answer)
                if exit_code:
                    self.assertEqual(invoke.call_count, expected_attempts)
                    self.assertEqual(plan['approval'], approval)
                    self.assertEqual(plan['steps'], [step])
                else:
                    self.assertNotIn('approval', plan)
                    self.assertEqual(plan['steps'][0]['status'], 'done')
                if label == 'human decision':
                    ask.assert_called_once()
                    self.assertEqual(ask.call_args.args[:2], ('choose', approval + '\n' + step['title']))
                else:
                    ask.assert_not_called()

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

    def test_general_resume_and_review_preserve_missing_path_observations(self):
        from operator_worker import perform
        from transport import missing_read_paths_only, parse_events

        task = self.new_task()
        folder = self.root/'control'/task
        step = dict(id='a', title='Проверить предусловия', mode='read', depends_on=[],
                    check='Уточнить наличие файлов')
        write = dict(id='b', title='Подготовить отчёт', mode='write', depends_on=['a'],
                     check='Отчёт существует')
        save(folder/'general-plan.json', dict(sources=['AGENTS.md'], answers=[], steps=[
            {**step, 'status':'running'}, {**write, 'status':'running'},
        ]))
        save(folder/'state.json', dict(status='failed', general=True))
        detail = self.workspace.view(task, self.project)['detail']['general']
        self.assertEqual(detail['resume_label'], 'Продолжить с сохранённого шага')

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            self.assertEqual(approval_mode, 'plan')
            paths = ('.workspace-state/source-import.json',)
            first, second = read(folder/'general-plan.json')['steps']
            if log.name.startswith('research-'):
                paths += ('documents/.git/MERGE_HEAD',)
                answer = {'result':'Оба файла отсутствуют'}
            elif 'Предыдущая попытка записи могла выполниться частично' in prompt:
                self.assertEqual(first['status'], 'done')
                self.assertEqual(second['status'], 'reconcile')
                answer = {'result':'Отчёт сохранён предыдущей попыткой'}
            elif 'Проверь критерий шага' in prompt:
                current = first if first['status'] == 'review' else second
                expected = 'Оба файла отсутствуют' if current == first else 'Отчёт сохранён предыдущей попыткой'
                self.assertEqual(current['status'], 'review')
                self.assertEqual(current['candidate'], expected)
                answer = {'accepted':True}
            else:
                self.assertEqual((first['status'], second['status']), ('done', 'done'))
                answer = {'result':'Проверка завершена'}

            rows = [
                {'type':'assistant', 'message':{'content':[
                    {'type':'tool_use','id':path,'name':'read_file','input':{'file_path':path}} for path in paths]}},
                {'type':'user', 'message':{'content':[
                    {'type':'tool_result','tool_use_id':path,'is_error':True,'content':'File not found: '+path}
                    for path in paths]}},
                {'type':'result','subtype':'success','is_error':False,'result':json.dumps(answer)}
            ]
            log.mkdir(parents=True)
            events = log/'stdout.jsonl'
            events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
            result = {**parse_events(events), 'returncode':0}
            self.assertTrue(missing_read_paths_only(result))
            self.assertFalse(missing_read_paths_only({**result, 'timed_out':True}))
            self.assertFalse(missing_read_paths_only({**result, 'errors':result['errors']+['unrelated']}))
            return result

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session) as invoke:
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(invoke.call_count, 5)
        self.assertEqual(read(folder/'state.json')['status'], 'succeeded')
        for receipt in (folder/'sessions').glob('*/session-status.json'):
            record = read(receipt)
            self.assertEqual(record['outcome'], 'finished')
            self.assertEqual(len(record['errors']), 2 if record['role'] == 'research' else 1)

    def test_general_recovery_reuses_report_and_preserves_an_accepted_step(self):
        from general_plan import FINAL
        from operator_worker import perform
        from transport import parse_events

        task = self.new_task()
        folder = self.workspace.server.actions.path(task)
        steps = [
            dict(id='a', title='Предусловия', mode='read', check='Сверить предусловия',
                 depends_on=[], status='review', candidate='Предусловия проверены'),
            dict(id='b', title='Подготовка', mode='write', check='Проверить подготовку',
                 depends_on=[], status='done', result='Подготовка проверена'),
            dict(id='c', title='Синхронизация', mode='write', check='Сверить итог синхронизации',
                 depends_on=['a','b'], status='running'),
        ]
        save(folder/'general-plan.json', dict(steps=steps, sources=[], answers=[]))
        save(folder/'state.json', dict(status='failed', general=True))
        report = '{"status":"fully-synchronized","next_action":null}'
        self.assertEqual(self.workspace.command(dict(action='attach-general-evidence',
            project=self.project, task=task, step='c', name='sync-run-c.json', text=report)), {'saved':True})
        calls = []

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            self.assertEqual(approval_mode, 'plan')
            if FINAL in prompt:
                return {'ok':True,'text':'{"result":"Все шаги подтверждены"}'}
            data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
            key = data['step']['id']
            calls.append(key)
            self.assertEqual(read(folder/'general-plan.json')['steps'][1]['status'], 'done')
            if calls == ['a']:
                rows = [
                    {'type':'assistant', 'message':{'content':[
                        {'type':'tool_use','id':'search','name':'grep_search'}]}},
                    {'type':'user', 'message':{'content':[
                        {'type':'tool_result','tool_use_id':'search','is_error':True,
                         'content':'ripgrep failed: regex parse error: look-around is not supported'}]}},
                    {'type':'result','subtype':'success','is_error':False,'result':'{"accepted":true}'},
                ]
                log.mkdir(parents=True)
                events = log/'stdout.jsonl'
                events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
                return {**parse_events(events), 'returncode':0}
            if key == 'a':
                self.assertIn('простым шаблоном', prompt)
                self.assertEqual(data['step']['candidate'], 'Предусловия проверены')
            elif 'Предыдущая попытка записи' in prompt:
                self.assertEqual(data['saved_evidence'][0]['text'], report)
                return {'ok':True,'text':'{"result":"Синхронизация уже выполнена"}'}
            return {'ok':True,'text':'{"accepted":true}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session):
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(calls, ['a', 'a', 'c', 'c'])
        saved = read(folder/'general-plan.json')['steps']
        self.assertEqual([step['status'] for step in saved], ['done', 'done', 'done'])
        self.assertEqual(len(saved[0]['recovery_history']), 1)
        self.assertEqual(saved[0]['attempts'][0]['phase'], 'review')

    def test_general_external_timeout_rechecks_saved_report_without_repeating_sync(self):
        from general_plan import EXTERNAL, FINAL, RECONCILE
        from operator_worker import perform
        from transport import parse_events

        task = self.new_task()
        folder = self.workspace.server.actions.path(task)
        first = dict(id='a', title='Предусловия', mode='read', check='Сверить предусловия',
                     depends_on=[], status='done', result='Предусловия проверены')
        second = dict(id='b', title='Подготовка', mode='write', check='Проверить подготовку',
                      depends_on=['a'], status='done', result='Подготовка проверена')
        sync = dict(id='c', title='Синхронизация', mode='write', check='Сверить итог синхронизации',
                    depends_on=['b'], status='external', wait='Проверить, нужен ли отдельный PR')
        save(folder/'general-plan.json', dict(steps=[first, second, sync], sources=[], answers=[]))
        save(folder/'state.json', dict(status='failed', general=True))
        report = '{"status":"fully-synchronized","all_repositories_synchronized":true,"next_action":null}'
        self.assertEqual(self.workspace.command(dict(action='attach-general-evidence', project=self.project,
            task=task, step='c', name='sync-run-c.json', text=report)), {'saved':True})

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            self.assertEqual(approval_mode, 'plan')
            self.assertEqual(read(folder/'general-plan.json')['steps'][:2], [first, second])
            if FINAL in prompt:
                return {'ok':True, 'text':'{"result":"Синхронизация подтверждена"}'}
            data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
            self.assertEqual(data['step']['id'], 'c')
            self.assertEqual(data['saved_evidence'][0]['name'], 'sync-run-c.json')
            self.assertEqual(data['saved_evidence'][0]['text'], report)
            if EXTERNAL in prompt:
                self.assertTrue(log.name.startswith('research-'))
                self.assertEqual(data['step']['wait'], sync['wait'])
                if data['step'].get('attempts'):
                    self.assertIn('Прочитай конкретный отчёт или сузь поиск', prompt)
                    self.assertEqual(data['step']['status'], 'external')
                    self.assertNotIn('evidence', data['step'])
                    return {'ok':True, 'text':'{"ready":"Отчёт текущего шага подтверждает next_action=null"}'}
                body = ('Found 2 matches for pattern "next_action" in path ".workspace-state":\n---\n'
                        'old.log:9: "next_action": "open PR"\nother.log:3: "next_action": null\n---\n'
                        '[Search stopped early — partial result: 2 matches collected before the search timed out. '
                        'More matches may exist; narrow the search (a more specific path, pattern, or glob filter) '
                        'to complete it.]')
                rows = [
                    {'type':'assistant', 'message':{'content':[
                        {'type':'tool_use', 'id':'search', 'name':'grep_search'}]}},
                    {'type':'user', 'message':{'content':[
                        {'type':'tool_result', 'tool_use_id':'search', 'is_error':True, 'content':body}]}},
                    {'type':'result', 'subtype':'success', 'result':'{"ready":"Частичное совпадение"}'},
                ]
                log.mkdir(parents=True)
                events = log/'stdout.jsonl'
                events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
                return {**parse_events(events), 'returncode':0}
            self.assertTrue(log.name.startswith('review-'))
            if RECONCILE in prompt:
                self.assertEqual(data['step']['status'], 'reconcile')
                self.assertIn('next_action=null', data['step']['evidence'])
                return {'ok':True, 'text':'{"result":"Повтор команды не требуется"}'}
            self.assertEqual(data['step']['candidate'], 'Повтор команды не требуется')
            return {'ok':True, 'text':'{"accepted":true}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session) as invoke:
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(invoke.call_count, 5)
        saved = read(folder/'general-plan.json')
        self.assertEqual(saved['steps'][:2], [first, second])
        self.assertEqual(saved['steps'][2]['status'], 'done')
        self.assertEqual([item['phase'] for item in saved['steps'][2]['attempts']],
                         ['external', 'external', 'reconcile', 'review'])
        self.assertEqual(len(saved['steps'][2]['recovery_history']), 1)
        self.assertEqual(read(folder/'state.json')['status'], 'succeeded')

    def test_general_interrupted_write_reconciles_saved_command_stdout(self):
        from operator_worker import perform
        from transport import parse_events

        task = self.new_task()
        folder = self.workspace.server.actions.path(task)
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

    def test_general_failure_exposes_auditor_state_and_downloadable_diagnostics(self):
        import json
        from operator_worker import perform
        from operator_actions import revision
        from test_diagnostics import read_sections

        task = self.new_task()
        folder = self.root/'control'/task

        def denied(cli, cwd, prompt, log, **kwargs):
            log.mkdir(parents=True)
            (log/'prompt.txt').write_text('PRIVATE PROMPT')
            tool = {'type': 'tool_use', 'id': 'call-1', 'name': 'run_shell_command',
                    'input': {'command': 'git status'}}
            failure = {'type': 'tool_result', 'tool_use_id': 'call-1', 'is_error': True,
                       'content': 'Command requires approval. token=fixture-secret'}
            (log/'stdout.jsonl').write_text(''.join(
                json.dumps({'type': kind, 'message': {'content': [item]}}) + '\n'
                for kind, item in [('assistant', tool), ('user', failure)]), encoding='utf-8')
            return {'ok': False, 'errors': ['CLI reported denied permissions'],
                    'permission_denials': [{'tool_use_id': 'call-1', 'tool_name': 'run_shell_command'}]}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=denied) as session:
            self.assertEqual(perform(folder), 2)
        session.assert_called_once()
        status = self.workspace.view(task, self.project)['detail']['general']
        self.assertEqual(status['roles']['planning']['status'], 'failed')
        self.assertNotIn('review', status['roles'])
        self.assertIn('отклонил', status['failure']['message'])

        # The same report can be collected after upgrading an existing failed job.
        old = read(folder/'state.json')
        old.pop('failure')
        old.pop('roles')
        old['error'] = 'Сессия GigaCode не завершена. CLI reported denied permissions'
        save(folder/'state.json', old)
        key = uuid.uuid4().hex
        self.workspace.command(dict(action='diagnostics',task=task,project=self.project,id=key,revision=revision(None)))
        self.assertEqual(perform(folder.parent/key), 0)
        report = self.workspace.server.actions.artifact(key)
        sections = read_sections(report)
        self.assertEqual(json.loads(sections['summary.json'])['run'], task)
        self.assertEqual(json.loads(sections['compact/assignment-brief.json'])['description'], 'Подготовить документ')
        self.assertNotIn('compact/current-question.json', sections)
        self.assertIn('git status', report.read_text(encoding='utf-8'))
        self.assertNotIn('fixture-secret', report.read_text(encoding='utf-8'))
        self.assertNotIn('PRIVATE PROMPT', report.read_text(encoding='utf-8'))
        with patch('desktop_notifications.deliver'):
            self.workspace.monitor.scan()
        detail = self.workspace.view(task, self.project)['detail']
        self.assertEqual(detail['monitor']['diagnostics']['report']['run'], task)
        self.assertIn('execution', {signal['kind'] for signal in detail['signals']})

    def test_resuming_general_assignment_archives_prior_failure_and_diagnostic(self):
        import time
        from operator_worker import WebUI

        task = self.new_task()
        folder = self.workspace.server.actions.path(task)
        monitor = self.workspace.monitor
        old_time = time.time()
        save(folder/'state.json', dict(status='failed', general=True, error='Прежний сбой', updated_at=old_time))
        save(folder/'general-plan.json', dict(steps=[]))
        diagnostic = {'report': dict(run=task, at=old_time, problem='Прежний сбой')}
        save(monitor.directory/'monitor-status.json',
             {task: dict(checked_at=old_time, diagnostics=diagnostic)})
        with patch('desktop_notifications.deliver'):
            monitor.update(self.workspace.catalog(self.workspace.server.actions.operations())[1][task], diagnostic)
        before = self.workspace.view(task, self.project)
        self.assertEqual(len(before['tasks'][0]['attention']), 2)

        binding = read(folder/'request.json')['workspace']
        self.workspace.server.actions.resume_general(binding, uuid.uuid4().hex)
        launched_at = read(folder/'state.json')['launched_at']
        WebUI(folder).write(general=True, phase='planning')
        self.assertEqual(read(folder/'state.json')['launched_at'], launched_at)

        during = self.workspace.view(task, self.project)
        self.assertFalse(during['tasks'][0]['attention'])
        self.assertEqual({item['status'] for item in during['detail']['signals']}, {'closed'})
        self.assertTrue(during['detail']['monitor']['diagnostics']['report']['historical'])
        with patch('desktop_notifications.deliver') as notify:
            current = self.workspace.catalog(self.workspace.server.actions.operations())[1][task]
            monitor.update(current, diagnostic)
            self.assertEqual({item['status'] for item in monitor.signals(task).values()}, {'closed'})
            self.assertEqual(monitor.signals(task)['general-failed']['history'][0]['detail'], 'Прежний сбой')
            notify.assert_not_called()
            save(folder/'state.json', dict(status='failed', general=True, launched_at=launched_at,
                                           error='Новый сбой', updated_at=time.time()))
            current = self.workspace.catalog(self.workspace.server.actions.operations())[1][task]
            monitor.update(current, diagnostic)
            self.assertEqual(monitor.signals(task)['general-failed']['status'], 'attention')
            self.assertEqual(monitor.signals(task)['diagnostics-report']['status'], 'closed')
            notify.assert_called_once()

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

    def test_blocked_step_decision_resumes_without_repeating_the_write(self):
        from compact_diagnostics import collect_general
        from general_plan import FINAL
        from operator_worker import perform, WebUI
        from test_diagnostics import read_sections

        key = self.new_task()
        folder = self.root/'control'/key
        write = dict(id='write', mode='write', title='Применить изменение', check='Проверить запись',
                     depends_on=[], status='question', question='Где квитанция?')
        dependent = dict(id='next', mode='write', title='Продолжить', check='Проверить итог',
                         depends_on=['write'], status='pending')
        independent = dict(id='other', mode='read', title='Независимая проверка', check='Сверить файл',
                           depends_on=[], status='question', question='Какой файл?')
        save(folder/'general-plan.json', dict(steps=[write, dependent, independent], sources=[], answers=[]))
        calls = []

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            role = log.name.partition('-')[0]
            calls.append(role)
            self.assertEqual(approval_mode, 'plan')
            data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
            if role == 'decision':
                if data['step']['id'] == 'write':
                    return {'ok': False, 'errors': ['temporary failure'], 'timed_out': True}
                return {'ok': True, 'text': '{"answer":"Указан input.txt"}'}
            return {'ok': True, 'text': '{"result":"Файл сверён"}' if role == 'research' else '{"accepted":true}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session), \
                patch.object(WebUI, 'poll_answer') as ask:
            self.assertEqual(perform(folder), 2)
            ask.assert_not_called()
        self.assertEqual(calls, ['decision', 'decision', 'decision', 'research', 'review'])
        state = read(folder/'state.json')
        self.assertEqual(state['status'], 'blocked')
        self.assertIsNone(state['question'])
        plan = read(folder/'general-plan.json')
        self.assertEqual([answer['question'] for answer in plan['answers']], [independent['question']])
        self.assertEqual([step['status'] for step in plan['steps']], ['blocked', 'pending', 'done'])
        self.assertEqual([event['failure'] for event in plan['steps'][0]['recovery_history']], [1, 2])
        self.assertTrue(self.workspace.view(key, self.project)['detail']['general']['resume_label'])
        report = read_sections(collect_general(folder, folder/'diagnostics.txt'))
        self.assertIn('Проверка шага заблокирована', json.loads(report['summary.json'])['error'])
        self.assertEqual(json.loads(report['run/state.json'])['blocked_audits'][0]['phase'], 'decision')
        self.workspace.command(dict(action='attach-general-evidence', task=key, project=self.project,
                                    step='write', name='receipt.txt', text='Квитанция сохранена'))
        self.workspace.command(dict(action='resume-general', task=key, project=self.project, id=uuid.uuid4().hex))
        calls.clear()

        def resumed(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            role = log.name.partition('-')[0]
            calls.append(role)
            if FINAL in prompt:
                return {'ok': True, 'text': '{"result":"Проверено"}'}
            data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
            if role == 'decision':
                self.assertEqual(data['saved_evidence'][0]['text'], 'Квитанция сохранена')
                return {'ok': True, 'text': '{"answer":"Квитанция в receipt.txt"}'}
            if role == 'execution':
                self.assertEqual(data['step']['id'], 'next')
                return {'ok': True, 'text': '{"result":"Выполнено"}'}
            if data['step']['status'] == 'reconcile':
                self.assertEqual(approval_mode, 'plan')
                return {'ok': True, 'text': '{"result":"Запись уже подтверждена"}'}
            return {'ok': True, 'text': '{"accepted":true}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=resumed):
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(calls, ['decision', 'review', 'review', 'execution', 'review', 'review'])
        self.assertEqual(read(folder/'general-plan.json')['steps'][2], plan['steps'][2])

    def test_general_browser_request_plans_direct_action_before_mcp_diagnostics(self):
        from operator_worker import perform

        task = uuid.uuid4().hex
        url = 'https://example.org/'
        self.workspace.command(dict(action='new', id=task, project=self.project,
                                    text=f'Через MCP Playwright открой {url} в видимом окне.'))
        folder = self.root/'control'/task
        roles = []
        settings = self.source/'.gigacode/settings.json'
        initial = {
            'mcpServers': {'playwright': {'command': 'existing-command'}},
            'permissions': {'allow': ['Read'], 'ask': ['mcp__playwright__browser_close'],
                            'deny': ['mcp__playwright__browser_evaluate']},
        }
        save(settings, initial)
        original = settings.read_bytes()

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            role = log.name.partition('-')[0]
            roles.append(role)
            if role == 'planning':
                self.assertEqual(settings.read_bytes(), original)
                self.assertIn(url, prompt)
                self.assertIn('запланируй вызов самого инструмента', prompt)
                self.assertIn('Отдельную проверку конфигурации MCP добавляй\nтолько по явному запросу', prompt)
                response = {'sources':[], 'steps':[{
                    'id':'open', 'mode':'write', 'depends_on':[], 'title':'Открыть страницу через Playwright',
                    'check':'Нужная страница открыта в видимом окне'}]}
            elif role == 'execution':
                self.assertEqual(approval_mode, 'auto-edit')
                self.assertIn('начни с самого запрошенного действия', prompt)
                self.assertIn('при конкретном сбое вызова', prompt)
                prepared = read(settings)
                self.assertEqual(prepared['mcpServers'], initial['mcpServers'])
                self.assertEqual(prepared['permissions'], {
                    **initial['permissions'],
                    'allow': ['Read', 'mcp__playwright__browser_navigate', 'mcp__playwright__browser_snapshot'],
                })
                response = {'result':'Страница открыта в видимом окне.'}
            elif 'Проверь критерий шага' in prompt:
                response = {'accepted':True}
            else:
                self.assertIn('Независимо проверь', prompt)
                response = {'result':'Открытие страницы подтверждено.'}
            return {'ok':True, 'text':json.dumps(response)}

        with patch('bootstrap.find_cli', return_value='gigacode'), patch(
                'general_assignment.run_session', side_effect=session):
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(roles, ['planning', 'execution', 'review', 'review'])
        self.assertEqual(settings.with_name('settings.json.before-sdd-runner').read_bytes(), original)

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

    def test_assignment_archive_is_scoped_durable_and_reversible(self):
        task = self.new_task()
        command = dict(task=task, project=self.project, action='archive-task')
        self.workspace.command(command)
        self.workspace.command(command)
        reopened = Workspace(self.workspace.server, self.root/'control')
        row, = reopened.view(None)['tasks']
        self.assertTrue(row['archived'])
        self.assertGreater(row['last_activity'], 0)
        self.assertEqual(reopened.view(task,self.project)['detail']['brief'], 'Подготовить документ')
        other = self.root/'other'
        other.mkdir()
        foreign = reopened.register(dict(kind='Общий', name='Другой', source_mode='folder', source=str(other)))
        with self.assertRaises(ValueError):
            reopened.command({**command, **foreign, 'action':'restore-task'})
        reopened.command({**command, 'action':'restore-task'})
        self.assertFalse(reopened.view(None)['tasks'][0]['archived'])

    def test_live_work_projection_distinguishes_execution_from_waits(self):
        key = self.new_task()
        folder = self.workspace.server.actions.path(key)
        statuses = {'running': True, 'queued': False, 'waiting': False,
                    'stopped': False, 'failed': False, 'succeeded': False}
        for status, working in statuses.items():
            with self.subTest(status=status):
                save(folder/'state.json', {'status': status, 'general': True})
                row, = self.workspace.view(None)['tasks']
                self.assertIs(row['working'], working)
        save(folder/'state.json', {'status':'running', 'general':True})
        waiting = {'id':'external', 'status':'external', 'wait':'Ждём внешний результат'}
        save(folder/'general-plan.json', {'steps':[waiting]})
        row, = self.workspace.view(None)['tasks']
        self.assertFalse(row['working'])
        save(folder/'general-plan.json', {'steps':[waiting, {'id':'review', 'status':'review'}]})
        row, = self.workspace.view(None)['tasks']
        self.assertTrue(row['working'])

    def test_completion_notification_is_sent_once_without_replaying_old_results(self):
        import time

        old, active = self.new_task(), self.new_task()
        actions = self.workspace.server.actions
        save(actions.path(old)/'state.json', dict(status='succeeded', general=True, result='Прежний итог',
                                                 updated_at=self.workspace.monitor.started_at - 60))
        save(actions.path(active)/'state.json', dict(status='running', general=True))
        with patch('desktop_notifications.deliver') as deliver:
            self.workspace.monitor.scan()
            deliver.assert_not_called()
            stamp = time.time()
            save(actions.path(active)/'state.json', dict(status='succeeded', general=True, result='Новый итог',
                                                         updated_at=stamp))
            self.workspace.monitor.scan()
            self.workspace.monitor.scan()
            restarted = Workspace(self.workspace.server, self.root/'control')
            restarted.monitor.scan()
            deliver.assert_called_once_with(body='Поручение завершено: Подготовить документ')
        view = restarted.view(active, self.project)
        row = next(row for row in view['tasks'] if row['id'] == active)
        self.assertEqual(row['completed_at'], stamp)

    def test_legacy_run_progress_and_ready_base(self):
        config = self.root/'runs'/'old'/'config.json'
        save(config,{'source':str(self.source),'requirements_sha256':'pinned'})
        save(config.parent/'plan.json',{'tasks':[{'id':'one','depends_on':[]}]})
        state = {'status':'running','tasks':{'one':{'status':'done'}},'integration':{'status':'running'}}
        save(config.parent/'state.json',state)
        key = project_key(str(config))
        self.workspace.server.runs.return_value = [dict(key=key,source=str(self.source),name='old',
                                                     config=str(config),status='running')]
        detail = self.workspace.view(key,self.project)
        self.assertEqual(detail['tasks'][0]['accepted'],1)
        self.assertIsNone(detail['tasks'][0]['completed_at'])
        self.assertFalse(detail['detail']['run']['ready'])
        with self.assertRaises(ValueError):
            self.workspace.command(dict(action='new',id=uuid.uuid4().hex,project=self.project,base=key,text='Дальше'))
        save(config.parent/'state.json',{**state,'status':'complete','integration':{'status':'done'}})
        save(config.parent/'readiness.json',{'required_complete':True})
        detail = self.workspace.view(key,self.project)
        self.assertTrue(detail['detail']['run']['ready'])
        self.assertIsNotNone(detail['tasks'][0]['completed_at'])

    def test_chat_is_receipted_scoped_and_never_executes_the_agent_proposal(self):
        key = uuid.uuid4().hex
        payload = dict(action='chat', task=None,project=self.project,id=key,text='Какие поручения готовы?')
        self.workspace.command(payload)
        self.workspace.command(payload)
        self.assertEqual(self.workspace.server.actions.scope.launch.call_count,1)
        folder = self.root/'control'/key
        context = read(folder/'request.json')['chat_context']
        with patch('bootstrap.find_cli',return_value='gigacode'), patch('transport.run_session',
                return_value=dict(ok=True,text='{"reply":"Готовлю","action":"stop"}')):
            reply = agent_reply(folder,context)
        self.assertEqual(reply['action'],'none')
        sent = read(folder/'request.json')['created_at']
        self.assertIsNone(self.workspace.view(None,self.project)['chats'][0]['replied_at'])
        save(folder/'state.json',dict(status='succeeded',response=reply,updated_at=sent+15))
        turn = self.workspace.view(None,self.project)['chats'][0]
        self.assertEqual(turn['response'],reply)
        self.assertEqual((turn['sent_at'], turn['replied_at']), (sent, sent+15))
        save(folder/'state.json',dict(status='succeeded',response={'action':'new','reply':'Создать?'},updated_at=sent+15))
        self.workspace.command(dict(action='new', project=self.project, text='Новое поручение', id=turn['action_id']))
        handled = self.workspace.view(None,self.project)['chats'][0]
        self.assertEqual(handled['outcome'], 'Поручение создано')
        with self.assertRaises(ValueError):
            self.workspace.command({**payload,'text':'Иное поручение'})

    def test_registered_sync_resumes_a_blocked_preflight_and_keeps_exact_command_reports(self):
        from general_plan import FINAL
        from general_workflows import CODA_COMMANDS, CODA_SKILL, repository_sync
        from operator_worker import perform
        from transport import parse_events

        for name in ('AGENTS.md', 'core/repository-exchange.md', 'scripts/workspace.py', CODA_SKILL):
            path = self.source/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('name: coda-repositories\n- «Синкани репы»: `python3 scripts/workspace.py bootstrap`, затем\n'
                            '  `python3 scripts/workspace.py sync` из HARNESS_ROOT.\n'
                            if name == CODA_SKILL else '# Fixture', encoding='utf-8')
        self.assertIsNone(repository_sync(self.source, {'description':'синкани без отправки'}))
        self.assertIsNone(repository_sync(self.source, {'description':'синкани репы', 'constraints':'без push'}))
        task = self.workspace.command(dict(id=uuid.uuid4().hex, action='new', project=self.project,
                                           text='Синкани репы'))['task']
        folder = self.workspace.server.actions.path(task)
        stalled = dict(steps=[
            dict(id='a', title='Проверить Git', mode='read', depends_on=[], status='question'),
            dict(id='b', title='Синхронизировать', mode='write', depends_on=['a'], status='pending'),
        ], answers=[], sources=['AGENTS.md'])
        save(folder/'general-plan.json', stalled)
        save(folder/'state.json', dict(status='stopped', general=True))

        def session(cli, cwd, prompt, log, *, approval_mode, **kwargs):
            self.assertEqual(cwd, self.source)
            if FINAL in prompt:
                data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"workflow":'))
                reports = data['command_reports']
                self.assertEqual({key: value[0]['command'] for key, value in reports.items()}, CODA_COMMANDS)
                return {'ok': True, 'text': '{"result":"Синхронизация подтверждена"}'}
            data = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"step":'))
            step = data['step']['id']
            command = CODA_COMMANDS[step]
            if log.name.startswith('review-'):
                self.assertEqual(approval_mode, 'plan')
                proof, = data['saved_evidence']
                self.assertEqual((proof['command'], proof['exit_code']), (command, 0))
                self.assertEqual(json.loads(proof['text'])['status'],
                                 'ready' if step == 'bootstrap' else 'fully-synchronized')
                return {'ok': True, 'text': '{"accepted":true}'}
            self.assertTrue(log.name.startswith('execution-'))
            self.assertEqual(approval_mode, 'auto-edit')
            self.assertIn(command, prompt)
            rows = [
                {'type':'assistant', 'message':{'content':[
                    {'type':'tool_use', 'id':'real', 'name':'run_shell_command', 'input':{'command':command}},
                    {'type':'tool_use', 'id':'other', 'name':'run_shell_command', 'input':{'command':'cat old.json'}}]}},
                {'type':'user', 'message':{'content':[
                    {'type':'tool_result', 'tool_use_id':'real', 'is_error':False,
                     'content':'Command: '+command+'\nOutput:\n'+json.dumps(
                         {'status':'ready' if step == 'bootstrap' else 'fully-synchronized'})+
                         '\nError: (none)\nExit Code: 0\nSignal: (none)\nProcess Group PGID: 7'},
                    {'type':'tool_result', 'tool_use_id':'other', 'is_error':False, 'content':'{"status":"old"}'}]}},
                {'type':'result', 'subtype':'success', 'result':'{"result":"Отчёт проверен"}'},
            ]
            log.mkdir(parents=True)
            events = log/'stdout.jsonl'
            events.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
            return {**parse_events(events), 'returncode':0}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=session) as invoke:
            self.assertEqual(perform(folder), 0, read(folder/'state.json'))
        self.assertEqual(invoke.call_count, 5)
        self.assertEqual(read(folder/'general-plan-before-registered-workflow.json')['steps'], stalled['steps'])
        self.assertEqual([step['status'] for step in read(folder/'general-plan.json')['steps']], ['done', 'done'])
