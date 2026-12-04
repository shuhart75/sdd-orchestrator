import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import uuid

from controller import read, save
from operator_actions import Actions
from operator_workspace import Workspace, prepare_source, git, project_key, agent_reply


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

    def test_parallel_wizards_and_scoped_retries(self):
        first, second = self.new_task(), self.new_task()
        self.assertEqual(self.workspace.server.actions.scope.launch.call_count, 2)
        folder = self.root/'control'/first
        qid = uuid.uuid4().hex
        save(folder/'state.json',dict(status='waiting',question={'id':qid,'kind':'confirm','options':['Да','Нет']}))
        command = dict(action='reply',task=second,project=self.project,operation=first,question=qid,value=0)
        with self.assertRaises(ValueError):
            self.workspace.command(command)
        command['task'] = first
        self.assertEqual(self.workspace.command(command), {'saved':True})
        self.assertEqual(self.workspace.command(command), {'saved':True})
        self.assertEqual(self.workspace.view(first,self.project)['detail']['operations'][0]['id'], first)
        restarted = Workspace(self.workspace.server, self.root/'control')
        self.assertEqual(len(restarted.view(None)['tasks']),2)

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

    def test_general_source_copies_rules_and_empty_folders_do_not_require_git(self):
        folder = self.root/'operation'
        folder.mkdir()
        (self.source/'AGENTS.md').write_text('Project rules', encoding='utf-8')
        dest = prepare_source(folder,str(self.source),'folder')
        self.assertEqual(git(dest,'show','HEAD:AGENTS.md'),'Project rules')
        self.assertFalse((self.source/'.git').exists())
        with self.assertRaises(ValueError):
            prepare_source(folder,str(self.root),'folder')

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
        self.assertFalse(detail['detail']['run']['ready'])
        with self.assertRaises(ValueError):
            self.workspace.command(dict(action='new',id=uuid.uuid4().hex,project=self.project,base=key,text='Дальше'))
        save(config.parent/'state.json',{**state,'status':'complete','integration':{'status':'done'}})
        save(config.parent/'readiness.json',{'required_complete':True})
        self.assertTrue(self.workspace.view(key,self.project)['detail']['run']['ready'])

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
        save(folder/'state.json',dict(status='succeeded',response=reply))
        self.assertEqual(self.workspace.view(None,self.project)['chats'][0]['response'],reply)
        with self.assertRaises(ValueError):
            self.workspace.command({**payload,'text':'Иное поручение'})
