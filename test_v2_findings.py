"""Exercise multi-address returns on disposable copies, with no real model or user files."""

import json
import unittest

import test_v2_rule_review as fixture
from controller import save
from test_v2_native_edit import A, B, REF
from test_v2_rule_review import ISSUE, KEEP, ONE, PAIR, RULE, approve, inspect, revise
from v2 import cli, engine, handoff, store
from v2.protocol import fingerprint

RETURN = revise('SDD FIX R3.1 S5\nRestore the delegate. Otherwise eligible requests fail.')
BEGIN = ('plan', ('only owners', {A: 'Owners only.', B: 'Owners only.'}), ISSUE, RETURN)
PARTIAL = ('restore both', ('one done', {A: 'Owners and delegates within eleven days.'}))
SECOND = inspect(
    'SDD ISSUE F1 S5\nDelegates are still excluded from the guide.\n'
    'SDD RULE F2 F3 S5\nThe example now includes delegates.\n'
    'SDD ISSUE F2 F3 S5\nEleven days instead of ten.'
)
REMAIN = revise(
    'SDD FIX R7.1 S5\nThe guide still excludes delegates.\n'
    'SDD KEEP R7.2 S5\nThe example allows delegates.\n'
    'SDD FIX R7.3 S5\nThe new limit in the example breaches section one.\n'
    'SDD FIXED D4.1.F2 R7.2 S5\nSection two is restored in the example.\n'
    'SDD OPEN D4.1.F1 R7.1 S5\nSection two also applies to the guide.'
)
FINAL = approve(
    'SDD KEEP R11.1 S5\nAll examples follow both sections.\n'
    'SDD FIXED D4.1.F1 R11.1 S5\nThe guide accepts delegates.\n'
    'SDD FIXED D4.1.F2 R11.1 S5\nThe example still accepts delegates.\n'
    'SDD FIXED D8.2.F2 R11.1 S5\nThe example now gives ten days.'
)
END = ('finish', ('both done', {A: 'Owners and delegates within ten days.',
                                B: 'Owners and delegates.'}),
       inspect('SDD RULE F1 F2 F3 F4 S5\nBoth sections now match.'), FINAL)
SINGLE = ('plan', ONE, RULE, RETURN)
FIXED = approve('SDD KEEP R7.1 S5\nBoth sections match.\n'
                'SDD FIXED D4.1.F1 R7.1 S5\nThe guide now names delegates.')


class Lifecycle(unittest.TestCase):
    mock = fixture.Rules.mock
    start = fixture.Rules.start
    run_group = fixture.Rules.run_group
    setUp = fixture.Rules.setUp
    tearDown = fixture.Rules.tearDown
    session = fixture.Rules.session

    def pause(self, number, cwd):
        if number == 6:
            seq = store.snapshot(self.project, 'demo')['last_seq']
            engine.send(self.project, 'demo', 'pause', seq)

    def test_partial_edit_restart_new_defect_and_confirmation_of_every_address(self):
        self.start(turns=12)
        self.hook = self.pause
        paused = self.run_group(*BEGIN, *PARTIAL)
        self.assertEqual('paused', paused['status'])
        self.assertEqual('inspect', paused['batch_review']['next_role'])
        self.assertEqual([A], paused['proposal']['since_review']['files'])
        self.assertFalse(paused['review_passed'])
        self.assertNotIn('patch', cli.download(paused))
        brief = handoff.handoff(self.project, 'demo')['batch_review']
        self.assertNotIn('finding_history', brief)
        self.assertEqual(['D4.1.F1', 'D4.1.F2'], [a['address'] for a in brief['open_findings']])
        card, = paused['batch_review']['finding_history']
        self.assertEqual(('demo', 4, 2, ['R3.1'], ['S5']),
                         (card['key'], card['review_id'], card['target'], card['checks'], card['sources']))
        self.assertEqual([B, A], [a['path'] for a in card['addresses']])
        self.assertEqual([False, True], [a['changed'] for a in card['addresses']])
        self.assertEqual([1, 2], card['addresses'][0]['after'])
        self.assertEqual(card['revision'], paused['findings'][0]['revision'])
        self.assertIn('eligible requests', card['text'])
        self.assertEqual('prompt', card['editors'][0]['delivery'])
        self.assertEqual(6, card['editors'][0]['id'])
        self.assertEqual('one done', handoff.page(self.project, 'demo', id=6)['text'])
        for packet in self.calls[4:6]:
            self.assertEqual('D4.1', packet['proposal']['returned'][0]['id'])
        cmd = (self.project, 'demo', 'resume', paused['last_seq'])
        self.assertFalse(engine.send(*cmd)['duplicate'])
        self.assertTrue(engine.send(*cmd)['duplicate'])
        out = self.run_group(SECOND, REMAIN, *END)
        self.assertTrue(out['review_passed'])
        self.assertEqual(12, out['sessions'])
        self.assertEqual(['inspect', 'review', 'control', 'edit', 'inspect', 'review'],
                         [p['role'] for p in self.calls[6:]])
        self.assertNotIn('eligible requests', json.dumps([self.calls[6], self.copies[6]]))
        self.assertNotIn('eligible requests', json.dumps(self.calls[7]))
        name = self.calls[7]['proposal']['findings_file']
        self.assertIn('eligible requests', self.copies[7][name])
        old, new = self.calls[9]['proposal']['returned']
        self.assertEqual(['open', 'fixed'], [a['status'] for a in old['addresses']])
        self.assertIn('eleven', self.copies[9][A])
        self.assertEqual('D8.2', new['id'])
        self.assertEqual(1, len(new['addresses']))
        self.assertEqual('F3', new['addresses'][0]['also_compared'][0]['id'])
        self.assertIn('limit', new['text'])
        info = out['batch_review']
        self.assertEqual([], info['open_findings'])
        self.assertEqual(2, len(out['findings']))
        first, second = info['finding_history']
        self.assertEqual([6, 10], [r['id'] for r in first['editors']])
        self.assertEqual([10], [r['id'] for r in second['editors']])
        self.assertEqual(['OPEN', 'FIXED'], [r['decision'] for r in first['addresses'][0]['reviews']])
        for card in (first, second):
            for a in card['addresses']:
                self.assertEqual('fixed', a['status'])
                self.assertEqual(12, a['reviews'][-1]['review_id'])
                self.assertEqual(out['proposal']['revision'], a['reviews'][-1]['revision'])
        self.assertEqual(2, out['proposal']['diff'].count('diff --git'))
        self.assertIn('patch', cli.download(out))
        self.assertEqual(out['proposal'], store.snapshot(self.project, 'demo', report=True)['proposal'])

    def test_one_missing_wrong_or_unproven_address_cannot_approve(self):
        keep = 'SDD KEEP R7.1 S5\nCurrent rule is valid.\n'
        fixed = 'SDD FIXED D4.1.F2 R7.1 S5\nA corrected.\n'
        unchanged = 'SDD DISMISS D4.1.F1 R7.1 S5\nB covers a different case.'
        for n, body in enumerate((
            '', fixed, unchanged, fixed * 2 + unchanged, fixed.replace('D4', 'D3') + unchanged,
            fixed + unchanged.replace('DISMISS', 'FIXED'), fixed + unchanged.replace('R7', 'R3'),
            fixed + unchanged.replace('DISMISS', 'OPEN'), fixed + unchanged.replace('R7.1', 'NONE'),
        )):
            key = 'bad' + str(n)
            with self.subTest(body=body):
                self.start(key, turns=8)
                out = self.run_group(*BEGIN, *PARTIAL,
                                     inspect('SDD RULE F1 F2 F3 S5\nPresent.'),
                                     approve(keep + body), key=key)
                self.assertEqual('invalid_coverage', out['batch_review']['gap']['reason'])
                self.assertEqual(2, len(out['batch_review']['open_findings']))
                self.assertNotIn('patch', cli.download(out))
        self.start(turns=8)
        out = self.run_group(*BEGIN, *PARTIAL, inspect('SDD RULE F1 F2 F3 S5\nPresent.'),
                             approve(keep + fixed + unchanged))
        self.assertTrue(out['review_passed'])
        self.assertEqual('dismissed', out['batch_review']['finding_history'][0]['addresses'][0]['status'])

    def test_removal_from_both_diffs_requires_check_of_actual_file(self):
        for key in ('missed', 'read'):
            self.skip[12] = ['recheck'] if key == 'missed' else []
            self.start(key, turns=12)
            out = self.run_group(
                *SINGLE, 'revert', ('restored', {B: self.originals[B], A: 'invalid'}),
                inspect('SDD RULE F1 S5\nReverted.\nSDD ISSUE F2 S5\nExample is wrong.'),
                revise('SDD KEEP R7.1 S5\nRestored.\nSDD FIX R7.2 S5\nRepair example.\n'
                       'SDD FIXED D4.1.F1 R7.1 S5\nBad restriction removed.'),
                'repair', ('repaired', {A: 'valid'}), PAIR,
                approve('SDD KEEP R11.1 S5\nExample is correct.\n'
                        'SDD FIXED D4.1.F1 NONE S5\nGuide checked directly, still restored.\n'
                        'SDD FIXED D8.1.F2 R11.1 S5\nExample now permits delegates.'), key=key)
            self.assertEqual([B], self.calls[-1]['proposal']['recheck_files'])
            self.assertEqual([A], out['proposal']['file_sets']['patch'])
            self.assertEqual(key == 'read', out['review_passed'])
            if key == 'missed':
                self.assertEqual('undelivered', out['batch_review']['gap']['reason'])
                self.assertNotIn('patch', cli.download(out))

    def test_missing_delivery_to_editor_or_reviewer_keeps_return_open(self):
        for n in (6, 8):
            key = 'missing' + str(n)
            self.skip = {n: ['returns']}
            self.start(key, turns=8)
            out = self.run_group('plan', ONE, RULE, revise('SDD FIX R3.1 S5\n' + 'large ' * 4000),
                                 'repair', ('done', {B: 'corrected'}), PAIR, FIXED, key=key)
            self.assertEqual(n, out['sessions'])
            self.assertEqual('undelivered', out['batch_review']['gap']['reason'])
            self.assertEqual('unobserved', out['execution']['attempts'][-1]['finding_delivery'])
            self.assertEqual(1, len(out['batch_review']['open_findings']))
            self.assertNotIn('patch', cli.download(out))

    def test_summary_redelivery_does_not_close_return_on_first_verdict(self):
        self.start(turns=9)
        out = self.run_group(*SINGLE, 'fix', ('correct', {B: 'valid'}), PAIR,
                             (FIXED, {}, 'no-attachments'), FIXED)
        self.assertTrue(out['review_passed'])
        self.assertEqual('correct', self.calls[-1]['candidate']['text'])
        self.assertIn('D4.1.F1', self.calls[-1]['preliminary'])
        self.assertTrue(out['execution']['attempts'][7]['undelivered_summary'])
        card, = out['batch_review']['finding_history']
        self.assertEqual([9], [r['review_id'] for r in card['addresses'][0]['reviews']])

    def test_ask_clarification_repeats_check_and_late_approval_cannot_win(self):
        self.start(turns=12)
        out = self.run_group(*SINGLE, 'fix', ('saved', {B: 'valid'}), PAIR,
                             'Which date applies?\nSDD ASK')
        self.assertEqual('question', out['status'])
        self.assertEqual([B], out['proposal']['since_review']['files'])
        self.assertEqual(1, len(out['batch_review']['open_findings']))
        args = (self.project, 'demo', 'answer', out['last_seq'], 'Use shipment date.')
        with self.assertRaises(ValueError):
            engine.send(*args, references=['outside.md'])
        engine.send(*args)
        self.assertTrue(engine.send(*args)['duplicate'])
        out = self.run_group('verify again', 'unchanged', PAIR, FIXED.replace('R7', 'R11'))
        self.assertTrue(out['review_passed'])
        self.assertEqual('all', self.calls[8]['proposal']['recheck']['scope'])
        self.assertEqual('valid', self.copies[8][B])
        self.assertEqual({'1': 11}, out['batch_review']['completed'])
        req, state = store.load(self.path)
        old = next(t for e in state['events'] for t in e.get('tasks', ()) if t['id'] == 8)
        stale = engine.receive(req, state, old, {'complete': True, 'text': KEEP}, self.path)
        self.assertTrue(stale['superseded'])
        self.assertIsNone(stale['action'])
        store.checkpoint(self.path, state, 'late')
        info = store.snapshot(self.project, 'demo', report=True)
        self.assertEqual(KEEP, info['late_results'][0]['text'])
        self.assertEqual(12, info['batch_review']['final_review'])
        self.assertEqual('ASK', handoff.page(self.project, 'demo', id=8)['action'])
        self.assertTrue(info['review_passed'])

    def test_late_return_during_new_message_is_history_only(self):
        def steer(number, cwd):
            if number == 4:
                seq = store.snapshot(self.project, 'demo')['last_seq']
                engine.send(self.project, 'demo', 'message', seq, 'Check the exception.')
        self.hook = steer
        self.start(turns=8)
        out = self.run_group(*SINGLE, 'new plan', 'no change', RULE, KEEP.replace('R3', 'R7'))
        self.assertTrue(out['review_passed'])
        self.assertEqual([], out['batch_review']['finding_history'])
        self.assertEqual([], out['findings'])
        reply = handoff.page(self.project, 'demo', id=4)
        self.assertTrue(reply['superseded'])
        self.assertEqual(RETURN, reply['text'])

    def test_write_without_confirmation_is_checked_and_never_repeated(self):
        def unobserved(number, cwd):
            if number == 6:
                (cwd / B).write_text('unconfirmed')
        self.hook = unobserved
        self.start(turns=10)
        out = self.run_group(*SINGLE, 'correct', 'edit called, now fixed')
        self.assertEqual('blocked', out['status'])
        self.assertEqual(6, out['sessions'])
        attempt = out['execution']['attempts'][-1]
        self.assertEqual([], attempt['edit_calls'])
        self.assertTrue(attempt['rejected_copy'])
        self.assertEqual([B], attempt['file_check']['unconfirmed'])
        self.assertEqual({B: 2}, out['proposal']['versions'])
        self.assertEqual(1, len(out['batch_review']['open_findings']))
        self.assertNotIn('patch', cli.download(out))

    def test_same_bytes_after_successful_call_and_plain_text_are_not_a_fix(self):
        for key, response in (('noop', ('done', ONE[1])), ('prose', 'edit(file_path) fixed')):
            self.start(key, turns=8)
            out = self.run_group(*SINGLE, 'fix', response, RULE, FIXED, key=key)
            self.assertEqual('invalid_coverage', out['batch_review']['gap']['reason'])
            self.assertEqual([], out['execution']['attempts'][5]['file_check']['changed'])
            self.assertEqual([], out['proposal']['since_review']['files'])
            self.assertEqual({B: 2}, out['proposal']['versions'])
            self.assertNotIn('patch', cli.download(out))

    def test_missing_change_is_tracked_even_without_an_initial_fragment(self):
        self.start(turns=8)
        out = self.run_group('plan', 'nothing to change',
                             inspect('SDD ISSUE NONE S5\nThe required guide is unchanged.'), RETURN,
                             'correct', ('updated', {B: 'owners and delegates'}), RULE,
                             FIXED.replace('D4.1.F1', 'D4.1.NONE'))
        self.assertTrue(out['review_passed'])
        card, = out['batch_review']['finding_history']
        self.assertIsNone(card['addresses'][0]['path'])
        self.assertEqual('fixed', card['addresses'][0]['status'])
        self.assertEqual({'S5': REF}, card['source_paths'])

    def test_continued_issue_does_not_hide_another_location_in_same_file(self):
        self.originals[B] = 'first\nunchanged\nlast\n'
        (self.project / B).write_bytes(self.originals[B].encode())
        self.start(turns=8)
        out = self.run_group('plan', ('draft', {B: 'owners only\nunchanged\nlast\n'}), RULE, RETURN,
                             'correct', ('expanded', {B: 'owners only\nunchanged\nowners only\n'}),
                             inspect('SDD ISSUE F1 F2 F3 S5\nBoth examples exclude delegates.'),
                             revise('SDD FIX R7.1 S5\nBoth occurrences need work.\n'
                                    'SDD OPEN D4.1.F1 R7.1 S5\nRestriction still present.'))
        self.assertFalse(out['review_passed'])
        self.assertEqual(['D4.1.F1', 'D8.1.F2'],
                         [a['address'] for a in out['batch_review']['open_findings']])
        original, extra = out['batch_review']['finding_history']
        self.assertEqual(3, len(original['addresses'][0]['reviews'][0]['locations']))
        self.assertEqual(B, extra['addresses'][0]['path'])
        self.assertEqual([3, 4], extra['addresses'][0]['after'])

    def test_interrupted_writer_requires_reconciliation_and_fresh_plan(self):
        def interrupt(number, cwd):
            if number == 6:
                raise KeyboardInterrupt
        self.hook = interrupt
        self.start(turns=10)
        with self.assertRaises(KeyboardInterrupt):
            self.run_group(*SINGLE, 'repair', ('not saved', {B: 'lost'}))
        info = store.snapshot(self.project, 'demo')
        self.assertEqual('interrupted', info['status'])
        command = (self.project, 'demo', 'resume', info['last_seq'])
        orphan = self.path / 'edit-6.json'
        save(orphan, {B: 'uncertain'})
        with self.assertRaisesRegex(ValueError, 'без квитанции'):
            engine.send(*command)
        orphan.unlink()
        source = self.project / REF
        source.write_text('changed')
        try:
            with self.assertRaisesRegex(ValueError, 'изменились'):
                engine.send(*command)
        finally:
            source.write_text(self.originals[REF])
        engine.send(*command)
        out = self.run_group('new plan', ('corrected', {B: 'valid'}), PAIR,
                             FIXED.replace('R7', 'R9'))
        self.assertTrue(out['review_passed'])
        self.assertEqual('control', self.calls[6]['role'])
        self.assertEqual(ONE[1][B], self.copies[6][B])
        self.assertIn('file_check', self.calls[6]['history'][-1])
        self.assertEqual('interrupted_edit', out['execution']['attempts'][5]['stop_reason'])
        self.assertEqual([2, 8], [r['id'] for r in out['execution']['edit_history'][B]])

    def test_source_and_rules_drift_invalidate_export_and_identify_recheck(self):
        self.start(turns=8)
        current = self.run_group(*SINGLE, 'fix', ('updated', {B: 'valid'}), PAIR, FIXED)
        self.assertTrue(current['review_passed'])
        for name in (REF, 'AGENTS.md', A):
            file = self.project / name
            file.write_text('changed')
            try:
                stale = store.snapshot(self.project, 'demo', report=True)
                self.assertEqual('stale', stale['status'])
                self.assertFalse(stale['review_passed'])
                self.assertEqual('recheck', stale['batch_review']['open_findings'][0]['status'])
                self.assertNotIn('patch', cli.download(stale))
                reason, = stale['proposal']['recheck']['reasons']
                self.assertEqual([name], reason['changes']['changed'])
            finally:
                file.write_bytes(self.originals[name].encode())
        self.assertTrue(store.snapshot(self.project, 'demo', report=True)['review_passed'])

    def test_verified_analysis_reports_changed_assumptions_without_grants(self):
        self.start('study')
        self.run_group('brief', ONE, RULE, KEEP, key='study')
        options = dict(goal='different', analysis_from='study', native_edit=[A], references=[])
        self.start(**options)
        result = self.run_group('brief', ('change A', {A: 'changed'}), inspect('SDD RULE F1 TASK\nA.'),
                                approve('SDD KEEP R3.1 TASK\nMeets the new goal.'))
        self.assertTrue(result['review_passed'])
        self.assertEqual('reviewed', self.start(**options)['status'])
        self.assertEqual([A], result['boundaries']['copy_edit_targets'])
        self.assertNotIn(B, self.copies[4])
        self.assertNotIn(REF, self.copies[4])
        self.assertNotIn('analysis', self.calls[6]['proposal'])
        self.assertNotIn('study', json.dumps(self.calls[6]))
        self.assertEqual(['goal', 'sources'], result['proposal']['recheck']['reasons'][0]['fields'])
        self.assertEqual('study', result['proposal']['analysis']['key'])
        self.assertEqual(4, result['proposal']['analysis']['review_id'])
        self.assertIn(REF, result['proposal']['analysis']['source_changes']['removed'])
        self.skip[1] = ['analysis']
        self.start('miss', **options)
        failed = self.run_group('brief', key='miss')
        self.assertEqual('undelivered', failed['batch_review']['gap']['reason'])
        self.assertNotIn('patch', cli.download(failed))
        engine.revise(self.project, 'new', source='study', feedback='Check wording.',
                      native_edit=[B], review_batches=True, turns=4)
        out = self.run_group('clarify', 'retain', RULE, KEEP, key='new')
        self.assertTrue(out['review_passed'])
        self.assertEqual('lead', out['feedback'][0]['source'])
        self.assertEqual([], out['findings'])
        self.assertEqual(['feedback'], out['proposal']['recheck']['reasons'][0]['fields'])

    def test_altered_return_delivery_or_confirmation_prevents_export_and_inheritance(self):
        self.start(turns=8)
        out = self.run_group(*SINGLE, 'repair', ('done', {B: 'valid'}), PAIR, FIXED)
        self.assertTrue(out['review_passed'])
        for index, field, value in (
            ('4', 'resolutions', []), ('4', 'review_versions', {}),
            ('2', 'edit_calls', []), ('6', 'input_hashes', {}), ('6', 'file_check', {}),
            ('6', 'finding_ids', []), ('6', 'finding_delivery', 'unobserved'),
            ('8', 'rechecks', []), ('8', 'read_returns', {}),
        ):
            req, state = store.load(self.path)
            state['receipts'][index][field] = value
            with self.subTest(index=index, field=field), self.assertRaises(ValueError):
                store.approved(state, path=self.path, req=req)
        store.checkpoint(self.path, state, 'corrupt')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)
        with self.assertRaises(ValueError):
            self.start('copy', from_proposal='demo')

    def test_schema_two_continues_and_reads_old_approval_without_reinterpretation(self):
        self.start(turns=8, guarded_tools=True)
        req, state = store.load(self.path)
        req['schema'] = 2
        state['binding'] = fingerprint(req)
        save(self.path / 'request.json', req)
        store.checkpoint(self.path, state, 'old')
        out = self.run_group(*SINGLE, 'correct', ('done', {B: 'fixed'}), PAIR,
                             approve('SDD KEEP R7.1 S5\nBoth sections match.'))
        self.assertTrue(out['review_passed'])
        before = [(self.path / name).read_bytes() for name in ('request.json', 'state.json')]
        self.assertEqual('reviewed', self.start(turns=8)['status'])
        self.assertTrue(store.snapshot(self.project, 'demo', report=True)['review_passed'])
        self.assertNotIn('finding_history', out['batch_review'])
        self.assertEqual(before, [(self.path / name).read_bytes()
                                  for name in ('request.json', 'state.json')])
