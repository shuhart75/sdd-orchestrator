import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from controller import Interrupted, read
from general_plan import FINAL, GeneralPlan, validate_plan
from operator_worker import WebUI


def proposal(mode='write'):
    return {'sources':['AGENTS.md'], 'steps':[dict(id='work',title='Синхронизировать',
            mode=mode,depends_on=[],check='Сверить состояние репозиториев')]}


class GeneralPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.operation = Path(tmp.name)/'operation'
        self.operation.mkdir()
        self.ui = WebUI(self.operation)
        self.stop = Mock()
        self.stop.is_set.return_value = False

    def controller(self, session):
        return GeneralPlan(self.ui,session,self.stop,{'project':'example'})

    def test_interrupted_write_is_reconciled_after_restart_without_repeating_it(self):
        def interrupted(role, prompt, mode):
            if role == 'planning':
                return json.dumps(proposal())
            self.assertEqual(role, 'execution')
            raise Interrupted('stop after write')
        with self.assertRaises(Interrupted):
            self.controller(interrupted).run()
        self.assertEqual(read(self.operation/'general-plan.json')['steps'][0]['status'],'running')
        def resume(role, prompt, mode):
            self.assertEqual((role,mode),('review','plan'))
            if 'Предыдущая попытка' in prompt or prompt.startswith(FINAL):
                return '{"result":"commit 123 confirmed"}'
            return '{"accepted":true}'
        self.assertEqual(self.controller(resume).run(),'commit 123 confirmed')

    def test_external_condition_is_checked_before_continuing(self):
        def session(role, prompt, mode):
            if role=='planning':
                return json.dumps(proposal())
            if role=='execution':
                return '{"wait":"Примите PR 17"}'
            if role=='research':
                self.assertIn('Примите PR 17',prompt)
                return '{"ready":"PR 17 merged"}'
            if 'Предыдущая попытка' in prompt:
                self.assertIn('PR 17 merged', prompt)
                return '{"result":"commit verified"}'
            return '{"result":"done"}' if prompt.startswith(FINAL) else '{"accepted":true}'
        self.assertEqual(self.controller(session).run(),'done')

    def test_a_required_approval_precedes_execution(self):
        events = []
        def ask(kind,title,options,**kwargs):
            self.assertIn('Синхронизировать',title)
            events.append('approved')
            return 0
        self.ui.ask = ask
        def session(role,prompt,mode):
            if role=='planning':
                return json.dumps({**proposal(),'approval':'Запрошено согласование'})
            if role=='decision':
                return '{"needs_user":true}'
            if role=='execution':
                self.assertEqual(events,['approved'])
                return '{"result":"commit verified"}'
            return '{"result":"done"}' if prompt.startswith(FINAL) else '{"accepted":true}'
        self.assertEqual(self.controller(session).run(),'done')

    def test_step_result_with_additional_fields_is_reviewed_without_rerun(self):
        calls = []

        def session(role, prompt, mode):
            calls.append(role)
            if role == 'planning':
                return json.dumps(proposal('read'))
            if role == 'research':
                return json.dumps({'result':'Сверка выполнена', 'question':None, 'evidence':['Отчёт sync']})
            if prompt.startswith(FINAL):
                return '{"result":"Проверено"}'
            data = json.loads(prompt.rsplit('\n', 1)[1])
            self.assertEqual(data['step']['candidate'], 'Сверка выполнена')
            self.assertEqual(data['step']['response_details'], {'evidence':['Отчёт sync']})
            return '{"accepted":true}'

        self.assertEqual(self.controller(session).run(), 'Проверено')
        self.assertEqual(calls, ['planning', 'research', 'review', 'review'])

    def test_conflicting_answer_and_qualified_write_retry_cannot_advance(self):
        controller = self.controller(Mock())
        step = {'status':'reconcile'}
        with self.assertRaisesRegex(ValueError, 'result, wait'):
            controller.accept_output(step, {'result':'Сверка выполнена', 'wait':'Дождаться PR'})
        with self.assertRaisesRegex(ValueError, 'Повтор записи'):
            controller.accept_output(step, {'retry':'Запустить команду', 'blocker':'Не подтверждён результат'})
        self.assertEqual(step, {'status':'reconcile'})

    def test_cyclic_or_missing_dependencies_cannot_start(self):
        plan = proposal()
        for dependency in ('work','missing'):
            plan['steps'][0]['depends_on'] = [dependency]
            with self.assertRaises(ValueError):
                validate_plan(plan)
