"""Several verified v2 proposals in one isolated revision, with the streaming CLI double."""

import json
import os
import unittest
from unittest.mock import patch

import test_v2_revisions
from lead_mcp import Server
from test_v2 import DRAFT, OK
from test_v2_proposals import edit
from v2 import cli, engine, store
from v2.handoff import note

SKIP = 'keep this version\nSDD SKIP'


class Combinations(unittest.TestCase):
    mock = test_v2_revisions.Revisions.mock
    session = test_v2_revisions.Revisions.session
    run_group = test_v2_revisions.Revisions.run_group

    def setUp(self):
        test_v2_revisions.Revisions.setUp(self)
        for name, content in [('a.md', 'One'), ('b.md', 'Two'), ('ref.md', 'Source')]:
            (self.project / name).write_text(content, encoding='utf-8')
        (self.project / 'GIGACODE.md').write_bytes(b'rules')

    def start(self, key, target, refs=(), **kw):
        engine.start(
            self.project,
            key,
            goal=key + ' goal',
            criteria=[key + ' criterion'],
            propose=[target],
            references=refs,
            **kw,
        )

    def ready(self, key, target, before, after, refs=(), **kw):
        self.start(key, target, refs, **kw)
        out = self.run_group(key, '1 work\nSDD EDIT', edit(before, after), DRAFT, OK)
        self.assertTrue(out['review_passed'])
        return out

    def combine(self, key='both', sources=('first', 'second'), feedback='compare', **kw):
        return engine.combine(self.project, key, sources=sources, feedback=feedback, **kw)

    def test_shared_reference_cumulative_patch_exact_review_and_repeat(self):
        first = self.ready(
            'first',
            'a.md',
            'One',
            'Uno',
            ['ref.md'],
            restrictions=['A'],
            review='check A',
            facts=['fact A'],
        )
        second = self.ready(
            'second',
            'b.md',
            'Two',
            'Dos',
            ['a.md', 'ref.md'],
            restrictions=['B'],
            review='check B',
            facts=['fact B'],
        )
        note(self.project, 'first', revision=0, after=first['last_seq'], text='private note')

        def inputs():
            return {
                p: p.read_bytes()
                for root in [
                    self.project,
                    store.folder(self.project, 'first'),
                    store.folder(self.project, 'second'),
                ]
                for p in root.rglob('*')
                if p.is_file()
            }

        before = inputs()
        self.assertEqual('queued', self.combine()['status'])
        self.assertFalse(store.snapshot(self.project, 'both', report=True)['review_passed'])
        result = self.run_group(
            'both', '1 polish\nSDD EDIT', edit('Uno', 'Un'), DRAFT, (OK, 'read_diff', 'independent')
        )
        self.assertTrue(result['review_passed'])
        self.assertEqual(before, inputs())
        self.assertEqual('reviewed', self.combine()['status'])
        self.assertEqual(3, self.launch.call_count)
        with self.assertRaises(ValueError):
            self.combine(feedback='another goal')
        with self.assertRaises(ValueError):
            self.combine(sources=['second', 'first'])
        parts = result['combined_from']
        for origin, source in zip(parts, (first, second)):
            self.assertEqual(source['proposal']['revision'], origin['revision'])
            self.assertEqual([], origin['changed_sources'])
            self.assertEqual([], origin['conflicting_targets'])
            self.assertEqual(4, origin['review_id'])
            self.assertEqual(3, origin['answer_id'])
        self.assertEqual(['a.md'], parts[1]['dependent_references'])
        self.assertEqual(
            {'targets': ['a.md', 'b.md'], 'references': ['ref.md']},
            result['boundaries']['proposal'],
        )
        self.assertFalse(result['boundaries']['writes_authorized'])
        self.assertEqual(['A', 'B'], result['boundaries']['restrictions'])
        self.assertEqual(['fact A', 'fact B'], result['boundaries']['facts'])
        self.assertEqual(['b.md'], result['proposal']['inherited'])
        self.assertEqual(parts[1]['proposed']['b.md'], result['proposal']['changes'][1]['after'])
        self.assertIn('-One', result['proposal']['diff'])
        self.assertIn('+Un\n', result['proposal']['diff'])
        self.assertIn('+Dos', result['proposal']['diff'])
        self.assertNotIn('Uno', result['proposal']['diff'])
        initial, editor, _, reviewer = self.calls
        self.assertIn('check A', reviewer['review'])
        self.assertIn('check B', reviewer['review'])
        self.assertIn('first criterion', str(editor['criteria']))
        self.assertIn('second criterion', str(editor['criteria']))
        self.assertNotIn('private note', json.dumps(self.calls))
        self.assertNotIn('previous_answer', reviewer)
        self.assertEqual(parts, initial['combined_from'])
        self.assertEqual([], initial['proposal']['since_review']['files'])
        self.assertEqual(['a.md', 'b.md'], initial['proposal']['inherited'])
        self.assertNotIn('b.md', editor['proposal']['diff'])
        self.assertEqual(b'Uno', self.trees[1][1]['a.md'])
        delta = reviewer['proposal']['since_review']
        self.assertEqual('combined_start', delta['basis'])
        self.assertEqual(['a.md'], delta['files'])
        self.assertIn(b'-Uno', self.trees[4][1][delta['diff_file']])
        self.assertEqual(result['proposal']['revision'], reviewer['candidate']['revision'])
        self.assertTrue(result['execution']['attempts'][-1]['diff_read_observed'])
        with patch.object(cli.Path, 'home', return_value=self.home):
            report = cli.download(result)
        self.assertEqual(
            result['proposal']['diff'].encode(), cli.Path(report['patch']).read_bytes()
        )
        engine.revise(self.project, 'again', source='both', feedback='update')
        again = self.run_group('again', '2 check\nSDD EDIT', SKIP, DRAFT, OK)
        self.assertTrue(again['review_passed'])
        self.assertEqual(parts, again['combined_from'])
        self.assertEqual('both', self.calls[0]['proposal']['since_review']['key'])
        self.assertEqual(result['proposal']['diff'], again['proposal']['diff'])

    def test_divergent_edits_pending_until_decision_and_no_reuse(self):
        self.ready('first', 'a.md', 'One', 'Left')
        self.ready('second', 'a.md', 'One', 'Right')
        self.ready('third', 'b.md', 'Two', 'Done')
        self.combine(sources=['first', 'second', 'third'])
        out = self.run_group(
            'both',
            '2 inspect\nSDD EDIT',
            SKIP,
            DRAFT,
            '1 combine\nSDD EDIT',
            edit('One', 'Both'),
            DRAFT,
            (OK, 'ok', 'second-4'),
            DRAFT,
            OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual(['a.md'], self.calls[0]['proposal']['pending'])
        self.assertEqual(b'One', self.trees[1][1]['a.md'])
        self.assertEqual(b'Done', self.trees[1][1]['b.md'])
        self.assertIn('+Left', self.calls[0]['conflicting_edits']['first']['a.md'])
        self.assertIn('+Right', self.calls[0]['conflicting_edits']['second']['a.md'])
        self.assertIn('recovery', self.calls[3]['history'][-1])
        self.assertIn('+Both', out['proposal']['diff'])
        self.assertTrue(out['execution']['attempts'][6]['reused'])
        self.assertEqual([], out['pending_edits'])

    def test_identical_outputs_shared_ancestor_and_distinct_archives(self):
        self.start('original', 'a.md')
        self.run_group(
            'original',
            '1 work\nSDD EDIT',
            edit('One', 'Result'),
            DRAFT,
            'concern\nSDD REVISE',
            DRAFT,
            OK,
        )
        for key in ('first', 'second'):
            engine.revise(self.project, key, source='original', feedback=key + ' change')
            self.run_group(key, '1 check\nSDD EDIT', SKIP, key + ' answer\nSDD DRAFT', OK)
        self.combine()
        out = self.run_group(
            'both',
            'prior 9 0\nSDD FETCH',
            'prior 13 0\nSDD FETCH',
            '1 check\nSDD EDIT',
            SKIP,
            DRAFT,
            OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual(14, len(self.calls[0]['archive_index']))
        self.assertEqual('first answer', self.calls[1]['requested']['text'])
        self.assertEqual('second answer', self.calls[2]['requested']['text'])
        self.assertEqual(['first', 'second', 'both'], [r['key'] for r in out['feedback']])
        self.assertEqual(['concern'], [r['text'] for r in out['findings']])
        self.assertEqual([], self.calls[0]['proposal']['pending'])
        self.assertEqual(b'Result', self.trees[1][1]['a.md'])
        self.assertEqual(1, out['proposal']['diff'].count('diff --git'))

    def test_changed_sources_scoped_to_parent_and_current_snapshot(self):
        self.ready('first', 'a.md', 'One', 'Prev', ['ref.md'])
        self.ready('second', 'b.md', 'Two', 'Good')
        (self.project / 'ref.md').write_bytes(b'New source')
        (self.project / 'a.md').write_bytes(b'Mine')
        self.combine()
        out = self.run_group(
            'both', '1 reconcile\nSDD EDIT', edit('Mine', 'Mine plus prev'), DRAFT, OK
        )
        first, second = out['combined_from']
        self.assertEqual(['a.md', 'ref.md'], first['changed_sources'])
        self.assertEqual(['a.md'], first['conflicting_targets'])
        self.assertEqual([], second['changed_sources'])
        self.assertEqual(b'Mine', self.trees[1][1]['a.md'])
        self.assertIn('+Prev', self.calls[0]['conflicting_edits']['first']['a.md'])
        self.assertIn('+New source', self.calls[0]['source_changes']['first']['ref.md'])
        self.assertIn('-Mine', out['proposal']['diff'])
        self.assertIn('+Good', out['proposal']['diff'])
        (self.project / 'b.md').write_bytes(b'drift')
        late = store.snapshot(self.project, 'both', report=True)
        self.assertEqual('stale', late['status'])
        self.assertFalse(late['review_passed'])
        self.assertNotIn('diff', late['proposal'])

    def test_prior_messages_and_review_return_follow_combined_snapshot(self):
        self.start('first', 'a.md')
        question = self.run_group('first', 'which?\nSDD ASK')
        engine.send(self.project, 'first', 'answer', question['last_seq'], 'keep A')
        self.run_group('first', '1 a\nSDD EDIT', edit('One', 'A'), DRAFT, OK)
        self.ready('second', 'b.md', 'Two', 'B')
        self.combine()
        out = self.run_group(
            'both',
            '2 reconcile\nSDD EDIT',
            edit('B', 'C'),
            DRAFT,
            'drop this suggestion\nSDD REVISE',
            '2 restore\nSDD EDIT',
            'obsolete\nSDD RESET',
            DRAFT,
            OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual('first', out['prior_messages'][0]['key'])
        self.assertEqual('keep A', self.calls[-1]['messages'][0]['text'])
        self.assertEqual('combined_start', self.calls[3]['proposal']['since_review']['basis'])
        delta = self.calls[-1]['proposal']['since_review']
        self.assertEqual(4, delta['review_id'])
        self.assertEqual('both', delta['key'])
        self.assertIn(b'-C', self.trees[8][1][delta['diff_file']])
        self.assertIn(b'+Two', self.trees[8][1][delta['diff_file']])
        self.assertEqual(['a.md'], [c['file'] for c in out['proposal']['changes']])

    def test_unapproved_text_only_damaged_and_invalid_sources(self):
        self.ready('first', 'a.md', 'One', 'A')
        self.start('second', 'b.md')
        with self.assertRaises(ValueError):
            self.combine()
        self.run_group('second', '1 check\nSDD EDIT', SKIP, DRAFT, OK)
        engine.start(self.project, 'analysis', goal='read', criteria=['check'])
        self.run_group('analysis', DRAFT, OK)
        for keys in (
            ['first'],
            ['first', 'first'],
            ['first', 'analysis'],
            ['first', 'both'],
            ['first', '../x'],
            'first',
            None,
        ):
            with self.assertRaises(ValueError):
                self.combine(sources=keys)
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'), self.assertRaises(ValueError):
            self.combine()
        with self.assertRaises((OSError, ValueError)):
            engine.combine(self.home, 'elsewhere', sources=['first', 'second'], feedback='test')
        (store.folder(self.project, 'second') / 'edit-2.json').write_text('"other"')
        with self.assertRaises(ValueError):
            self.combine()
        self.assertEqual(3, self.launch.call_count)

    def test_cli_and_mcp_same_request_and_preflight(self):
        self.start('first', 'a.md', preflight='can read?')
        self.run_group('first', 'yes\nSDD PROCEED', '1 a\nSDD EDIT', edit('One', 'A'), DRAFT, OK)
        self.ready('second', 'b.md', 'Two', 'B')
        args = {'key': 'both', 'sources': ['first', 'second'], 'feedback': 'compare'}
        for flags in [(True, False), (False, True)]:
            with self.assertRaises(ValueError):
                Server(self.project, *flags).call('v2_combine', args)
        server = Server(self.project, True, True)
        with self.assertRaises(ValueError):
            server.call('v2_combine', dict(args, propose=['other']))
        with (
            patch.object(cli.Path, 'cwd', return_value=self.project),
            patch.object(cli, 'output') as emit,
        ):
            cli.main(
                ['combine', 'both', '--from', 'first', '--from', 'second', '--feedback', 'compare']
            )
            self.assertEqual('queued', emit.call_args.args[0]['status'])
        with patch(
            'v2.mcp.combine',
            side_effect=lambda project, wait_ready, **kw: engine.combine(project, **kw),
        ):
            self.assertEqual('queued', server.call('v2_combine', args)['status'])
        self.assertEqual(3, self.launch.call_count)
        out = self.run_group('both', 'ok\nSDD PROCEED', '1 check\nSDD EDIT', SKIP, DRAFT, OK)
        self.assertTrue(out['review_passed'])
        self.assertIn('can read?', self.calls[0]['preflight'])
