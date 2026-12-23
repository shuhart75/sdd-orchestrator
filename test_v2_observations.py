"""Local streams and disposable edit groups. No external model or user project."""

import json
import os
import sys
import unittest
from unittest.mock import patch

import test_v2_native_edit as fixture
from v2 import engine, mcp, model_notes, store
from v2.execution import execution
from v2.observations import Observations
from v2.protocol import _stop_reason


class Evidence(unittest.TestCase):
    def test_shell_responses_do_not_require_incident_and_denials_are_unique(self):
        obs = Observations()
        for i in ('one', 'two', 'three', 'four'):
            tool = 'run_shell_command' if i != 'four' else 'read_file'
            call = {'type': 'tool_use', 'id': i, 'name': 'tool_call',
                    'input': {'name': tool, 'arguments': {'command': 'private'}}}
            record = {'type': 'assistant', 'message': {'content': [call]}}
            obs.event(record)
            obs.event(record)
            result = {'type': 'tool_result', 'tool_use_id': i, 'content': 'private',
                      'is_error': i == 'three'}
            obs.event({'type': 'user', 'message': {'content': [result]}})
        denial = {'tool_use_id': 'three'}
        facts = obs.report([denial, denial])
        self.assertNotIn('private', json.dumps(facts))
        self.assertEqual(4, len(facts['tool_events']))
        self.assertEqual({'returned': 2, 'denied': 1}, facts['tool_outcomes']['run_shell_command'])
        self.assertEqual({'returned': 1}, facts['tool_outcomes']['read_file'])
        req = {'jobs': 1}
        rows = {'1': dict(id=1, role='control', **facts),
                '2': {'id': 2, 'role': 'control', 'tools': {'run_shell_command': 2}}}
        summary = execution(req, {'receipts': rows, 'count': 2})
        self.assertEqual([], summary['incidents'])
        self.assertEqual(facts['tool_outcomes'], summary['tool_activity'][0]['outcomes'])
        self.assertEqual({'run_shell_command': 2}, summary['tool_activity'][1]['calls_only'])

    def test_distinguishes_gaps_and_ignores_nested_model_and_prose(self):
        obs = Observations()
        init = dict(type='system', subtype='init', model='Sample-v1', qwen_code_version='1.2',
                    session_id='root')
        obs.event(init)
        obs.event(dict(init, parent_call_id='nested', model='different'))
        obs.event(dict(type='assistant', message={'content': [
            {'type': 'tool_use', 'id': 'one', 'name': 'read_file'},
            {'type': 'tool_use', 'id': 'two', 'name': 'edit', 'parent_tool_use_id': 'nested'},
        ]}))
        obs.event(dict(type='user', message={'content': [
            {'type': 'tool_result', 'tool_use_id': 'unknown'},
        ]}))
        obs.event(dict(type='result', result='model: different', usage={
            'input_tokens': 12, 'total_tokens': False, 'private': 44,
        }))
        data = obs.report([], 'Sample-v1')
        self.assertEqual('exact', data['model_identity'])
        self.assertEqual({'input_tokens': 12}, data['usage'])
        self.assertEqual({'unmatched_result': 1}, data['tool_gaps'])
        self.assertEqual({'read_file': {'pending': 1}}, data['tool_outcomes'])
        self.assertEqual(1, data['nested_tool_events'])
        obs.event(dict(type='assistant', message={'model_id': 'unexpected'}))
        self.assertEqual('mismatch', obs.report([], 'Sample-v1')['model_identity'])
        obs.event(init)
        self.assertEqual('unconfirmed', obs.report([], 'Sample-v1')['model_identity'])

    def test_cancellation_is_not_always_timeout(self):
        base = dict(returncode=0, cancelled=False, timed_out=False)
        for flags, expected in (
            ({'cancelled': True, 'cancellation_reason': 'budget'}, 'budget'),
            ({'cancelled': True, 'cancellation_reason': 'stop-requested'}, 'cancelled'),
            ({'timed_out': True}, 'timeout'),
            ({'timed_out': True, 'idle_timeout': True}, 'idle'),
            ({'returncode': 1}, 'client_error'),
        ):
            self.assertEqual(expected, _stop_reason(base | flags, {}, False, False, False))


class ModelChoice(unittest.TestCase):
    mock = fixture.NativeEdit.mock
    start = fixture.NativeEdit.start
    run_group = fixture.NativeEdit.run_group
    tearDown = fixture.NativeEdit.tearDown

    def setUp(self):
        fixture.NativeEdit.setUp(self)
        self.commands = []
        self.responses = {}

    def session(self, executable, cwd, prompt, path, **kwargs):
        self.commands.append(executable)
        reply = fixture.NativeEdit.session(self, executable, cwd, prompt, path, **kwargs)
        cli_model = executable[-1] if '--model' in executable else 'Client-Default'
        file = path / 'stdout.jsonl'
        rows = [json.loads(s) for s in file.read_text().splitlines()]
        rows[0].update(model=self.responses.get(len(self.commands), cli_model),
                       qwen_code_version='1.2')
        file.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        return reply

    def test_requested_role_only_and_new_revision(self):
        self.start(role_model=['edit=Example-2', 'review=Sample.3'])
        with self.assertRaises(ValueError):
            self.start(role_model=['edit=Other'])
        report = self.run_group('plan', ('done', {fixture.A: 'new'}), fixture.OK)
        self.assertTrue(report['review_passed'])
        self.assertEqual([[sys.executable], [sys.executable, '--model', 'Example-2'],
                          [sys.executable, '--model', 'Sample.3']], self.commands)
        attempts = report['execution']['attempts']
        self.assertEqual(['observed', 'exact', 'exact'], [a['model_identity'] for a in attempts])
        self.assertEqual('1.2', attempts[0]['client_version'])
        self.assertEqual('returned', attempts[1]['tool_events'][0]['outcome'])
        self.assertIsNone(attempts[2]['stop_reason'])
        self.assertEqual(0, attempts[2]['exit_code'])
        engine.revise(self.project, 'next', source='demo', feedback='again',
                      native_edit=[fixture.A], role_model=['control=Another'])
        updated = self.run_group('plan', 'ok', fixture.OK, key='next')
        self.assertEqual({'control': 'Another'}, updated['role_models'])
        self.assertEqual([sys.executable], self.commands[-1])

    def test_mismatch_does_not_promote_edit_or_retry_other_model(self):
        self.start(role_model=['edit=Expected'])
        self.responses[2] = 'Other'
        out = self.run_group('plan', ('draft', {fixture.B: 'bad'}))
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertEqual({}, out['proposal']['versions'])
        self.assertEqual('model', out['execution']['attempts'][-1]['stop_reason'])
        self.assertEqual(2, len(self.commands))

    def test_missing_confirmation_blocks_approval(self):
        self.start(role_model=['review=Sample'])
        self.responses[3] = None
        out = self.run_group('plan', ('draft', {fixture.A: 'new'}), fixture.OK)
        self.assertFalse(out['review_passed'])
        self.assertEqual('blocked', out['status'])
        self.assertNotIn('diff', out['proposal'])
        self.assertEqual('unconfirmed', out['execution']['attempts'][-1]['model_identity'])
        with self.assertRaises(ValueError):
            model_notes.add(self.project, 'demo', id=3, text='guess')

    def test_invalid_or_smuggled_choices(self):
        for bad in (['edit=one', 'edit=two'], ['rev=one'], ['review=--force'], ['edit=a b'],
                    ['control='], ['preflight=none'], 'control=one'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.start(role_model=bad)
        with self.assertRaises(ValueError):
            mcp.call(self.project, 'v2_run', {'role_model': ['edit=one']})
        self.launch.assert_not_called()

    def test_expert_note_stays_out_of_reports_and_prompts(self):
        self.start(role_model=['review=Sample'])
        original = self.run_group('plan', 'draft', fixture.OK)
        for _ in range(2):
            model_notes.add(self.project, 'demo', id=3, text='private lead note')
        report = store.snapshot(self.project, 'demo', report=True)
        self.assertEqual(original['execution'], report['execution'])
        self.assertNotIn('private lead note', json.dumps(report))
        models = ['Sample', 'New', 'Client-Default']
        rows = model_notes.history(self.project, role='review', models=models)['candidates']
        self.assertEqual([], rows['New'])
        self.assertEqual([], rows['Client-Default'])
        observation, = rows['Sample']
        self.assertEqual('APPROVE', observation['action'])
        self.assertEqual(['private lead note'], [n['text'] for n in observation['notes']])
        engine.revise(self.project, 'next', source='demo', feedback='again',
                      native_edit=[fixture.A])
        self.run_group('plan', 'ok', fixture.OK, key='next')
        self.assertNotIn('private lead note', json.dumps(self.calls))
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'), self.assertRaises(ValueError):
            model_notes.add(self.project, 'demo', id=2, text='unauthorized')
        (self.path / 'model-notes.json').write_text('invalid')
        data = model_notes.history(self.project, role='review', models=models)
        self.assertEqual(1, data['unreadable_notes'])
        self.assertEqual([], data['candidates']['Sample'][0]['notes'])
