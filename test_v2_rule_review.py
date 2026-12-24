"""Synthetic native sessions for rule coverage, joint checks and independent review."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from controller import save
from test_native_agents import lines
import test_v2_review_batches as fixture
from test_v2_native_edit import A, B, REF
from v2 import cli, engine, handoff, model_notes, store
from v2.protocol import fingerprint


def inspect(body):
    return body + '\nSDD INSPECTED'


def approve(body):
    return body + '\nSDD APPROVE'


def revise(body):
    return body + '\nSDD REVISE'


ONE = ('draft', {B: 'Return items within ten days.'})
RESTRICTED = ('draft', {B: 'Return items within ten days. Only the owner can request a return.'})
RULE = inspect('SDD RULE F1 S5\nThe limit is ten days per section one.')
ISSUE = inspect('SDD ISSUE F1 F2 S5\nBoth places omit the same exception.')
KEEP = approve('SDD KEEP R3.1 S5\nSection one specifies the same period.')
PAIR = inspect('SDD RULE F1 F2 S5\nBoth places describe the same period.')
DECISIONS = (
    'SDD KEEP R3.1 S5\nThe exception in section two applies to a different item.\n'
    'SDD KEEP R4.1 S5\nThe example follows section one.\n'
    'SDD KEEP R5.1 S5\nBoth documents refer to the same condition.'
)


class Rules(unittest.TestCase):
    mock = fixture.Batches.mock
    start = fixture.Batches.start
    run_group = fixture.Batches.run_group
    tearDown = fixture.Batches.tearDown

    def setUp(self):
        fixture.Batches.setUp(self)
        self.version = '1.2'
        self.originals[REF] = '1. The limit is ten days.\n2. An authorized delegate can also apply.'
        (self.project / REF).write_bytes(self.originals[REF].encode())

    def session(self, command, cwd, prompt, path, **kw):
        reply = fixture.Batches.session(self, command, cwd, prompt, path, **kw)
        log = path / 'stdout.jsonl'
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        rows[0]['qwen_code_version'] = self.version
        if 'absent' in self.skip.get(int(path.name.split('-')[-1]), ()):
            rows[0].pop('model', None)
        if 'brief' in self.skip.get(int(path.name.split('-')[-1]), ()):
            rows = [row for row in rows if not any(
                part.get('id') == 'brief_file' or part.get('tool_use_id') == 'brief_file'
                for part in row.get('message', {}).get('content', [])
            )]
        log.write_text(lines(rows))
        return reply

    def test_one_fragment_two_consequences_only_one_requires_rework(self):
        self.start()
        first = inspect(
            'SDD RULE F1 S5\nThe ten-day period follows section one.\n'
            'SDD ISSUE F1 S5\nThe owner-only restriction excludes delegates allowed in section two.'
        )
        final = revise(
            'SDD KEEP R3.1 S5\nThe period matches section one.\n'
            'SDD FIX R3.2 S5\nRemove only the restriction in the guide. Delegates would be denied.'
        )
        out = self.run_group('unique author plan', RESTRICTED, first, final)
        self.assertFalse(out['review_passed'])
        self.assertEqual('REVISE', out['findings'][0]['action'])
        info = out['batch_review']
        self.assertEqual(['RULE', 'ISSUE'], [r['kind'] for r in info['checks']])
        self.assertEqual([['F1'], ['F1']], [r['fragments'] for r in info['checks']])
        self.assertEqual([['R3.1'], ['R3.2']],
                         [r['checks'] for r in info['decisions'][0]['resolutions']])
        self.assertEqual(1, info['issue_count'])
        self.assertEqual(REF, info['plan']['source_ids']['S5'])
        self.assertNotIn('unique author plan', json.dumps([self.copies[2], self.calls[2]]))
        self.assertNotIn('owner-only', json.dumps(self.calls[-1]))
        name = self.calls[-1]['proposal']['inspections_file']
        self.assertIn('owner-only', self.copies[-1][name])
        self.assertNotIn('checks', handoff.handoff(self.project, 'demo')['batch_review'])
        self.assertNotIn('patch', cli.download(out))

    def test_one_issue_across_documents_and_editorial_misclassification(self):
        self.start()
        first = inspect(
            'SDD EDITORIAL F1 S5\nOnly typography changed.\n'
            'SDD ISSUE F1 F2 S5\nBoth examples exclude the delegate.'
        )
        out = self.run_group('plan', ('draft', {A: 'Only owners', B: 'Only owners'}), first, revise(
            'SDD FIX R3.1 R3.2 S5\nThe supposed style edit excludes delegates. Correct both documents.'
        ))
        self.assertFalse(out['review_passed'])
        self.assertEqual(4, out['sessions'])
        info = out['batch_review']
        self.assertEqual('EDITORIAL', info['checks'][0]['kind'])
        self.assertEqual(['F1', 'F2'], info['checks'][1]['fragments'])
        self.assertEqual([], info['links'])
        self.assertEqual(1, len(out['findings']))
        self.assertEqual('FIX', info['decisions'][0]['resolutions'][0]['decision'])
        self.assertIn('EDITORIAL', self.guides[-1])

    def test_cross_portion_links_get_one_blind_joint_check_and_reasoned_disagreement(self):
        self.start(turns=6, role_model=['inspect=Analyst', 'review=Reviewer'])
        other = inspect('SDD RULE F2 F1 S5\nTwo sources agree on the rule.')
        out = self.run_group('secret plan', ('secret summary', fixture.TWO), ISSUE, other,
                             PAIR, approve(DECISIONS))
        self.assertTrue(out['review_passed'])
        self.assertEqual(['control', 'edit', 'inspect', 'inspect', 'inspect', 'review'],
                         [p['role'] for p in self.calls])
        self.assertEqual(['Analyst'] * 3 + ['Reviewer'], [c[-1] for c in self.commands[2:]])
        self.assertEqual(6, len(set(self.roots)))
        info = out['batch_review']
        self.assertEqual(3, info['joint_batch'])
        self.assertEqual([['F1', 'F2']], info['links'])
        self.assertEqual({'1': 3, '2': 4, '3': 5}, info['completed'])
        check = self.calls[4]['proposal']
        self.assertEqual(info['links'], check['links'])
        self.assertEqual([3, 4, 5], out['execution']['attempts'][-1]['inspections'])
        self.assertEqual(['F1', 'F2'], [json.loads(s)['id'] for s in
                                      self.copies[4][check['excerpts_file']].splitlines()])
        for private in ('secret plan', 'secret summary', 'omit the same exception', 'Two sources agree'):
            self.assertNotIn(private, json.dumps([self.calls[4], self.copies[4]]))
        self.assertEqual(1, info['issue_count'])
        self.assertEqual('KEEP', info['decisions'][0]['resolutions'][0]['decision'])
        self.assertTrue(Path(cli.download(out)['patch']).is_file())

    def test_cross_portion_check_cannot_be_split_into_unrelated_conclusions(self):
        self.start(turns=6)
        out = self.run_group('plan', ('draft', fixture.TWO), ISSUE,
                             inspect('SDD RULE F2 S5\nReviewed example.'),
                             inspect('SDD RULE F1 S5\nFirst.\nSDD RULE F2 S5\nSecond.'))
        self.assertEqual('blocked', out['status'])
        info = out['batch_review']
        self.assertEqual('invalid_coverage', info['gap']['reason'])
        self.assertEqual([3], info['pending'])
        self.assertEqual({'1': 3, '2': 4}, info['completed'])
        self.assertNotIn('diff', out['proposal'])

    def test_new_link_reserves_joint_call_and_final_review(self):
        self.start(turns=5)
        out = self.run_group('plan', ('draft', fixture.TWO), ISSUE)
        self.assertEqual('turns_exhausted', out['status'])
        self.assertEqual([2, 3], out['batch_review']['pending'])
        self.assertEqual(3, out['batch_review']['gap']['required'])
        self.assertEqual(3, out['sessions'])
        self.assertNotIn('patch', cli.download(out))

    def test_joint_retry_retains_exact_links_and_preserves_primary_checks(self):
        self.start(turns=7)
        out = self.run_group('plan', ('draft', fixture.TWO), ISSUE,
                             inspect('SDD RULE F2 S5\nPeriod in second document.'),
                             fixture.LIMIT, PAIR, approve(DECISIONS.replace('R5.1', 'R6.1')))
        self.assertTrue(out['review_passed'])
        attempts = out['execution']['attempts']
        self.assertEqual(5, attempts[5]['retry_of'])
        self.assertEqual(attempts[4]['links'], attempts[5]['links'])
        self.assertEqual([3, 4, 6], attempts[-1]['inspections'])

    def test_missing_fragment_unknown_references_and_empty_arguments_are_gaps(self):
        for n, body in enumerate((
            'SDD RULE F1 S5\nOnly one.',
            'SDD ISSUE F1 F2 F9 S5\nUnknown fragment.',
            'SDD ISSUE F1 F2 S9\nUnknown document.',
            'SDD RULE F1 F2\nMissing source.',
            'SDD RULE F1 F1 F2 S5\nDuplicate.',
            'SDD EDITORIAL F1 F2 S5',
            'Just a general statement.',
        )):
            key = 'case' + str(n)
            with self.subTest(body=body):
                self.start(key)
                out = self.run_group('plan', ('draft', {A: 'one', B: 'new'}), inspect(body), key=key)
                self.assertEqual('blocked', out['status'])
                self.assertEqual('invalid_coverage', out['batch_review']['gap']['reason'])
                self.assertEqual([1], out['batch_review']['pending'])
                self.assertEqual(3, out['sessions'])
                self.assertTrue(out['execution']['attempts'][-1]['complete'])
                self.assertNotIn('patch', cli.download(out))

    def test_unresolved_or_contradictory_review_never_releases_patch(self):
        for n, body in enumerate((
            'Everything looks good.',
            'SDD KEEP R3.1 S5\nMissed the concern.',
            'SDD KEEP R3.1 R3.2 S5\nNo separate reason to reject the concern.',
            'SDD KEEP R3.1 S5\nA.\nSDD KEEP R3.2 S5\nB.\nSDD KEEP R3.2 S5\nC.',
            'SDD KEEP R3.1 S5\nA.\nSDD FIX R3.2 S5\nB.',
            'SDD KEEP R3.1 S5\nA.\nSDD KEEP R3.2 S99\nB.',
            'SDD KEEP R3.1 S5\nA.\nSDD KEEP R4.2 S5\nB.',
            'SDD KEEP R3.1 S5\nA.\nSDD KEEP R3.2 S5',
        )):
            key = 'case' + str(n)
            with self.subTest(body=body):
                self.start(key)
                out = self.run_group('plan', ONE, inspect(
                    'SDD RULE F1 S5\nA.\nSDD ISSUE F1 S5\nB.'
                ), approve(body), key=key)
                self.assertFalse(out['review_passed'])
                self.assertEqual('invalid_coverage', out['batch_review']['gap']['reason'])
                self.assertIsNone(out['batch_review']['final_review'])
                self.assertNotIn('diff', out['proposal'])

    def test_old_resolution_cannot_approve_changed_draft(self):
        self.start(turns=8)
        out = self.run_group('plan', ONE, RULE, revise('SDD FIX R3.1 S5\nRule missing.'),
                             'update guide', ('corrected', {B: 'changed again'}), PAIR, KEEP)
        self.assertFalse(out['review_passed'])
        self.assertEqual('invalid_coverage', out['batch_review']['gap']['reason'])
        self.assertEqual(['R7.1'], [r['id'] for r in out['batch_review']['checks']])
        self.assertIn('Rule missing.', out['findings'][0]['text'])
        self.assertNotIn('Rule missing.', json.dumps([self.calls[6], self.copies[6]]))

    def test_review_after_rework_links_both_differences_to_new_conclusion(self):
        self.start(turns=8)
        out = self.run_group(
            'plan', RESTRICTED, RULE, revise('SDD FIX R3.1 S5\nRestore delegate access.'),
            'fix', ('updated', {B: 'Owners and delegates may return items within ten days.'}),
            PAIR, approve('SDD KEEP R7.1 S5\nThe exception in section two is restored.\n'
                          'SDD FIXED D4.1.F1 R7.1 S5\nThe guide now permits delegates.'),
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual('REVISE', out['findings'][0]['action'])
        self.assertEqual(['F1'], self.calls[4]['history'][-1]['resolutions'][0]['fragments'])
        info = out['batch_review']
        self.assertEqual([['patch'], ['since_review']], [f['basis'] for f in info['plan']['fragments']])
        self.assertEqual(['F1', 'F2'], info['decisions'][0]['resolutions'][0]['fragments'])
        self.assertEqual(['R7.1'], info['decisions'][0]['resolutions'][0]['checks'])
        self.assertEqual(8, info['final_review'])

    def test_missing_brief_alone_does_not_mislabel_summary(self):
        self.start(turns=5)
        self.skip[4] = ['brief']
        out = self.run_group('plan', ONE, RULE, KEEP, KEEP)
        self.assertTrue(out['review_passed'])
        attempt = out['execution']['attempts'][3]
        self.assertTrue(attempt['undelivered_brief'])
        self.assertNotIn('undelivered_summary', attempt)
        self.assertEqual('file', attempt['summary_delivery'])
        self.assertEqual('plan', self.calls[4]['planner']['text'])
        self.assertEqual('draft', self.calls[4]['candidate']['text'])
        self.assertEqual([3], out['execution']['attempts'][4]['inspections'])

    def test_missing_delivery_cannot_be_converted_into_approval(self):
        self.start()
        self.skip[4] = ['inspections']
        out = self.run_group('plan', ONE, RULE, KEEP)
        self.assertEqual('undelivered', out['batch_review']['gap']['reason'])
        self.assertNotIn('patch', cli.download(out))
        self.start('again', turns=5)
        self.skip.clear()
        out = self.run_group('plan', ONE, RULE, (KEEP, {}, 'no-attachments'),
                             approve('No links.'), key='again')
        self.assertTrue(out['execution']['attempts'][3]['undelivered_summary'])
        self.assertEqual('invalid_coverage', out['batch_review']['gap']['reason'])
        self.assertFalse(out['review_passed'])

    def test_recheck_coverage_at_export_and_inheritance(self):
        self.start()
        self.run_group('plan', ONE, RULE, KEEP)
        _, state = store.load(self.path)
        state['receipts']['4']['resolutions'] = []
        store.checkpoint(self.path, state, 'corrupt')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)
        with self.assertRaises(ValueError):
            self.start('other', from_proposal='demo')

    def test_previous_batch_protocol_resumes_without_rewriting_request(self):
        self.start(guarded_tools=True)
        req, state = store.load(self.path)
        req['schema'] = 1
        state['binding'] = fingerprint(req)
        save(self.path / 'request.json', req)
        store.checkpoint(self.path, state, 'previous')
        raw = (self.path / 'request.json').read_bytes()
        self.start()
        out = self.run_group('plan', ONE, fixture.CHECK, fixture.OK)
        self.assertTrue(out['review_passed'])
        self.assertNotIn('checks', out['batch_review'])
        self.assertNotIn('source_ids', self.calls[2]['proposal'])
        self.assertEqual(raw, (self.path / 'request.json').read_bytes())
        self.start('current')
        self.assertEqual(4, store.load(store.folder(self.project, 'current'))[0]['schema'])

    def test_changed_model_at_joint_review_or_disappeared_model_block(self):
        self.start(turns=7, role_model=['inspect=Expected'])
        self.skip[5] = ['model']
        out = self.run_group('plan', ('draft', fixture.TWO), ISSUE,
                             inspect('SDD RULE F2 S5\nTwo.'), PAIR)
        self.assertEqual('model', out['batch_review']['gap']['reason'])
        self.assertEqual([3], out['batch_review']['pending'])
        self.assertNotIn('patch', cli.download(out))
        self.start('absent', turns=6, role_model=['review=Removed'])
        self.skip[4] = ['absent']
        out = self.run_group('plan', ONE, RULE, KEEP, key='absent')
        self.assertEqual('blocked', out['status'])
        self.assertEqual('unconfirmed', out['execution']['attempts'][-1]['model_identity'])
        self.assertEqual(4, out['sessions'])

    def test_client_change_and_lead_notes_never_select_or_exclude_a_model(self):
        self.start(role_model=['inspect=NewModel'])
        original = self.run_group('plan', ONE, RULE, KEEP)
        model_notes.add(self.project, 'demo', id=3, text='prefer another model for this case')
        self.version = '2.0'
        self.start('second', role_model=['inspect=NewModel'])
        out = self.run_group('plan', ONE, RULE, KEEP, key='second')
        self.assertTrue(out['review_passed'])
        self.assertEqual('NewModel', self.commands[-2][-1])
        self.assertNotIn('prefer another model', json.dumps([self.calls, self.copies]))
        self.assertEqual(original['execution'], store.snapshot(self.project, 'demo', report=True)['execution'])
        with patch.object(Path, 'cwd', return_value=self.project), patch.object(cli, 'output') as output:
            cli.main(['models', '--role', 'inspect', '--model', 'NewModel',
                      '--model', 'Unseen', '--client-version', '2.0'])
        result = output.call_args.args[0]
        self.assertFalse(result['catalog']['availability_checked'])
        self.assertEqual('no_observations', result['observations']['Unseen']['status'])
        self.assertEqual(['1.2', '2.0'], result['observations']['NewModel']['client_versions'])
        rows = result['candidates']['NewModel']
        self.assertEqual([True, False], [r['client_matches'] for r in rows])
        self.assertTrue(rows[-1]['notes'][0]['at_utc'])
        self.assertTrue(rows[0]['observed_utc'])
        self.assertEqual('rules', rows[0]['review_mode'])
        self.assertEqual({'R3.1': 'KEEP'}, rows[0]['reviews'][0]['decisions'])
