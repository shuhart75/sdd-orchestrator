"""Isolated native review pilot. No external clients or working tree changes."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import test_v2_native_edit as fixture
from controller import save
from test_native_agents import event, lines
from test_v2 import OK
from test_v2_native_edit import A, B, REF
from v2 import cli, engine, handoff, mcp, model_notes, proposals, review_batches, store, tool_guard
from v2.protocol import fingerprint

CHECK = 'checked examples and exceptions\nSDD INSPECTED'
LIMIT = ('[API Error: Model request exceeds the endpoint request-body limit (HTTP 413) '
         'and automatic compaction could not reduce it enough.]')
LARGE = 'title\n' + 'x' * 9000 + '\n'
TWO = {A: LARGE, B: LARGE + 'end'}


class Batches(unittest.TestCase):
    mock = fixture.NativeEdit.mock
    run_group = fixture.NativeEdit.run_group
    tearDown = fixture.NativeEdit.tearDown

    def setUp(self):
        fixture.NativeEdit.setUp(self)
        self.probe = self.mock(tool_guard, 'prepare', side_effect=lambda *args: ['protected'])
        self.skip = {}
        self.commands = []
        self.environments = []

    def start(self, key='demo', **kw):
        return fixture.NativeEdit.start(self, key, **({'review_batches': True, 'turns': 4} | kw))

    def session(self, command, cwd, prompt, path, **kw):
        self.commands.append(command[:])
        self.environments.append(kw['env'])
        result = fixture.NativeEdit.session(self, command, cwd, prompt, path, **kw)
        packet = self.calls[-1]
        number = int(path.name.split('-')[-1])
        log = path / 'stdout.jsonl'
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        sid = rows[0]['session_id']
        # The transport tests use shorthand for a complete, correctly linked response.
        proposal = packet['proposal']
        if 'source_ids' in proposal and rows[-1].get('result') == CHECK:
            manifest = json.loads(self.copies[-1][proposal['manifest_file']])
            ids = manifest['batches'][proposal['batch'] - 1] or ['NONE']
            rows[-1]['result'] = 'SDD RULE ' + ' '.join(ids) + ' TASK\n' + CHECK
        if 'source_ids' in proposal and rows[-1].get('result') == OK and packet['role'] == 'review':
            ids = [k for r in proposal['inspections'] for k in r['checks']]
            rows[-1]['result'] = 'SDD KEEP ' + ' '.join(ids) + ' TASK\n' + OK
        if '--model' in command:
            rows[0]['model'] = command[-1] if 'model' not in self.skip.get(number, ()) else 'other'
        for name, absolute in packet['read_paths'].items():
            if not name.startswith(('SDD-changes-', 'SDD-inspections-', 'SDD-excerpts-',
                                    'SDD-delta-', 'SDD-context-', 'SDD-returns-', 'SDD-analysis-')) and (
                name not in proposal.get('recheck_files', []) or 'recheck' in self.skip.get(number, ())
            ):
                continue
            if any(name.startswith('SDD-' + k + '-') for k in self.skip.get(number, ())):
                continue
            rows[-1:-1] = [
                dict(event('assistant', {'type': 'tool_use', 'id': name, 'name': 'read_file',
                                         'input': {'file_path': absolute}}), session_id=sid),
                dict(event('user', {'type': 'tool_result', 'tool_use_id': name,
                                    'content': Path(absolute).read_bytes().decode()}), session_id=sid),
            ]
        log.write_text(lines(rows))
        return result

    def test_exact_short_review_and_scope(self):
        self.start(restrictions=['keep limits'], role_model=['inspect=alpha'])
        env = {'HOME': str(self.home), 'TMPDIR': str(self.home / 'tmp')}
        with patch.dict(os.environ, env):
            out = self.run_group('author plan', ('author answer', {A: 'local draft\r\n', B: 'two\nextra'}),
                                 CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(['control', 'edit', 'inspect', 'review'], [c['role'] for c in self.calls])
        self.probe.assert_not_called()
        self.assertFalse(out['boundaries']['guarded_tools'])
        self.assertEqual([[sys.executable], [sys.executable], [sys.executable, '--model', 'alpha'],
                          [sys.executable]], self.commands)
        for actual, attempt, rules in zip(self.environments, out['execution']['attempts'], self.rules):
            self.assertEqual(env, {key: actual[key] for key in env})
            self.assertNotIn('tool_guard', attempt)
            self.assertEqual('passed', attempt['tool_check'])
            self.assertIn('run_shell_command', rules['permissions']['deny'])
            self.assertEqual(attempt['role'] == 'edit', 'edit' in rules['tools']['core'])
        self.assertEqual([[], [f'Edit(./{A})', f'Edit(./{B})'], [], []],
                         [r['permissions']['allow'] for r in self.rules])
        self.assertEqual('INSPECTED', model_notes.history(
            self.project, role='inspect', models=['alpha'])['candidates']['alpha'][0]['action'])
        self.assertEqual(['plan', 'default', 'plan', 'plan'], self.modes)
        check = self.calls[2]
        self.assertEqual(['keep limits'], check['boundaries']['restrictions'])
        self.assertIn(REF, check['proposal']['sources'])
        self.assertNotIn('history', check)
        self.assertNotIn('author plan', json.dumps([check, self.copies[2]]))
        self.assertNotIn('SDD APPROVE', self.guides[2])
        info = out['batch_review']
        self.assertEqual({'1': 3}, info['completed'])
        self.assertEqual(4, info['final_review'])
        self.assertEqual([], info['pending'])
        plan = info['plan']
        self.assertEqual(out['proposal']['revision'], plan['revision'])
        self.assertEqual([['F1', 'F2']], plan['batches'])
        self.assertEqual(sorted([A, B]), [p['path'] for p in plan['fragments']])
        first = plan['fragments'][1]
        self.assertEqual(([2, 3], [2, 2]), (first['before'], first['after']))
        self.assertEqual('Old\r\n', check['proposal']['excerpts'][1]['old'])
        for i in (2, 3):
            prop = self.calls[i]['proposal']
            self.assertEqual('', prop['diff'])
            self.assertEqual(out['proposal']['diff'], self.copies[i][prop['full_diff_file']])
            self.assertEqual(plan, json.loads(self.copies[i][prop['manifest_file']]))
        self.assertEqual(3, self.calls[3]['proposal']['inspections'][0]['id'])
        self.assertTrue(Path(cli.download(out)['patch']).is_file())
        self.assertNotIn('plan', handoff.handoff(self.project, 'demo')['batch_review'])

    def test_revert_and_delta_after_revise_do_not_carry_inspection_or_author_prose(self):
        self.start(turns=8)
        out = self.run_group(
            'private brief', ('private answer', {A: 'bad', B: 'kept'}), CHECK,
            'SDD FIX R3.1 TASK\nprivate concern\nSDD REVISE',
            'private fix', ('private final', {A: self.originals[A]}),
            CHECK, 'SDD KEEP R7.1 TASK\nRemainder is valid.\n'
                   'SDD FIXED D4.1.F2 R7.1 TASK\nOriginal text restored.\n'
                   'SDD DISMISS D4.1.F1 R7.1 TASK\nThe other document already met the goal.\nSDD APPROVE',
        )
        self.assertTrue(out['review_passed'])
        info = out['batch_review']
        self.assertEqual({'1': 7}, info['completed'])
        self.assertEqual([B], out['proposal']['file_sets']['patch'])
        self.assertEqual([A], out['proposal']['since_review']['files'])
        self.assertIn('-bad', out['proposal']['since_review']['diff'])
        self.assertCountEqual([(A, ['since_review']), (B, ['patch'])],
                         [(f['path'], f['basis']) for f in info['plan']['fragments']])
        self.assertEqual('bad', self.copies[6][self.calls[6]['proposal']['previous_files'][A]])
        self.assertNotIn('private concern', json.dumps([self.calls[6], self.copies[6]]))
        self.assertEqual([7], out['execution']['attempts'][-1]['inspections'])
        self.assertEqual('SDD FIX R3.1 TASK\nprivate concern', out['findings'][0]['text'])

    def test_seed_and_revise_keep_inherited_change_but_no_extra_grant(self):
        fixture.NativeEdit.start(self, 'seed')
        self.run_group('old', ('was', {A: 'first'}), OK, key='seed')
        self.start(native_edit=[B], from_proposal='seed')
        out = self.run_group('plan', ('addition', {B: 'new'}), CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual([A], out['proposal']['file_sets']['inherited'])
        self.assertEqual([B], out['boundaries']['copy_edit_targets'])
        rows = out['batch_review']['plan']['fragments']
        self.assertCountEqual([(A, ['patch']), (B, ['patch', 'since_review'])],
                         [(r['path'], r['basis']) for r in rows])
        self.assertNotIn('prior_approvals', self.calls[-2]['proposal'])
        engine.revise(self.project, 'next', source='demo', feedback='fix b', turns=4,
                      native_edit=[B], review_batches=True)
        out = self.run_group('plan', ('fix', {B: 'two'}), CHECK, OK, key='next')
        self.assertTrue(out['review_passed'])
        self.assertEqual([A], out['proposal']['file_sets']['patch'])
        self.assertEqual([B], out['proposal']['since_review']['files'])

    def test_limit_retries_only_failed_portion_once_with_smaller_input(self):
        self.start(turns=6)
        out = self.run_group('plan', ('draft', TWO), CHECK, LIMIT, CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual({'1': 3, '2': 5}, out['batch_review']['completed'])
        self.assertEqual(6, len(set(self.roots)))
        attempts = out['execution']['attempts']
        self.assertEqual('context-limit', attempts[3]['stop_reason'])
        self.assertEqual(4, attempts[4]['retry_of'])
        self.assertLess(attempts[4]['prompt_bytes'], attempts[3]['prompt_bytes'])
        self.assertEqual([3, 5], attempts[5]['inspections'])
        self.assertNotIn('excerpts', self.calls[4]['proposal'])
        name = self.calls[4]['proposal']['excerpts_file']
        self.assertEqual(self.calls[3]['proposal']['excerpts'], [json.loads(self.copies[4][name])])
        self.assertNotIn('x' * 9000, json.dumps(self.calls[-1]))
        self.assertNotIn('checked examples', json.dumps([self.calls[3], self.copies[3]]))

    def test_second_context_failure_leaves_first_result_and_gap(self):
        self.start(turns=10)
        out = self.run_group('plan', ('draft', TWO), CHECK, LIMIT, 'compression_failed_api_error')
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertEqual(5, out['sessions'])
        self.assertNotIn('patch', cli.download(out))
        info = out['batch_review']
        self.assertEqual('context-limit', info['gap']['reason'])
        self.assertEqual([2], info['pending'])
        self.assertEqual({'1': 3}, info['completed'])
        self.assertIn('exceptions', handoff.page(self.project, 'demo', id=3)['text'])
        self.assertNotIn('diff', out['proposal'])

    def test_oversized_single_line_is_not_truncated_or_inlined_on_retry(self):
        huge = 'строка' * 12000
        self.start(turns=5)
        out = self.run_group('plan', ('draft', {B: huge}), LIMIT, CHECK, OK)
        self.assertTrue(out['review_passed'])
        for i in (2, 3):
            self.assertNotIn(huge, json.dumps(self.calls[i], ensure_ascii=False))
            name = self.calls[i]['proposal']['excerpts_file']
            self.assertEqual(huge, json.loads(self.copies[i][name])['new'])
        attempts = out['execution']['attempts']
        self.assertLess(attempts[3]['prompt_bytes'], attempts[2]['prompt_bytes'])

    def test_interruption_during_retry_does_not_reset_allowance(self):
        def interrupt(turn, cwd):
            if turn == 4:
                raise KeyboardInterrupt
        self.start(turns=8)
        self.hook = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_group('plan', ('draft', {B: 'changed'}), LIMIT, CHECK)
        info = store.snapshot(self.project, 'demo')
        self.assertEqual('interrupted', info['status'])
        engine.send(self.project, 'demo', 'resume', info['last_seq'])
        out = self.run_group()
        self.assertEqual('blocked', out['status'])
        self.assertEqual('interrupted_retry', out['batch_review']['gap']['reason'])
        self.assertEqual(4, out['sessions'])

    def test_new_message_during_inspection_requires_fresh_draft_and_inspection(self):
        def steer(turn, cwd):
            if turn == 3:
                seq = store.snapshot(self.project, 'demo')['last_seq']
                engine.send(self.project, 'demo', 'message', seq, 'check related exception')
        self.start(turns=7)
        self.hook = steer
        out = self.run_group('plan', ('draft', {B: 'changed'}), CHECK, 'new', 'kept', CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertTrue(out['execution']['attempts'][2]['superseded'])
        self.assertEqual({'1': 6}, out['batch_review']['completed'])
        self.assertEqual(5, out['batch_review']['target'])
        self.assertEqual([6], out['execution']['attempts'][-1]['inspections'])

    def test_cli_and_mode_identity(self):
        with patch.object(Path, 'cwd', return_value=self.project), patch.object(cli, 'output'):
            cli.main(['run', 'example', '--native-edit', B, '--review-batches', '--turns', '4',
                      '--goal', 'check', '--criterion', 'complete', '--role-model', 'inspect=chosen'])
        req, _ = store.load(store.folder(self.project, 'example'))
        self.assertEqual({'inspect': 'chosen'}, req['role_models'])
        self.assertFalse(req['guarded_tools'])
        self.assertTrue(req['review_batches'])
        with self.assertRaisesRegex(ValueError, 'Ключ занят'):
            engine.start(self.project, 'example', native_edit=[B], turns=4,
                         goal='check', criteria=['complete'], guarded_tools=True,
                         review_batches=True, role_model=['inspect=chosen'])

    def test_guard_is_opt_in_and_never_falls_back(self):
        self.start(guarded_tools=True)
        out = self.run_group('plan', ('draft', {B: 'updated'}), CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertTrue(out['boundaries']['guarded_tools'])
        self.assertEqual([[], [A, B], [], []], [a.args[2] for a in self.probe.call_args_list])
        self.assertEqual([['protected']] * 4, self.commands)
        self.assertEqual(['passed'] * 4, [r['tool_guard'] for r in out['execution']['attempts']])
        self.probe.side_effect = ValueError('unavailable')
        self.start('unavailable', guarded_tools=True)
        blocked = self.run_group(key='unavailable')
        self.assertEqual('blocked', blocked['status'])
        self.assertEqual('unavailable', blocked['execution']['attempts'][0]['tool_guard'])
        self.assertEqual(4, len(self.commands))

    def test_unauthorized_tool_blocks_each_role_before_export(self):
        for turn in range(4):
            key = f'role{turn}'
            with self.subTest(turn=turn):
                self.start(key)
                steps = ['plan', ('draft', {B: 'changed'}), CHECK, OK]
                text, changes = steps[turn] if turn == 1 else (steps[turn], {})
                steps[turn] = (text, changes, 'outside')
                out = self.run_group(*steps[:turn + 1], key=key)
                self.assertEqual('blocked', out['status'])
                self.assertNotIn('patch', cli.download(out))
                self.assertEqual('rejected', out['execution']['attempts'][-1]['tool_check'])
                self.assertEqual(turn + 1, len(out['execution']['attempts']))
        self.probe.assert_not_called()

    def test_changed_inspector_permissions_block_review(self):
        self.start()
        out = self.run_group('plan', ('draft', {B: 'changed'}), (CHECK, {}, 'rewrite'))
        self.assertEqual('blocked', out['status'])
        self.assertEqual('rejected', out['execution']['attempts'][-1]['tool_check'])
        self.assertNotIn('diff', out['proposal'])

    def test_successful_shell_result_in_plan_mode_blocks_approval(self):
        run_session = self.session

        def with_shell(command, cwd, prompt, path, **kwargs):
            result = run_session(command, cwd, prompt, path, **kwargs)
            if self.calls[-1]['role'] == 'review':
                log = path / 'stdout.jsonl'
                rows = [json.loads(line) for line in log.read_text().splitlines()]
                tool = {'type': 'tool_use', 'name': 'run_shell_command', 'id': 'shell', 'input': {}}
                reply = {'type': 'tool_result', 'tool_use_id': 'shell', 'content': 'ok'}
                rows[-1:-1] = [dict(event(role, part), session_id=rows[0]['session_id'])
                               for role, part in [('assistant', tool), ('user', reply)]]
                log.write_text(lines(rows))
            return result

        self.start()
        with patch.object(engine, 'run_session', side_effect=with_shell):
            out = self.run_group('plan', ('draft', {B: 'changed'}), CHECK, OK)
        last = out['execution']['attempts'][-1]
        self.assertEqual('plan', last['permission_mode'])
        self.assertEqual('rejected', last['tool_check'])
        self.assertEqual('blocked', out['status'])
        self.assertNotIn('patch', cli.download(out))

    def test_previous_groups_reuse_guard_for_original_command_and_revision(self):
        def previous(key):
            folder = store.folder(self.project, key)
            req, state = store.load(folder)
            req['schema'] = 3
            state['binding'] = fingerprint(req)
            save(folder / 'request.json', req)
            store.checkpoint(folder, state, 'previous')
            return folder / 'request.json'

        self.start(guarded_tools=True)
        request = previous('demo')
        raw = request.read_bytes()
        self.start()
        out = self.run_group('plan', ('draft', {B: 'changed'}), CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(3, out['batch_review']['schema'])
        self.assertEqual(raw, request.read_bytes())
        args = dict(source='demo', feedback='review', turns=4, native_edit=[B], review_batches=True)
        engine.revise(self.project, 'next', guarded_tools=True, **args)
        request = previous('next')
        raw = request.read_bytes()
        engine.revise(self.project, 'next', **args)
        self.assertTrue(self.run_group('plan', ('draft', {B: 'fixed'}), CHECK, OK,
                                       key='next')['review_passed'])
        self.assertEqual(raw, request.read_bytes())
        self.assertEqual([['protected']] * 8, self.commands)

    def test_missing_or_wrong_mode_evidence_cannot_authorize_export(self):
        for guarded in (False, True):
            key = f'guard{guarded}'
            self.start(key, guarded_tools=guarded)
            out = self.run_group('plan', ('draft', {B: 'changed'}), CHECK, OK, key=key)
            self.assertTrue(out['review_passed'])
            path = store.folder(self.project, key)
            req, state = store.load(path)
            for item in state['receipts'].values():
                original = dict(item)
                item.pop('tool_guard' if guarded else 'tool_check')
                item['tool_check' if guarded else 'tool_guard'] = 'passed'
                store.checkpoint(path, state, 'corrupt')
                with self.subTest(guarded=guarded, role=item['role']), self.assertRaises(ValueError):
                    store.snapshot(self.project, key, report=True)
                item.clear()
                item.update(original)
            del req['guarded_tools']
            state['binding'] = fingerprint(req)
            save(path / 'request.json', req)
            store.checkpoint(path, state, 'corrupt')
            with self.assertRaises(ValueError):
                store.load(path)

    def test_budget_reserves_final_and_retry(self):
        self.start(turns=4)
        out = self.run_group('plan', ('draft', TWO))
        self.assertEqual('turns_exhausted', out['status'])
        self.assertEqual([1, 2], out['batch_review']['pending'])
        self.assertEqual(3, out['batch_review']['gap']['required'])
        self.assertEqual(2, out['sessions'])
        self.start('retry', turns=5)
        out = self.run_group('plan', ('draft', TWO), CHECK, LIMIT, key='retry')
        self.assertEqual('turns_exhausted', out['status'])
        self.assertEqual([2], out['batch_review']['pending'])
        self.assertEqual(1, out['batch_review']['gap']['turns_left'])
        self.assertNotIn('diff', out['proposal'])

    def test_editor_with_uncertain_effects_is_not_replayed_as_an_inspection(self):
        self.start(turns=8)
        out = self.run_group('plan', (LIMIT, {B: 'unconfirmed'}))
        self.assertEqual('blocked', out['status'])
        self.assertEqual('edit', out['batch_review']['gap']['role'])
        self.assertEqual(2, out['sessions'])
        self.assertEqual({}, out['proposal']['versions'])
        self.assertNotIn('diff', out['proposal'])

    def test_no_turn_after_final_limit_or_change_to_inputs(self):
        self.start()
        out = self.run_group('plan', ('draft', {B: 'checked'}), CHECK, LIMIT)
        self.assertEqual('turns_exhausted', out['status'])
        self.assertEqual('review', out['batch_review']['gap']['role'])
        self.assertEqual([], out['batch_review']['pending'])
        self.assertIsNone(out['batch_review']['final_review'])
        self.assertNotIn('patch', cli.download(out))
        self.start('fresh')
        self.run_group('plan', ('draft', {B: 'changed'}), CHECK, OK, key='fresh')
        source = self.project / REF
        source.write_text('other')
        try:
            stale = store.snapshot(self.project, 'fresh', report=True)
            self.assertEqual('stale', stale['status'])
            self.assertFalse(stale['review_passed'])
            self.assertNotIn('patch', cli.download(stale))
        finally:
            source.write_text(self.originals[REF])

    def test_expiring_time_and_preflight(self):
        self.start(turns=5, preflight='can read')
        with patch.object(engine, 'remaining', side_effect=lambda req: 1.5 if len(self.calls) > 1 else 100):
            out = self.run_group('readable\nSDD PROCEED', 'plan')
        self.assertEqual('budget_exhausted', out['status'])
        self.assertEqual('edit', out['batch_review']['gap']['role'])
        self.assertEqual([4, 3], [r['reserve_s'] for r in out['execution']['attempts']])
        self.assertEqual(2, out['sessions'])

    def test_reject_bad_modes_before_launch(self):
        for kwargs in ({'turns': 3}, {'budget': 3}, {'preflight': 'check'}, {'allow_agent': True},
                       {'native_edit': None}, {'review_batches': False, 'role_model': ['inspect=a']}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.start(**kwargs)
        for name in ('v2_run', 'v2_revise'):
            with self.assertRaises(ValueError):
                mcp.call(self.project, name, {'review_batches': True})
        self.launch.assert_not_called()

    def test_inspection_cannot_approve_or_silently_skip_delivery(self):
        for key, steps in (
            ('premature', [OK]), ('blank', ['SDD INSPECTED']), ('truncated', [(CHECK, {}, 'truncated')]),
            ('missing', [LIMIT, CHECK]), ('wrong', [CHECK]), ('missingpatch', [CHECK, OK]),
        ):
            with self.subTest(key=key):
                self.skip = {4: ['excerpts', 'changes'], 3: ['model'] if key == 'wrong' else []}
                self.start(key, turns=5, role_model=['inspect=alpha'])
                out = self.run_group('plan', ('draft', {A: 'new'}), *steps, key=key)
                self.assertEqual('blocked', out['status'])
                self.assertFalse(out['review_passed'])
                self.assertNotIn('diff', out['proposal'])

    def test_final_context_retry_and_summary_redelivery_keep_first_pass(self):
        self.start(turns=5)
        out = self.run_group('plan', ('draft', {B: 'new'}), CHECK, LIMIT, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual([3], out['execution']['attempts'][-1]['inspections'])
        self.assertEqual(4, out['execution']['attempts'][-1]['retry_of'])
        self.assertNotIn('preliminary', self.calls[-1])
        self.start('summary', turns=5)
        out = self.run_group('plan', ('draft', {A: 'new'}), CHECK, (OK, {}, 'no-attachments'), OK,
                             key='summary')
        self.assertTrue(out['review_passed'])
        self.assertTrue(out['execution']['attempts'][3]['undelivered_summary'])
        self.assertEqual('draft', self.calls[-1]['candidate']['text'])
        self.assertEqual({'1': 3}, out['batch_review']['completed'])

    def test_no_change_still_needs_both_reads_and_no_patch(self):
        self.start()
        out = self.run_group('plan', 'no edit', CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual('no_changes', out['proposal']['status'])
        self.assertEqual([[]], out['batch_review']['plan']['batches'])
        self.assertNotIn('patch', cli.download(out))

    def test_corrupt_coverage_cannot_be_exported_or_inherited(self):
        self.start()
        self.run_group('plan', ('draft', {A: 'new'}), CHECK, OK)
        _, state = store.load(self.path)
        state['receipts']['2']['review_plan']['batches'] = [[]]
        state['receipts']['3']['fragments'] = []
        store.checkpoint(self.path, state, 'corrupt')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)
        with self.assertRaises(ValueError):
            self.start('other', from_proposal='demo')

    def test_pause_resume_and_followup_do_not_reuse_an_old_result(self):
        def pause(turn, cwd):
            if turn == 4:
                seq = store.snapshot(self.project, 'demo')['last_seq']
                engine.send(self.project, 'demo', 'pause', seq)
        self.start(turns=8)
        self.hook = pause
        out = self.run_group('plan', ('draft', TWO), CHECK, CHECK)
        self.assertEqual('paused', out['status'])
        self.assertEqual({'1': 3}, out['batch_review']['completed'])
        engine.send(self.project, 'demo', 'resume', out['last_seq'])
        out = self.run_group(CHECK, OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual({'1': 3, '2': 5}, out['batch_review']['completed'])
        self.hook = None
        self.start('ask', turns=7)
        out = self.run_group('plan', ('draft', {A: 'changed'}), 'which?\nSDD ASK', key='ask')
        self.assertEqual('question', out['status'])
        engine.send(self.project, 'ask', 'answer', out['last_seq'], 'clarification')
        out = self.run_group('new', 'unchanged', CHECK, OK, key='ask')
        self.assertTrue(out['review_passed'])
        self.assertEqual({'1': 6}, out['batch_review']['completed'])
        self.assertEqual('clarification', self.calls[-2]['messages'][0]['text'])


class Inventory(unittest.TestCase):
    def test_rebuild_long_replacement_insert_delete_crlf_and_eof(self):
        old = {'a': 'prefix\r\nexception\r\nkeep\n', 'b': '', 'c': 'remove', 'ref': 'source'}
        new = {'a': 'prefix\r\nkeep\n' + ('next line\n' * 4000) + 'last', 'b': 'inserted', 'c': '',
               'ref': 'ignored'}
        proposal = {'revision': 'r', 'base': 'b', 'patch_sha256': 'p',
                    'changes': [{'file': n} for n in 'abc']}
        plan, texts = review_batches.inventory(old, None, new, proposal, review_batches.INLINE_BYTES)
        self.assertGreater(len(plan['batches']), 2)
        self.assertEqual(list(texts), [k for group in plan['batches'] for k in group])
        self.assertNotIn('ref', {r['path'] for r in plan['fragments']})
        for name in 'abc':
            source = proposals._lines(old[name])
            for r in reversed(plan['fragments']):
                if r['path'] == name:
                    i, end = r['before']
                    fragment = texts[r['id']]
                    self.assertEqual(fragment['old'], ''.join(source[i-1:end-1]))
                    source[i-1:end-1] = [fragment['new']]
            self.assertEqual(new[name], ''.join(source))
