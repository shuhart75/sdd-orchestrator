from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from controller import read, save
import operator_questions as oq
from operator_web import OperatorServer


class OperatorWebFixture:
    """Share server setup with dialogue tests without inheriting the web test cases."""

    @staticmethod
    def server_for_test(config=None):
        # HTTPServer resolves the hostname on bind. These tests only use numeric loopback.
        with patch('socket.getfqdn', return_value='127.0.0.1'):
            return OperatorServer(config)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        app = patch('bootstrap.app_root', return_value=self.root/'app')
        app.start()
        self.addCleanup(app.stop)
        save(self.root/'config.json', {'requirements_sha256': 'pinned'})
        save(self.root/'plan.json', {'tasks': [{'id': 'be', 'title': 'Backend', 'depends_on': []}]})
        save(self.root/'state.json', {'status': 'running', 'tasks': {'be': {'status': 'running'}}})
        save(self.root/'console-status.json', {'observed_at': time.time(), 'operations': []})
        self.server = self.server_for_test(self.root/'config.json')
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()

    def request(self, method, path, payload=None, headers=None, auth=True):
        values = {'Authorization': 'Bearer '+self.server.token} if auth else {}
        if method == 'POST':
            values['X-Operator-Run'] = self.server.run_key()
            values.update({'Origin': self.server.origin, 'Content-Type': 'application/json'})
        values.update(headers or {})
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=json.dumps(payload) if payload is not None else None, headers=values)
            response = connection.getresponse()
            body = response.read()
            data = json.loads(body) if response.getheader('Content-Type').startswith('application/json') else body.decode()
            return response.status, data, dict(response.getheaders())
        finally:
            connection.close()

    def question(self):
        with patch('desktop_notifications.notify_question'):
            key = oq.request(self.root, 'be', 'source', 'Какой источник?', options=['Отложить'], details='Нужен реальный пример.')
        q = oq.questions(self.root)[0]
        return {'id': key, 'revision': oq.question_revision(q), 'text': 'Отложить', 'explanation': ''}


class OperatorWebTests(OperatorWebFixture, unittest.TestCase):
    def test_startup_failure_is_preserved_after_diagnostics_and_scoped_to_run(self):
        failed = {'id': 'resume', 'action': 'resume', 'status': 'failed',
                  'config': str(self.server.config), 'error': 'Existing process requires handoff'}
        unrelated = {**failed, 'id': 'other', 'config': '/other/config.json'}
        diagnostic = {**failed, 'id': 'diag', 'action': 'diagnostics', 'status': 'succeeded'}
        with patch.object(self.server.actions, 'operations', return_value=[diagnostic, unrelated, failed]):
            self.assertEqual(self.server.view()['management']['startup'], failed)
        newer = {**failed, 'id': 'new', 'status': 'running'}
        with patch.object(self.server.actions, 'operations', return_value=[newer, failed]):
            self.assertEqual(self.server.view()['management']['startup'], newer)

    def test_status_loads_selected_state_only_once(self):
        import controller
        original = controller.read
        request_thread = threading.current_thread()
        reads = []
        def counted(path):
            if threading.current_thread() is request_thread and Path(path).resolve() == (self.root/'state.json').resolve():
                reads.append(path)
            return original(path)
        with patch('controller.read', side_effect=counted):
            self.server.view()
        self.assertEqual(len(reads), 1)

    def test_delegated_browser_check_is_work_not_a_human_question(self):
        from unittest.mock import Mock
        import browser_workflow
        from test_browser_workflow import CHECK
        browser_workflow.activate(Mock(root=self.root, cfg={}))
        with patch('desktop_notifications.notify_question'):
            key = oq.request(self.root, 'be', 'page', 'Check?', manual_check=CHECK)
        data = self.request('GET', '/api/state')[1]
        self.assertEqual(data['questions'], [])
        self.assertEqual(data['browser_checks'][0]['id'], key)
        self.assertEqual(data['browser_checks'][0]['check'], CHECK)

    def test_page_works_without_npm_and_sensitive_reads_need_token(self):
        status, html, headers = self.request('GET', '/', auth=False)
        self.assertEqual(status, 200)
        self.assertIn('Ход работы', html)
        self.assertNotIn(self.server.token, html)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(self.request('GET', '/api/state', auth=False)[0], 401)
        self.assertEqual(self.request('GET', '/api/log', auth=False)[0], 401)
        status, data, _ = self.request('GET', '/api/state')
        self.assertEqual(status, 200)
        self.assertEqual(data['run']['total_tasks'], 1)

    def test_foreign_origin_host_and_fetch_site_are_rejected(self):
        payload = self.question()
        for headers in ({'Origin': 'https://foreign.example'}, {'Host': 'foreign.example'},
                        {'Origin': ''}, {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(self.request('POST', '/api/answers', payload, headers=headers)[0], 403)
        self.assertEqual(oq.questions(self.root, pending_only=True)[0]['id'], payload['id'])

    def test_duplicate_delivery_returns_same_durable_answer_without_rewriting(self):
        payload = self.question()
        before = (self.root/'state.json').read_bytes()
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.request('POST', '/api/answers', payload), range(2)))
        self.assertTrue(all(r[0] == 200 for r in responses))
        self.assertEqual(responses[0][1], responses[1][1])
        self.assertEqual(len(list((self.root/'operator-questions').glob('*-answer.json'))), 1)
        self.assertEqual(before, (self.root/'state.json').read_bytes())
        state = self.request('GET', '/api/state')[1]
        self.assertEqual(state['questions'], [])
        self.assertEqual(state['answers'][0]['answer']['text'], 'Отложить')
        payload['text'] = 'Другой ответ'
        self.assertEqual(self.request('POST', '/api/answers', payload)[0], 409)
        self.assertEqual(oq.response(self.root, payload['id'])['text'], 'Отложить')

    def test_changed_context_or_plan_cannot_reuse_displayed_revision(self):
        payload = self.question()
        with patch('desktop_notifications.notify_question'):
            oq.request(self.root, 'be', 'source', 'Какой источник?', options=['Отложить'], details='Условия изменились.')
        self.assertEqual(self.request('POST', '/api/answers', payload)[0], 409)
        self.assertIsNone(oq.response(self.root, payload['id']))
        payload['revision'] = oq.question_revision(oq.questions(self.root)[0])
        save(self.root/'plan.json', {'tasks': [], 'revision': 2})
        self.assertEqual(self.request('POST', '/api/answers', payload)[0], 409)

    def test_questions_render_context_and_manual_check_without_execution(self):
        payload = self.question()
        data = self.request('GET', '/api/state')[1]
        self.assertIn('Нужен реальный пример.', data['questions'][0]['context'])
        self.assertEqual(data['questions'][0]['revision'], payload['revision'])
        self.assertTrue(data['capabilities']['answer_questions'])
        self.assertFalse(data['capabilities']['stop_processes'])

    def test_log_endpoint_is_bounded_and_cannot_select_arbitrary_files(self):
        log = self.root/'logs'/'controller.log'
        log.write_text('a'*70000+'конец', encoding='utf-8')
        status, body, _ = self.request('GET', '/api/log')
        self.assertEqual(status, 200)
        self.assertTrue(body['truncated'])
        self.assertTrue(body['text'].endswith('конец'))
        self.assertLessEqual(len(body['text'].encode()), 65540)
        self.assertEqual(self.request('GET', '/../../config.json')[0], 404)
        self.assertEqual(self.request('POST', '/api/stop', {})[0], 404)

    def test_invalid_body_does_not_write_answer(self):
        payload = self.question()
        for value in ([], {'id': payload['id']}, {**payload, 'id': '../state'}, {**payload, 'text': ''}):
            self.assertIn(self.request('POST', '/api/answers', value)[0], (400, 409))
        self.assertIsNone(oq.response(self.root, payload['id']))

    def test_actions_require_same_origin_and_token(self):
        from unittest.mock import Mock
        payload = {'id': 'a'*32, 'action': 'resume',
                   'revision': self.server.management()['revision']}
        with patch.object(self.server.process_scope, 'launch', return_value=Mock()) as launch:
            self.assertEqual(self.request('POST', '/api/actions', payload, auth=False)[0], 401)
            self.assertEqual(self.request('POST', '/api/actions', payload,
                                         headers={'Origin': 'https://foreign.example'})[0], 403)
            launch.assert_not_called()
            self.assertEqual(self.request('POST', '/api/actions', payload)[0], 200)
            self.assertEqual(self.request('POST', '/api/actions', payload)[0], 200)
            launch.assert_called_once()

    def test_old_question_form_cannot_answer_newly_selected_run(self):
        payload = self.question()
        self.assertEqual(self.request('POST', '/api/answers', payload,
                                     headers={'X-Operator-Run': 'old-run'})[0], 409)
        self.assertIsNone(oq.response(self.root, payload['id']))

    def test_empty_launcher_can_create_work_without_a_saved_run(self):
        other = self.server_for_test()
        try:
            view = other.view()
            self.assertEqual(view['management']['runs'], [])
            self.assertEqual(view['run']['status'], 'idle')
            self.assertTrue(view['capabilities']['manage_controller'])
            self.assertFalse(view['capabilities']['answer_questions'])
        finally:
            other.server_close()

    def test_reopened_server_retains_operation_history_without_selecting_old_result(self):
        folder = self.server.actions.path('a'*32)
        folder.mkdir()
        save(folder/'request.json', {'action': 'new', 'created_at': time.time(), 'config': None})
        save(folder/'state.json', {'status': 'succeeded', 'config': str(self.root/'config.json')})
        other = self.server_for_test()
        try:
            self.assertIsNone(other.config)
            self.assertEqual(len(other.management()['operations']), 1)
            self.assertIsNone(other.config)
        finally:
            other.server_close()


class DialogueHTTPTests(OperatorWebFixture, unittest.TestCase):
    def test_message_run_binding_and_lost_reply_replay(self):
        item={'id':'a'*32,'text':'Additional context','kind':'clarification'}
        self.assertEqual(self.request('POST','/api/messages',item,headers={'X-Operator-Run':'stale'})[0],409)
        self.assertEqual(self.request('POST','/api/messages',item,auth=False)[0],401)
        for _ in range(2):
            code,data,_=self.request('POST','/api/messages',item)
            self.assertEqual(code,200);self.assertTrue(data['saved'])
        state=self.request('GET','/api/state')[1]
        self.assertEqual(len(state['dialogue']),1)
        self.assertEqual(state['dialogue'][0]['status'],'queued')



    def test_task_request_is_durable_and_replay_does_not_create_a_second_worker(self):
        project=self.root/'project';project.mkdir()
        brief=dict(project=str(project),title='Title',description='Result',criteria='',constraints='',references='',attachments=[])
        revision=self.request('GET','/api/state')[1]['management']['revision']
        request={'id':'b'*32,'action':'new','revision':revision,'brief':brief}
        with patch('operator_task.subprocess.check_output',return_value=str(project)), patch.object(self.server.process_scope, 'launch') as spawn:
            spawn.return_value.poll.return_value=None
            self.assertEqual(self.request('POST','/api/actions',request)[0],200)
            self.assertEqual(spawn.call_count,1)
            # The accepted request must replay even when the project cannot be revalidated.
            with patch('operator_task.validate',side_effect=ValueError('Project disappeared')):
                self.assertEqual(self.request('POST','/api/actions',request)[0],200)
            self.assertEqual(spawn.call_count,1)
        stored=read(self.server.actions.folder/('b'*32)/'request.json')
        self.assertEqual(stored['intent']['brief'],brief)


if __name__ == '__main__':
    unittest.main()
