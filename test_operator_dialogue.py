import copy
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import operator_dialogue as dialogue
import operator_input
import operator_task
from controller import read, save, digest
import test_operator_web as web_tests
import test_controller as fixtures


class DialogueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runner = SimpleNamespace(root=self.root, state={}, progress=lambda message: None)
        self.runner.persist = lambda: save(self.root/'state.json', self.runner.state)
        self.item = {'id': 'a'*32, 'text': 'Use existing service', 'kind': 'clarification'}

    def test_saved_mail_survives_retry_and_does_not_mutate_running_binding(self):
        operator_input.reconcile(self.runner)
        before = copy.deepcopy(self.runner.state)
        dialogue.submit(self.root, self.item)
        dialogue.submit(self.root, self.item)
        self.assertEqual(len(dialogue.messages(self.root)), 1)
        self.assertEqual(self.runner.state, before)
        operator_input.check_current(self.runner)
        self.assertNotIn(self.item['text'], operator_input.prompt(self.runner))
        self.assertEqual(dialogue.view(self.root, read(self.root/'state.json'))[0]['status'], 'queued')
        self.assertTrue(operator_input.reconcile(self.runner))
        self.assertIn(self.item['text'], operator_input.prompt(self.runner))
        self.assertIn('needs_instruction_review', self.runner.state)
        self.assertEqual(dialogue.view(self.root, self.runner.state)[0]['status'], 'bound')

    def test_next_session_gets_new_mail_without_mutating_active_binding(self):
        operator_input.reconcile(self.runner)
        before=copy.deepcopy(self.runner.state)
        dialogue.submit(self.root,self.item)
        text,items=dialogue.session_inputs(self.runner)
        self.assertIn(self.item['text'],text)
        self.assertEqual(items,[self.item])
        self.assertEqual(self.runner.state,before)
        operator_input.check_current(self.runner)

    def test_same_id_cannot_replace_previous_message(self):
        dialogue.submit(self.root, self.item)
        with self.assertRaises(ValueError):
            dialogue.submit(self.root, {**self.item, 'text': 'Different meaning'})
        self.assertEqual(dialogue.messages(self.root)[0]['request'], self.item)

    def test_delivery_is_not_verification(self):
        dialogue.submit(self.root, self.item)
        operator_input.reconcile(self.runner)
        dialogue.delivered(self.runner, self.root/'logs'/'session-one', 'be', 'execute')
        self.assertEqual(dialogue.view(self.root, self.runner.state)[0]['status'], 'delivered')
        self.runner.state['instruction_verification'] = {'revision': self.runner.state['operator_revision']['id']}
        self.assertEqual(dialogue.view(self.root, self.runner.state)[0]['status'], 'verified')
        dialogue.submit(self.root, {**self.item, 'id': 'b'*32})
        self.assertEqual(dialogue.view(self.root, self.runner.state)[1]['status'], 'queued')
        operator_input.reconcile(self.runner)
        self.assertNotIn('instruction_verification', self.runner.state)

    def test_scope_change_is_a_proposal_not_an_instruction_override(self):
        dialogue.submit(self.root, {**self.item, 'kind': 'scope'})
        operator_input.reconcile(self.runner)
        self.assertEqual(dialogue.eligible(self.root), [])
        self.assertEqual(dialogue.view(self.root, self.runner.state)[0]['status'], 'needs-revision')
        self.assertNotIn(self.item['text'], operator_input.prompt(self.runner))

    def test_packet_keeps_original_text_and_cannot_write_attachment_paths(self):
        subprocess.run(['git', 'init', '-q', str(self.root/'project')], check=True)
        brief = dict(project=str(self.root/'project'), title='Task', description='Make it work',
                     criteria='Works offline\nKeeps data', constraints='Do not delete', references='https://example.org',
                     attachments=[{'name': '../../outside.txt', 'text': 'reference text'}])
        result = operator_task.packet(self.root, brief)
        requirements = Path(result['file']).read_text(encoding='utf-8')
        self.assertIn('REQ-TASK-003', requirements)
        self.assertIn('Make it work', requirements)
        self.assertEqual(read(Path(result['packet'])/'task-brief.json'), brief)
        self.assertFalse((self.root/'outside.txt').exists())
        self.assertTrue((Path(result['packet'])/'reference-1.txt').exists())

    def test_plan_approval_resume_does_not_regenerate_plan(self):
        config=self.root/'config.json';save(config, {})
        plan={'tasks':[{'id':'be','title':'Backend','prompt':'Implement','checks':['test']}], 'integration_checks':['test all']}
        save(self.root/'plan.json',plan)
        self.runner.config_path=config
        self.runner.state.update(tasks={'be':{}}, plan_sha256=digest(self.root/'plan.json'),
                                 preflight={'config_sha256':digest(config),'passed':True})
        self.runner.plan=Mock(side_effect=AssertionError('must not regenerate'))
        self.runner.preflight=Mock(side_effect=AssertionError('must not repeat'))
        ui=Mock()
        def refuse(*args):
            self.assertEqual(read(self.root/'state.json')['web_plan_approval']['status'],'pending')
            raise RuntimeError('cancelled')
        ui.confirm.side_effect=refuse
        with self.assertRaises(RuntimeError): operator_task.approve_plan(ui,self.runner)
        ui.confirm.side_effect=None
        operator_task.approve_plan(ui,self.runner)
        self.assertEqual(self.runner.state['web_plan_approval']['status'],'approved')


class DialogueHTTPTests(web_tests.OperatorWebFixture, unittest.TestCase):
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


class DialogueExecutionTests(unittest.TestCase):
    setUp = fixtures.ControllerE2E.setUp
    task = fixtures.ControllerE2E.task
    prepare = fixtures.ControllerE2E.prepare

    def test_unapproved_plan_cannot_run_after_resume(self):
        self.prepare()
        self.runner.state['web_plan_approval']={'status':'pending','plan_sha256':self.runner.state['plan_sha256']}
        self.runner.persist()
        from controller import Blocked
        with self.runner.locked(), self.assertRaisesRegex(Blocked,'план ещё не принят'):
            self.runner.run()

    def test_mail_during_worker_reaches_final_review_without_interrupting_workers(self):
        self.prepare()
        worker = self.runner.worker
        sent = []
        def wrapped(task, record):
            result = worker(task, record)
            if task['id'] == 'be':
                dialogue.submit(self.runner.root, {'id':'a'*32,'kind':'clarification','text':'Preserve existing service configuration.'})
                sent.append(True)
            return result
        with self.runner.locked(), patch.object(self.runner, 'worker', side_effect=wrapped):
            self.runner.run()
        self.assertTrue(sent)
        self.assertEqual(self.runner.state['status'],'complete')
        item=dialogue.view(self.runner.root,self.runner.state)[0]
        self.assertEqual(item['status'],'verified')
        self.assertTrue(any(d['task'].startswith('integration') for d in item['deliveries']))

    def test_late_mail_prevents_readiness_then_start_rechecks_it(self):
        self.prepare()
        publish=self.runner.publish_readiness
        sent=[]
        def wrapped(record):
            if not sent:
                dialogue.submit(self.runner.root,{'id':'a'*32,'kind':'clarification','text':'Preserve existing data.'})
                sent.append(True)
            return publish(record)
        with self.runner.locked(), patch.object(self.runner,'publish_readiness',side_effect=wrapped), patch('observers.Manager'):
            self.runner.start()
        self.assertEqual(self.runner.state['status'],'complete')
        self.assertEqual(dialogue.view(self.runner.root,self.runner.state)[0]['status'],'verified')
        self.assertTrue(self.runner.state['integration_history'])

if __name__ == '__main__': unittest.main()
