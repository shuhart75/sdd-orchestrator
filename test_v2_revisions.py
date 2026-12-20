"""Independent review prompts and immutable follow-ups with the simulated CLI."""

import json
import os
import unittest
from unittest.mock import patch

import test_v2
import test_v2_proposals
from lead_mcp import Server
from test_v2 import DRAFT, OK
from test_v2_proposals import edit
from v2 import cli, engine, store


class Revisions(unittest.TestCase):
    setUp = test_v2.Runtime.setUp
    mock = test_v2.Runtime.mock
    session = test_v2_proposals.Proposals.session
    propose = test_v2_proposals.Proposals.start
    start = test_v2.Runtime.start

    def run_group(self, key, *steps):
        path = store.folder(self.project, key)
        _, state = store.load(path)
        self.script = {
            i: (s, 'ok', f'{key}-{i}') if isinstance(s, str) else s
            for i, s in enumerate(steps, state['count'] + 1)
        }
        self.calls.clear()
        engine.worker(self.project, key, state['binding'], state['generation'])
        return store.snapshot(self.project, key, report=True)

    def revise(self, key='next', source='demo', feedback='check', **kw):
        return engine.revise(self.project, key, source=source, feedback=feedback, **kw)

    def test_independent_review_has_diff_and_receipts_without_controller_interpretation(self):
        self.propose()
        out = self.run_group(
            'demo',
            '1 private plan\nSDD EDIT',
            edit('Old', 'New'),
            'private draft\nSDD DRAFT',
            '3 0\nSDD FETCH',
            OK,
        )
        self.assertTrue(out['review_passed'])
        initial, fetched = self.calls[-2:]
        self.assertNotIn('private plan', json.dumps(initial))
        self.assertNotIn('private draft', json.dumps(initial))
        self.assertNotIn('<<<<<<< SEARCH', json.dumps(initial))
        self.assertEqual(initial['proposal']['diff'], out['proposal']['diff'])
        self.assertEqual(fetched['candidate']['text'], 'private draft')
        name = initial['candidate']['summary_file']
        self.assertEqual(self.trees[4][1][name], b'private draft')
        self.assertNotIn(name, self.trees[3][1])
        self.assertNotIn(name, out['proposal']['sources'])
        self.assertNotIn(name, out['proposal']['diff'])
        self.assertFalse((self.project / name).exists())

    def test_missing_summary_delivery_reuses_findings_and_rechecks_the_same_draft(self):
        self.propose()
        out = self.run_group(
            'demo',
            '1 a\nSDD EDIT',
            edit('Old', 'New'),
            DRAFT,
            ('initial analysis\nSDD APPROVE', 'skip_summary', 'first'),
            'correct report\nSDD REVISE',
            'fixed report\nSDD DRAFT',
            OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual('initial analysis', self.calls[4]['preliminary'])
        self.assertEqual('answer', self.calls[4]['candidate']['text'])
        self.assertNotIn('text', self.calls[6]['candidate'])
        self.assertEqual(
            ['unobserved', 'prompt', 'file'],
            [a['summary_delivery'] for a in out['execution']['attempts'] if a['role'] == 'review'],
        )
        self.assertEqual('fixed report', out['answer'])
        self.assertEqual('correct report', out['findings'][0]['text'])

    def test_no_approval_if_summary_not_delivered_before_deadline(self):
        self.propose(turns=4)
        out = self.run_group(
            'demo', '1 a\nSDD EDIT', edit('Old', 'New'), DRAFT, (OK, 'skip_summary', 'check')
        )
        self.assertFalse(out['review_passed'])
        self.assertEqual('turns_exhausted', out['status'])
        self.assertNotIn('diff', out['proposal'])

    def test_carry_and_revise_one_file_then_reset_across_generations(self):
        self.propose(restrictions=['no writes'], facts=['fact'])
        old = self.run_group(
            'demo', '1 a\n2 b\nSDD EDIT', edit('Old', 'New'), edit('Two', 'Three'), DRAFT, OK
        )
        before = {p: p.read_bytes() for p in self.path.rglob('*') if p.is_file()}
        self.assertEqual('queued', self.revise()['status'])
        self.assertFalse(store.snapshot(self.project, 'next', report=True)['review_passed'])
        out = self.run_group(
            'next', '2 b\nSDD EDIT', edit('Three', 'Four'), DRAFT, (OK, 'read_diff', 'read-4')
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual(old['boundaries'], out['boundaries'])
        self.assertEqual(old['proposal']['revision'], out['revision_of']['revision'])
        self.assertNotEqual(out['proposal']['revision'], old['proposal']['revision'])
        self.assertEqual(['a.md'], out['proposal']['inherited'])
        initial, editor, _, review = self.calls
        self.assertEqual([], initial['proposal']['since_review']['files'])
        self.assertNotIn('a.md', editor['proposal']['diff'])
        full_name = editor['proposal']['full_diff_file']
        self.assertEqual(old['proposal']['diff'].encode(), self.trees[2][1][full_name])
        delta = review['proposal']['since_review']
        self.assertEqual('demo', delta['key'])
        self.assertEqual(old['proposal']['revision'], delta['revision'])
        self.assertEqual(['b.md'], delta['files'])
        self.assertIn(b'-Three', self.trees[4][1][delta['diff_file']])
        self.assertIn(b'+Four', self.trees[4][1][delta['diff_file']])
        self.assertNotIn(b'a.md', self.trees[4][1][delta['diff_file']])
        attempts = out['execution']['attempts']
        self.assertFalse(attempts[1]['diff_read_observed'])
        self.assertEqual('delta', attempts[-1]['diff_attachment'])
        self.assertTrue(attempts[-1]['diff_read_observed'])
        self.assertEqual('file', attempts[-1]['summary_delivery'])
        self.assertEqual({'b.md': 2}, out['proposal']['versions'])
        self.assertEqual(1, out['execution']['edit_sessions'])
        self.assertIn('+New', out['proposal']['diff'])
        self.assertIn('+Four', out['proposal']['diff'])
        self.assertIn('-Two', out['proposal']['diff'])
        self.assertNotIn('Three', out['proposal']['diff'])
        self.assertEqual(old['answer'], self.calls[0]['previous_answer'])
        self.assertNotIn('previous_answer', self.calls[-1])
        self.assertEqual(self.calls[0]['feedback'][0]['text'], 'check')
        self.assertEqual(before, {p: p.read_bytes() for p in self.path.rglob('*') if p.is_file()})
        self.assertEqual('reviewed', self.revise()['status'])
        self.assertEqual(self.launch.call_count, 2)
        with self.assertRaises(ValueError):
            self.revise(feedback='different')
        self.revise('third', 'next', 'undo a')
        last = self.run_group('third', '1 undo\nSDD EDIT', 'undo\nSDD RESET', DRAFT, OK)
        self.assertEqual(2, len(last['feedback']))
        self.assertNotIn('a.md', last['proposal']['diff'])
        self.assertIn('+Four', last['proposal']['diff'])
        self.assertEqual(b'Two', (self.project / 'b.md').read_bytes())

    def test_stale_target_is_not_overlaid_and_requires_explicit_resolution(self):
        self.propose()
        self.run_group('demo', '1 a\nSDD EDIT', edit('Old', 'New'), DRAFT, OK)
        (self.project / 'a.md').write_bytes(b'Custom\n')
        (self.project / 'source.md').write_bytes(b'changed')
        self.assertEqual('stale', store.snapshot(self.project, 'demo')['status'])
        self.revise()
        out = self.run_group(
            'next',
            '2 b\nSDD EDIT',
            edit('Two', 'Three'),
            DRAFT,
            '1 reconcile\nSDD EDIT',
            edit('Custom', 'Custom plus new'),
            DRAFT,
            OK,
        )
        first = self.calls[0]
        self.assertTrue(all('since_review' not in call['proposal'] for call in self.calls))
        self.assertEqual(['a.md'], first['proposal']['pending'])
        self.assertEqual(b'Custom\n', self.trees[1][1]['a.md'])
        self.assertIn('+New', first['conflicting_edits']['a.md'])
        self.assertIn('+Custom', first['source_changes']['a.md'])
        self.assertIn('+changed', first['source_changes']['source.md'])
        self.assertIn('recovery', self.calls[3]['history'][-1])
        self.assertTrue(out['review_passed'])
        self.assertIn('-Custom', out['proposal']['diff'])
        self.assertNotIn('-Old', out['proposal']['diff'])
        self.assertEqual(b'Custom\n', (self.project / 'a.md').read_bytes())

    def test_analysis_fetch_prior_read_and_keep_findings_without_replaying_calls(self):
        self.start(read_tasks=['check'], preflight='accessible?', review='verify', facts=['A'])
        self.run_group(
            'demo',
            'yes\nSDD PROCEED',
            'raw data',
            DRAFT,
            'missing citation\nSDD REVISE',
            'previous solution\nSDD DRAFT',
            OK,
        )
        self.revise()
        out = self.run_group('next', 'yes\nSDD PROCEED', 'prior 2 4\nSDD FETCH', DRAFT, OK)
        self.assertEqual('data', self.calls[2]['requested']['text'])
        self.assertEqual('demo', self.calls[2]['requested']['key'])
        self.assertEqual('missing citation', self.calls[-1]['findings'][0]['text'])
        self.assertNotIn('previous solution', json.dumps(self.calls[-1]))
        self.assertEqual('answer', self.calls[-1]['candidate']['text'])
        self.assertEqual('verify', self.calls[-1]['review'])
        self.assertEqual(0, out['execution']['read_sessions'])
        self.assertTrue(out['review_passed'])
        self.assertNotIn('proposal', out)
        self.assertEqual('missing citation', out['findings'][0]['text'])

    def test_unverified_wrong_project_reused_sessions_and_tampering(self):
        self.start()
        with self.assertRaises(ValueError):
            self.revise()
        self.run_group('demo', DRAFT, OK)
        with self.assertRaises(ValueError):
            self.revise('demo')
        with self.assertRaises((OSError, ValueError)):
            engine.revise(self.home, 'next', source='demo', feedback='check')
        self.revise(turns=2)
        out = self.run_group('next', DRAFT, (OK, 'ok', 'demo-2'))
        self.assertFalse(out['review_passed'])
        self.assertTrue(out['execution']['attempts'][-1]['reused'])
        (self.path / 'turn-2' / 'stdout.jsonl').write_text('tampered')
        with self.assertRaises(ValueError):
            self.revise('third')

    def test_mcp_and_cli_scope_and_repeat(self):
        self.start()
        waiting = self.run_group('demo', 'which?\nSDD ASK')
        engine.send(self.project, 'demo', 'answer', waiting['last_seq'], 'option B')
        self.run_group('demo', DRAFT, OK)
        args = {'key': 'next', 'source': 'demo', 'feedback': 'check'}
        for flags in [(True, False), (False, True)]:
            with self.assertRaises(ValueError):
                Server(self.project, *flags).call('v2_revise', args)
        server = Server(self.project, True, True)
        with self.assertRaises(ValueError):
            server.call('v2_revise', dict(args, propose=['outside']))
        with patch(
            'v2.mcp.revise',
            side_effect=lambda project, wait_ready, **kw: engine.revise(project, **kw),
        ):
            server.call('v2_revise', args)
        with (
            patch.object(cli.Path, 'cwd', return_value=self.project),
            patch.object(cli, 'output') as emit,
        ):
            cli.main(['revise', 'next', '--from', 'demo', '--feedback', 'check'])
        self.assertEqual('queued', emit.call_args.args[0]['status'])
        self.assertEqual(3, self.launch.call_count)
        out = self.run_group('next', DRAFT, OK)
        self.assertEqual('option B', out['prior_messages'][0]['text'])
        self.assertEqual('option B', self.calls[-1]['messages'][0]['text'])
        self.assertEqual(1, server.call('v2_handoff', {'key': 'next'})['feedback_count'])
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'), self.assertRaises(ValueError):
            self.revise('third')
