"""Exercise document-first review with disposable copies and simulated CLI events."""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_v2_native_edit
from test_v2 import DRAFT, OK
from test_v2_native_edit import REF, A, B
from v2 import cli, engine, mcp, store
from v2.handoff import handoff


class SourceReview(unittest.TestCase):
    fixture = test_v2_native_edit.NativeEdit
    mock = fixture.mock
    setUp = fixture.setUp
    tearDown = fixture.tearDown
    session = fixture.session
    start = fixture.start
    run_group = fixture.run_group

    def test_fetch_full_brief_or_summary_by_id_without_editor_replay(self):
        self.start(turns=4)
        plan_marker, answer_marker = 'brief-only-content', 'editor-only-content'
        brief, summary = plan_marker * 2400, answer_marker * 2400
        out = self.run_group(
            brief,
            (summary, {A: 'fixed'}),
            ('1 0\nSDD FETCH', {}, 'no-attachments'),
            (OK, {}, 'no-attachments'),
        )
        initial, fetched = self.calls[2:]
        self.assertEqual(['review'] * 2, [p['role'] for p in self.calls[2:]])
        for packet in (initial, fetched):
            self.assertEqual(out['proposal']['revision'], packet['candidate']['revision'])
            self.assertNotIn('requested', packet)
            self.assertFalse(packet['boundaries']['writes_authorized'])
        for marker in (plan_marker, answer_marker):
            self.assertNotIn(marker, json.dumps(initial))
        self.assertNotIn('text', initial['planner'])
        self.assertNotIn('text', initial['candidate'])
        self.assertEqual(brief, fetched['planner']['text'])
        self.assertEqual(summary, fetched['candidate']['text'])
        self.assertEqual('prompt', out['execution']['attempts'][3]['brief_delivery'])
        self.assertEqual('prompt', out['execution']['attempts'][3]['summary_delivery'])
        self.assertTrue(out['review_passed'])
        self.assertEqual(1, out['execution']['edit_sessions'])

    def test_missing_summary_retains_review_and_only_retries_its_delivery(self):
        self.start(turns=4)
        out = self.run_group(
            'brief',
            ('summary', {A: 'hello'}),
            ('independent\nSDD APPROVE', {}, 'no-attachments'),
            OK,
        )
        self.assertTrue(out['review_passed'])
        first, last = out['execution']['attempts'][-2:]
        self.assertTrue(first['undelivered_summary'])
        self.assertIsNone(first['action'])
        self.assertEqual('prompt', last['summary_delivery'])
        self.assertEqual(first['revision'], last['revision'])
        self.assertEqual('independent', self.calls[-1]['preliminary'])
        self.assertEqual('summary', self.calls[-1]['candidate']['text'])
        self.assertEqual('brief', self.calls[-1]['planner']['text'])

    def test_no_patch_without_delivery_or_on_exhaustion(self):
        self.start()
        out = self.run_group('brief', ('changed', {A: 'new'}), (OK, {}, 'no-attachments'))
        self.assertEqual('turns_exhausted', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertNotIn('patch', cli.download(out))

    def test_editor_pass_reverts_and_reviewer_return_are_not_lead_feedback(self):
        self.start(turns=6)
        out = self.run_group(
            'initial plan',
            ('old summary', {A: 'alter', B: 'retained'}),
            ('unsupported statement\nSDD REVISE', {}, 'no-attachments'),
            'second plan',
            ('new summary', {A: self.originals[A]}),
            OK,
        )
        self.assertEqual(6, out['sessions'])
        review = self.calls[-1]
        for text in ('initial plan', 'old summary', 'second plan', 'new summary'):
            self.assertNotIn(text, json.dumps(review))
        self.assertNotIn('feedback', review)
        rejection = out['findings'][0]
        self.assertEqual('review', rejection['source'])
        self.assertEqual(3, rejection['id'])
        self.assertEqual(2, rejection['target'])
        self.assertEqual(self.calls[2]['proposal']['revision'], rejection['revision'])
        self.assertEqual('demo', review['key'])
        self.assertIn('unsupported statement', json.dumps(self.calls[4]))
        files = review['proposal']['file_sets']
        self.assertEqual([A], files['this_pass'])
        self.assertEqual([B], files['patch'])
        self.assertEqual([B], files['earlier_passes'])
        self.assertEqual([A, B], files['editable'])
        self.assertEqual([REF], files['references'])
        self.assertEqual(['AGENTS.md', 'docs/GIGACODE.md'], files['rules'])
        self.assertEqual(files, out['proposal']['file_sets'])
        self.assertEqual([], review['proposal']['prior_approvals'])
        delta = out['proposal']['since_review']
        self.assertEqual('REVISE', delta['action'])
        self.assertEqual(rejection['revision'], delta['revision'])
        self.assertEqual([A], delta['files'])
        self.assertIn('-alter', delta['diff'])
        self.assertNotIn(A, out['proposal']['diff'])
        self.assertNotIn('diff', handoff(self.project, 'demo')['proposal']['since_review'])

    def test_previous_approval_and_feedback_have_distinct_origins(self):
        self.start()
        first = self.run_group('plan', ('private draft', {A: 'original', B: 'carry'}), OK)
        engine.revise(
            self.project, 'again', source='demo', feedback='remark', native_edit=[A], turns=3
        )
        out = self.run_group('plan', ('revised', {A: 'change'}), OK, key='again')
        review = self.calls[-1]
        previous = first['proposal']['revision']
        self.assertEqual(out['feedback'], review['feedback'])
        self.assertEqual('lead', review['feedback'][0]['source'])
        self.assertEqual('again', review['feedback'][0]['key'])
        self.assertEqual(
            [{'key': 'demo', 'target': 2, 'revision': previous}], review['feedback'][0]['about']
        )
        self.assertEqual([], out['findings'])
        self.assertNotIn('private draft', json.dumps(review))
        self.assertNotIn('verified', json.dumps(review))
        self.assertEqual(
            [
                {
                    'key': 'demo',
                    'action': 'APPROVE',
                    'review_id': 3,
                    'target': 2,
                    'revision': previous,
                }
            ],
            review['proposal']['prior_approvals'],
        )
        files = review['proposal']['file_sets']
        self.assertEqual([B], files['inherited'])
        self.assertEqual([A], files['this_pass'])
        self.assertEqual([A], files['editable'])
        self.assertEqual(sorted([A, B]), files['patch'])
        self.assertEqual('APPROVE', out['proposal']['since_review']['action'])
        self.assertEqual([A], out['proposal']['since_review']['files'])

    def test_pass_without_edits_does_not_claim_last_batch(self):
        self.start(turns=6)
        out = self.run_group(
            'plan',
            ('draft', {B: 'earlier'}),
            'fix explanation\nSDD REVISE',
            'plan again',
            'explanation',
            OK,
        )
        files = out['proposal']['file_sets']
        self.assertEqual([], files['this_pass'])
        self.assertEqual([B], files['earlier_passes'])
        self.assertEqual([], out['proposal']['since_review']['files'])

    def analysis(self, *, approval=OK):
        engine.start(
            self.project,
            'study',
            goal='private goal',
            criteria=['private criterion'],
            native=True,
            allow_agent=True,
            references=[A, REF, 'outside.md'],
            facts=['private fact'],
            restrictions=['private restriction'],
            turns=2,
        )
        return self.run_group('open question\nSDD EDIT', approval, key='study')

    def test_analysis_preserves_caveats_and_detects_source_changes_without_grants(self):
        study = self.analysis(approval='unresolved exception\nSDD APPROVE')
        folder = store.folder(self.project, 'study')
        preserved = {p: p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        (self.project / REF).write_text('revised')
        self.originals[REF] = 'revised'
        self.start(analysis_from='study', turns=3)
        out = self.run_group('plan', ('summary', {A: 'change'}), OK)
        lead, edit, reviewer = self.calls[-3:]
        for p in (lead, edit, reviewer):
            self.assertEqual([A, B], p['boundaries']['copy_edit_targets'])
            self.assertNotIn('outside.md', p['read_paths'])
            self.assertFalse(p['boundaries']['temporary_agent'])
            self.assertFalse(p['boundaries']['project_writes_authorized'])
            for field in ('goal', 'criterion', 'fact', 'restriction'):
                self.assertNotIn('private ' + field, json.dumps(p))
            material = p['proposal']['analysis']
            self.assertEqual('study', material['key'])
            self.assertEqual(study['source_snapshot'], material['revision'])
            self.assertEqual(1, material['answer_id'])
            self.assertEqual(2, material['review_id'])
            self.assertNotIn('action', material)
            self.assertEqual([B], material['source_changes']['added'])
            self.assertEqual(['outside.md'], material['source_changes']['removed'])
        for p in (lead, edit):
            material = p['proposal']['analysis']
            self.assertEqual(study['answer'], material['answer'])
            self.assertEqual(study['review'], material['review'])
            self.assertEqual([REF], material['source_changes']['changed'])
        material = reviewer['proposal']['analysis']
        self.assertEqual([A, REF], material['source_changes']['changed'])
        self.assertNotIn('open question', json.dumps(reviewer))
        self.assertNotIn('unresolved exception', json.dumps(reviewer))
        for kind in ('answer', 'review'):
            self.assertEqual(study[kind], self.copies[-1][material[kind + '_file']])
            self.assertNotIn(kind, out['proposal']['analysis'])
        self.assertNotIn('open question', json.dumps(out))
        self.assertNotIn('outside.md', out['proposal']['sources'])
        self.assertNotIn('unresolved exception', out['proposal']['diff'])
        self.assertTrue(out['review_passed'])
        self.assertEqual('reviewed', self.start(analysis_from='study', turns=3)['status'])
        with self.assertRaises(ValueError):
            self.start()
        for path, data in preserved.items():
            self.assertEqual(data, path.read_bytes())

    def test_analysis_is_optional_and_separate_from_paths_and_seed_text(self):
        self.analysis()
        self.start()
        self.run_group('plan', ('first', {A: 'carry'}), OK)
        self.start(
            'based',
            native_edit=[B],
            references=[],
            references_from='study',
            from_proposal='demo',
            analysis_from='study',
        )
        result = self.run_group('plan', ('second', {B: 'new'}), OK, key='based')
        self.assertEqual('carry', self.copies[-2][A])
        self.assertIn('outside.md', self.copies[-2])
        self.assertEqual([B], self.calls[-2]['boundaries']['copy_edit_targets'])
        self.assertEqual([A], result['proposal']['file_sets']['inherited'])
        self.assertEqual('study', result['proposal']['analysis']['key'])
        self.assertEqual('demo', result['seed_proposal']['key'])
        engine.revise(
            self.project,
            'more',
            source='based',
            feedback='check',
            native_edit=[B],
            analysis_from='study',
        )
        again = self.run_group('plan', 'no changes', OK, key='more')
        self.assertEqual('study', again['proposal']['analysis']['key'])
        self.assertEqual(1, again['execution']['edit_sessions'])

    def test_analysis_requires_checked_current_project_and_separate_session(self):
        self.analysis()
        with self.assertRaises((OSError, ValueError)):
            engine.start(
                self.home,
                'other',
                goal='x',
                criteria=['y'],
                native_edit=[A],
                analysis_from='study',
            )
        with self.assertRaises(ValueError):
            engine.start(self.project, 'noedit', goal='x', criteria=['y'], analysis_from='study')
        with self.assertRaises(ValueError):
            self.start(analysis_from='demo')
        with self.assertRaises(ValueError):
            mcp.call(self.project, 'v2_run', {'analysis_from': 'study'})
        self.serial = 0
        self.start(analysis_from='study')
        result = self.run_group('repeated', 'repeated again', 'start again')
        self.assertTrue(result['execution']['attempts'][0]['reused'])
        self.assertFalse(result['review_passed'])
        self.assertNotIn('patch', cli.download(result))
        directory = store.folder(self.project, 'study')
        (directory / 'turn-2/prompt.txt').write_text('tampered')
        with self.assertRaises(ValueError):
            self.start('tampered', analysis_from='study')

    def test_reject_incomplete_or_tampered_donor(self):
        self.analysis(approval='clarify\nSDD ASK')
        with self.assertRaises(ValueError):
            self.start('bad', analysis_from='study')
        self.start()
        self.run_group('plan', ('answer', {A: 'revision'}), OK)
        (self.path / 'edit-2.json').write_text('{}')
        with self.assertRaises(ValueError):
            self.start('bad2', analysis_from='demo')

    def test_unversioned_analysis_marks_unknown_source_basis(self):
        engine.start(self.project, 'legacy', goal='x', criteria=['y'], turns=2)
        self.run_group(DRAFT, OK, key='legacy')
        self.start(analysis_from='legacy')
        out = self.run_group('brief', ('edited', {A: 'postimage'}), OK)
        material = out['proposal']['analysis']
        self.assertIsNone(material['revision'])
        self.assertIsNone(material['source_changes'])

    def test_cli_accepts_explicit_analysis_for_native_edit_run_and_revise(self):
        self.mock(Path, 'cwd', return_value=self.project)
        self.mock(cli, 'output')
        for cmd, flags in (
            ('run', ['--goal', 'goal', '--criterion', 'criterion']),
            ('revise', ['--from', 'earlier', '--feedback', 'comment']),
        ):
            launch = Mock()
            with patch.dict(cli.LAUNCH, {cmd: launch}):
                cli.main([cmd, 'demo', '--native-edit', A, '--analysis-from', 'study', *flags])
            self.assertEqual('study', launch.call_args.kwargs['analysis_from'])
