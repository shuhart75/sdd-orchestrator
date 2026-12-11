import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from controller import Blocked, Interrupted, read
from general_plan import FINAL, GeneralPlan, validate_plan
from general_recovery import AuditBlocked, SessionFailure, SessionReply
from operator_worker import WebUI


def proposal(mode='write'):
    return {'sources':['AGENTS.md'], 'steps':[dict(id='work',title='Синхронизировать',
            mode=mode,depends_on=[],check='Сверить состояние репозиториев')]}


def read_step(key, *dependencies):
    return dict(id=key, title=key, mode='read', check='Confirm ' + key, depends_on=list(dependencies))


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

    def test_independent_substeps_use_open_slots_and_resume_only_unfinished_work(self):
        follow_review = Event()
        slow_started = Event()
        plan = {'sources': [], 'steps': [
            dict(read_step('report'), substeps=[read_step('fast'), read_step('slow'), read_step('follow', 'fast')])]}

        def interrupted(role, prompt, mode):
            if role == 'planning':
                return json.dumps(plan)
            data = json.loads(prompt.rsplit('\n', 1)[-1])
            key = data['step']['id']
            if role == 'review':
                if key == 'follow':
                    follow_review.set()
                return '{"accepted":true}'
            if key == 'slow':
                slow_started.set()
                self.assertTrue(follow_review.wait(12), 'dependent work waited for an unrelated slow read')
                raise Interrupted('lost session')
            if key == 'fast':
                self.assertTrue(slow_started.wait(12), 'independent work did not overlap')
            if key == 'follow':
                state = read(self.operation/'general-plan.json')
                self.assertEqual(next(step['status'] for step in state['steps'] if step['id'] == 'fast'), 'done')
                self.assertIn('fast checked', prompt)
            return json.dumps({'result': key + ' checked'})

        with self.assertRaises(Interrupted):
            self.controller(interrupted).run()
        saved = {step['id']: step['status'] for step in read(self.operation/'general-plan.json')['steps']}
        self.assertEqual(saved, {'fast':'done', 'slow':'running', 'follow':'done', 'report':'pending'})
        calls = []

        def resumed(role, prompt, mode):
            if prompt.startswith(FINAL):
                return '{"result":"report accepted"}'
            data = json.loads(prompt.rsplit('\n', 1)[-1])
            calls.append((role, data['step']['id']))
            if role == 'review':
                return '{"accepted":true}'
            if data['step']['id'] == 'report':
                self.assertEqual(data['dependencies'], {key: key + ' checked' for key in ('fast', 'slow', 'follow')})
            return json.dumps({'result':data['step']['id'] + ' checked'})

        self.assertEqual(self.controller(resumed).run(), 'report accepted')
        self.assertEqual(calls, [('research', 'slow'), ('review', 'slow'), ('research', 'report'), ('review', 'report')])

    def test_timed_out_read_can_split_the_same_saved_step_and_pass_evidence_to_parent(self):
        calls = []

        def session(role, prompt, mode):
            if role == 'planning':
                return json.dumps({'sources': [], 'steps': [read_step('report')]})
            if prompt.startswith(FINAL):
                return '{"result":"report accepted"}'
            data = json.loads(prompt.rsplit('\n', 1)[-1])
            step = data['step']
            if role == 'review':
                return '{"accepted":true}'
            if step['id'] != 'report':
                self.assertEqual(data['parent_step']['id'], 'report')
                return json.dumps({'result':step['id'] + ' checked', 'references':['record ' + step['id']]})
            calls.append('report')
            if len(calls) == 1:
                raise SessionFailure('timeout', 'timeout', ['Read only the remaining data.'], {'session':'first'})
            if len(calls) == 2:
                self.assertIn('Read only the remaining data.', prompt)
                return SessionReply(json.dumps({'substeps':[read_step('one'), read_step('two')]}), {'session':'second'})
            self.assertEqual(step['check'], 'Confirm report')
            self.assertIn('Собери итог по принятым подшагам', prompt)
            self.assertEqual(data['substep_evidence'], {
                'one':{'references':['record one']}, 'two':{'references':['record two']}})
            return '{"result":"combined"}'

        self.assertEqual(self.controller(session).run(), 'report accepted')
        saved = read(self.operation/'general-plan.json')['steps']
        self.assertEqual([(step['id'], step['status']) for step in saved],
                         [('one','done'), ('two','done'), ('report','done')])
        self.assertEqual([attempt['session'] for attempt in saved[-1]['attempts']], ['first', 'second'])

    def test_interruption_during_substep_review_keeps_candidate_for_a_fresh_reviewer(self):
        plan = {'sources': [], 'steps': [
            dict(read_step('report'), substeps=[read_step('collect'), read_step('verify', 'collect')])]}

        def interrupted(role, prompt, mode):
            if role == 'planning':
                return json.dumps(plan)
            self.assertEqual(json.loads(prompt.rsplit('\n', 1)[-1])['step']['id'], 'collect')
            if role == 'review':
                raise Interrupted('review interrupted')
            return '{"result":"stored source observations"}'

        with self.assertRaises(Interrupted):
            self.controller(interrupted).run()
        stored = read(self.operation/'general-plan.json')['steps'][0]
        self.assertEqual((stored['status'], stored['candidate']), ('review', 'stored source observations'))

        def resumed(role, prompt, mode):
            if prompt.startswith(FINAL):
                return '{"result":"complete"}'
            data = json.loads(prompt.rsplit('\n', 1)[-1])
            if data['step']['id'] == 'collect':
                self.assertEqual(role, 'review')
                self.assertEqual(data['step']['candidate'], 'stored source observations')
            return '{"accepted":true}' if role == 'review' else '{"result":"checked"}'

        self.assertEqual(self.controller(resumed).run(), 'complete')

    def test_resumed_read_reuses_the_saved_answer_without_another_decision(self):
        question = 'Какую контрольную фразу добавить?'
        reply = 'Продолжаем с сохранённого шага'
        self.ui.poll_answer = Mock(return_value=reply)
        calls = []

        def interrupted(role, prompt, mode):
            calls.append(role)
            if role == 'planning':
                return json.dumps({'sources': [], 'steps': [read_step('report')]})
            if role == 'decision':
                return '{"needs_user":true}'
            data = json.loads(prompt.rsplit('\n', 1)[-1])
            if 'step_answers' in data:
                self.assertEqual(data['step_answers'][0]['operator'], reply)
                raise Interrupted('read interrupted after receiving the answer')
            return json.dumps({'question':question})

        with self.assertRaises(Interrupted):
            self.controller(interrupted).run()
        self.assertEqual(calls, ['planning', 'research', 'decision', 'research'])
        before = read(self.operation/'general-plan.json')
        calls.clear()

        def resumed(role, prompt, mode):
            calls.append(role)
            if prompt.startswith(FINAL):
                return json.dumps({'result': reply})
            if role == 'review':
                return '{"accepted":true}'
            data = json.loads(prompt.rsplit('\n', 1)[-1])
            self.assertEqual(data['step_answers'], [{'question':question, 'operator':reply, 'phase':'read'}])
            if calls == ['research']:
                return json.dumps({'question':' ' + question + ' '})
            return json.dumps({'result': data['step_answers'][0]['operator']})

        self.assertEqual(self.controller(resumed).run(), reply)
        self.assertEqual(calls, ['research', 'research', 'review', 'review'])
        self.ui.poll_answer.assert_called_once()
        self.assertEqual(read(self.operation/'general-plan.json')['answers'], before['answers'])

    def test_reuse_is_limited_to_one_replay_for_the_same_step_phase_and_question(self):
        session = Mock(return_value='{"answer":"Ответ аудитора"}')
        controller = self.controller(session)
        first, second = validate_plan({'sources':[], 'steps':[read_step('first'), read_step('second')]})
        question = 'Какой ответ?'
        self.ui.poll_answer = Mock(return_value='Ответ пользователя')
        first.update(question=question, decision='a'*32)
        controller.answer(first, question, blocking=False, step_phase='read')
        for step, text, phase in ((second, question, 'read'), (first, question, 'review'),
                                  (first, 'Какое другое решение?', 'read')):
            step['question'] = text
            answer = controller.answer(step, text, blocking=False, step_phase=phase)
            self.assertEqual(answer['auditor'], 'Ответ аудитора')
        self.assertEqual(session.call_count, 3)
        first['question'] = question
        self.assertEqual(controller.answer(first, question, step_phase='read')['operator'], 'Ответ пользователя')
        first['question'] = question
        with self.assertRaisesRegex(Blocked, 'снова запросил уже сохранённый ответ'):
            controller.answer(first, question, step_phase='read')
        self.assertEqual(session.call_count, 3)

    def test_read_group_preserves_prerequisites_and_rejects_unsafe_or_cyclic_children(self):
        before = read_step('before')
        parent = dict(read_step('parent', 'before'), substeps=[read_step('one'), read_step('two', 'one')])
        downstream = read_step('after', 'parent')
        steps = validate_plan({'sources': [], 'steps': [before, parent, downstream]})
        self.assertEqual([step['depends_on'] for step in steps],
                         [[], ['before'], ['before','one'], ['before','one','two'], ['parent']])
        for children in ([read_step('one', 'two'), read_step('two', 'one')],
                         [read_step('one', 'after'), read_step('two')],
                         [read_step('before'), read_step('two')],
                         [dict(read_step('one'), mode='write'), read_step('two')]):
            with self.subTest(children=children), self.assertRaises(ValueError):
                validate_plan({'sources': [], 'steps': [before, {**parent,'substeps':children}, downstream]})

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

    def test_external_checks_keep_the_poll_schedule_and_last_write_receipt(self):
        session = Mock(return_value=SessionReply('{"pending":true}', {'session':'research'}))
        controller = self.controller(session)
        step, = validate_plan(proposal())
        step.update(status='external', wait='Дождаться PR')
        controller.state['steps'] = [step]
        controller.record_attempt(step, 'write', {'session':'execution'})
        with patch('general_plan.time.time', return_value=1000) as now:
            for attempt in range(10):
                now.return_value = 1000 + attempt * 120
                controller.advance()
                self.assertEqual(step['next_check'], now.return_value + 120)
            with patch('general_plan.time.sleep'):
                controller.advance()
        self.assertEqual(session.call_count, 10)
        self.assertEqual(step['status'], 'external')
        self.assertEqual(step['wait'], 'Дождаться PR')
        self.assertEqual([item['phase'] for item in step['attempts']], ['write'] + ['external'] * 7)

    def test_external_retry_exhaustion_keeps_condition_for_operator_response(self):
        error = SessionFailure('Поиск прервался', 'tool-errors', ['Сузь поиск'], {'session':'research'})
        session = Mock(side_effect=[error, error, '{"ready":"PR 17 принят"}'])
        controller = self.controller(session)
        step, = validate_plan(proposal())
        step.update(status='external', wait='Дождаться PR')
        controller.state['steps'] = [step]
        controller.advance()
        self.assertEqual(step['status'], 'external')
        controller.advance()
        self.assertEqual(step['status'], 'question')
        self.assertEqual(step['resume_phase'], 'external')
        self.assertEqual(step['wait'], 'Дождаться PR')
        self.assertEqual(session.call_count, 2)
        self.ui.poll_answer = Mock(return_value='PR 17, журнал интеграции')
        controller = self.controller(session)
        controller.advance()
        step, = controller.state['steps']
        self.assertEqual(step['status'], 'external')
        controller.advance()
        self.assertIn('PR 17, журнал интеграции', session.call_args.args[1])
        self.assertEqual(step['status'], 'reconcile')
        self.assertEqual(step['evidence'], 'PR 17 принят')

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

    def test_audit_tool_denial_leaves_candidate_and_does_not_repeat_the_denied_call(self):
        error = SessionFailure('Доступ к источнику запрещён', 'tool-permission', [], {'session':'review-fixture'})
        session = Mock(side_effect=error)
        controller = self.controller(session)
        step, = validate_plan(proposal())
        step.update(status='review', candidate='Сохранённый результат записи')
        controller.state['steps'] = [step]
        with self.assertRaisesRegex(AuditBlocked, 'Доступ к источнику запрещён'):
            controller.run()
        session.assert_called_once()
        self.assertEqual(session.call_args.args[::2], ('review', 'plan'))
        self.assertEqual(step['status'], 'blocked')
        self.assertEqual(step['candidate'], 'Сохранённый результат записи')
        self.assertNotIn('decision', step)

    def test_decision_cannot_use_an_unrelated_receipt_to_unlock_a_write(self):
        session = Mock(return_value='{"use_check":"other"}')
        controller = self.controller(session)
        step, unrelated = validate_plan({'sources': [], 'steps': [proposal()['steps'][0], read_step('other')]})
        step.update(status='question', question='Подтверждено ли предусловие?')
        unrelated.update(status='done', operation='fixture.read', result='Проверено')
        controller.state['steps'] = [step, unrelated]
        with self.assertRaisesRegex(AuditBlocked, 'непроверенную предпосылку'):
            controller.run()
        self.assertEqual(session.call_count, 2)
        self.assertEqual(step['status'], 'blocked')
        self.assertFalse(controller.state['answers'])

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
