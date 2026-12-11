import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from controller import Interrupted, read, save
from general_plan import FINAL, GeneralPlan
from general_recovery import SessionFailure
from operator_worker import WebUI
from project_checks import ProjectChecks, register
import read_resolution


class AutonomousReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root/'project'
        self.project.mkdir()
        adapter = self.root/'reader.py'
        adapter.write_text('import json, sys\nrequest = json.load(sys.stdin)\n'
                           'if request["operation"] == "fixture.unavailable": sys.exit(1)\n'
                           'assert request["arguments"] == {"order":"Q-8"}\n'
                           'print(json.dumps({"message":"Order checked","data":{"state":"signed"}}))\n',
                           encoding='utf-8')
        manifest = self.root/'reads.json'
        entry = dict(title='Read order', check='Confirm order state', parameters={'order':'Q-[0-9]+'})
        save(manifest, dict(version=1, script=adapter.name, operations={
            'fixture.order':entry, 'fixture.unavailable':entry}))
        directory = self.root/'registry'
        directory.mkdir()
        self.checks = ProjectChecks(register(directory, self.project, read_operations=manifest), self.project)
        self.folder = self.root/'assignment'
        self.folder.mkdir()
        self.accepted = dict(id='order', title='Identify order', check='Found ID', mode='read',
                             depends_on=[], status='done', result='Order Q-8')
        self.step = dict(id='inspect', title='Inspect order', check='Confirm signature and old print layout',
                         mode='read', depends_on=['order'], status='pending')
        self.consumer = dict(id='report', title='Report decision', check='Report signature',
                             mode='read', depends_on=['inspect'], status='pending')
        self.save_steps()

    def save_steps(self):
        save(self.folder/'general-plan.json', dict(steps=[self.accepted, self.step, self.consumer],
                                                   answers=[], sources=['orders.md']))

    def controller(self, session):
        return GeneralPlan(WebUI(self.folder), session, Event(), {'project':'orders'}, checks=self.checks)

    def test_old_question_selects_another_source_and_recovers_receipt_after_restart(self):
        self.step.update(status='question', decision='b'*32, question='Read failed', resume_phase='read',
                         recovery_history=[dict(at=1, phase='read', detail='Read failed')])
        self.save_steps()
        def data(prompt):
            return json.loads(prompt.rsplit('\n', 1)[1])
        calls = []

        def choose(role, prompt, mode):
            self.assertEqual((role, mode), ('decision', 'plan'))
            context = data(prompt)
            self.assertEqual(context['consumers'][0]['check'], self.consumer['check'])
            self.assertIn('fixture.order', context['read_operations'])
            self.assertIn('Q-8', context['dependencies']['order'])
            probes = context['step'].get('evidence_reads', [])
            if probes:
                self.assertEqual(probes[0]['status'], 'failed')
            name = 'fixture.order' if probes else 'fixture.unavailable'
            calls.append(name)
            return json.dumps({'operation':name, 'arguments':{'order':'Q-8'}})

        controller = self.controller(choose)
        accept = controller.accept_evidence_read
        def crash_before_checkpoint(step, receipt):
            if receipt['status'] == 'passed':
                raise Interrupted('process lost after saving receipt')
            accept(step, receipt)

        with patch.object(controller, 'accept_evidence_read', side_effect=crash_before_checkpoint):
            with self.assertRaises(Interrupted):
                controller.run()
        self.assertEqual(calls, ['fixture.unavailable', 'fixture.order'])

        def finish(role, prompt, mode):
            if prompt.startswith(FINAL):
                self.assertIn('signed', prompt)
                return '{"result":"Report filed"}'
            context = data(prompt)
            step = context['step']
            self.assertIn('signed', prompt)
            if role == 'decision':
                return json.dumps(dict(scope='old print layout', basis='orders.md only requires signature',
                                       result='Q-8 is signed according to the order receipt'))
            if role == 'review' and step['id'] == 'inspect':
                self.assertTrue(prompt.startswith(read_resolution.SCOPE_REVIEW))
                self.assertIn('Report signature', prompt)
                return '{"scope_accepted":true}'
            self.assertEqual(step['id'], 'report')
            return '{"accepted":true}' if role == 'review' else '{"result":"Reported Q-8 signature"}'

        with patch('project_reads.invoke', side_effect=AssertionError('repeat read')), patch.object(
                WebUI, 'poll_answer', side_effect=AssertionError('unexpected operator question')):
            self.assertEqual(self.controller(finish).run(), 'Report filed')
        previous, step, consumer = read(self.folder/'general-plan.json')['steps']
        self.assertEqual(previous, self.accepted)
        self.assertEqual((step['check'], step['depends_on']), (self.step['check'], ['order']))
        self.assertEqual((step['status'], consumer['status']), ('done', 'done'))
        self.assertIn('old print layout', step['result'])
        self.assertEqual(len(list((self.folder/'registered-checks').glob('*.json'))), 2)

    def test_new_read_failure_requires_independent_scope_verdict(self):
        session = Mock(side_effect=[
            SessionFailure('Read timed out', 'timeout', [], {}),
            '{"scope":"old layout","basis":"orders.md","result":"signed"}',
            '{"accepted":true}', '{"correction":"Missing signature evidence"}',
            '{"result":"Signature verified in archive"}', '{"accepted":true}',
            '{"result":"Report filed"}', '{"accepted":true}', '{"result":"Done"}'])
        controller = self.controller(session)
        self.assertEqual(controller.run(), 'Done')
        step = controller.state['steps'][1]
        self.assertEqual(step['corrections'], ['Missing signature evidence'])
        self.assertNotIn('scope_proposal', step)
        self.assertEqual(step['result'], 'Signature verified in archive')
        self.assertEqual([call.args[0] for call in session.call_args_list[:5]],
                         ['research', 'decision', 'review', 'review', 'research'])

    def test_executor_can_request_a_source_before_a_failure(self):
        def session(role, prompt, mode):
            if prompt.startswith(FINAL):
                return '{"result":"Done"}'
            data = json.loads(prompt.rsplit('\n', 1)[1])
            if role == 'research' and data['step']['id'] == 'inspect':
                self.assertIn('fixture.order', data['read_operations'])
                return '{"operation":"fixture.order","arguments":{"order":"Q-8"}}'
            if role == 'decision':
                self.assertIn('signed', prompt)
                return '{"result":"Confirmed signature and layout in order archive"}'
            return '{"accepted":true}' if role == 'review' else '{"result":"Report filed"}'
        self.assertEqual(self.controller(session).run(), 'Done')

    def test_invalid_operations_cannot_trigger_execution(self):
        self.checks.checks['tracker.config-status'] = {}
        step = dict(self.step, resolving_read='read failed')
        for operation, arguments in [('tracker.config-status', {}), ('unknown', {}),
                                     ('fixture.order', {'order':'bad'}), ('fixture.order', {'cmd':'shell'})]:
            with self.subTest(operation=operation, arguments=arguments), self.assertRaises(ValueError):
                read_resolution.apply(step, dict(operation=operation, arguments=arguments), self.checks)
        proposal = dict(operation='fixture.order', arguments={'order':'Q-8'})
        read_resolution.apply(step, proposal, self.checks)
        with self.assertRaises(ValueError):
            read_resolution.apply(step, proposal, self.checks)
        self.assertEqual(len(step['evidence_reads']), 1)

    def test_distinct_successful_reads_continue_and_failed_reads_are_bounded(self):
        step = dict(self.step)
        for number in range(8):
            read_resolution.propose_read(step, dict(operation='fixture.order', arguments={'order':f'Q-{number}'}),
                                         self.checks)
            step['evidence_reads'][-1]['status'] = 'done' if number < 5 else 'failed'
        with self.assertRaises(ValueError):
            read_resolution.propose_read(step, dict(operation='fixture.order', arguments={'order':'Q-8'}), self.checks)

    def test_real_question_and_saved_reply_survive_restart(self):
        self.step.update(status='question', resume_phase='read', question='Read failed', decision='a'*32,
                         recovery_note='Read failed')
        save(self.folder/('reply-' + 'a'*32 + '.json'), dict(value='See signed-order.md'))
        self.save_steps()
        def session(role, prompt, mode):
            self.assertNotEqual(role, 'decision')
            self.assertIn('signed-order.md', prompt)
            return '{"result":"signed"}' if role == 'research' or prompt.startswith(FINAL) else '{"accepted":true}'
        self.assertEqual(self.controller(session).run(), 'signed')
        step = dict(self.step)
        read_resolution.apply(step, {'question':'Which order was approved?'}, self.checks)
        step['recovery_note'] = step['question']
        self.assertFalse(read_resolution.unanswered_technical_read(self.folder, step))
