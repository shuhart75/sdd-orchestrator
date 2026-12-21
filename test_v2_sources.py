"""The lead grants source names. Neither a document nor a model may do that."""

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_v2
import test_v2_native
from lead_mcp import Server
from test_v2 import OK
from test_v2_proposals import edit
from v2 import cli, engine, store
from v2.copy_reads import CopyReads


def preserved(folder):
    return {p: p.read_bytes() for p in folder.rglob('*') if p.is_file()}


class Sources(unittest.TestCase):
    mock = test_v2_native.Native.mock
    start = test_v2_native.Native.start
    run_steps = test_v2_native.Native.run_steps

    def setUp(self):
        test_v2_native.Native.setUp(self)
        self.extra = self.project / 'other' / 'terms.md'
        self.extra.parent.mkdir()
        self.extra.write_text('only in the second edition')
        self.copies = []

    def session(self, cli, cwd, text, path, **kw):
        if 'proposal' in json.loads(text.rsplit('\n', 1)[1]):
            return test_v2.Runtime.session(self, cli, cwd, text, path, **kw)
        self.copies.append(
            {p.relative_to(cwd).as_posix(): p.read_text() for p in cwd.rglob('*.md')}
        )
        return test_v2_native.Native.session(self, cli, cwd, text, path, **kw)

    def switch(self, key):
        self.path = store.folder(self.project, key)

    def finish(self, key, *steps):
        self.switch(key)
        _, state = store.load(self.path)
        self.script = {i: (body, 'ok', f'{key}-{i}') for i, body in enumerate(steps, 1)}
        engine.worker(self.project, key, state['binding'], state['generation'])
        return store.snapshot(self.project, key, report=True)

    def test_an_omission_can_be_reported_without_probing_or_adding_a_path(self):
        self.source.write_text('see [terms](other/terms.md)')
        self.start(**self.agent, turns=2)
        response = 'Need more information\n--reference other/terms.md\nSDD ASK'
        report = self.run_steps(response, OK)
        self.assertEqual('reviewed', report['status'])
        self.assertEqual(response, report['answer'])
        self.assertTrue(all('other/terms.md' not in files for files in self.copies))
        self.assertIn('недостающий путь', self.guides[0])
        self.assertIn('существенные ссылки', self.guides[1])
        self.assertNotIn('source_updates', report)

    def test_question_addition_preserves_draft_and_requires_an_independent_new_review(self):
        self.start(**self.agent, turns=4)
        first = self.run_steps(('partial', 'native'), 'Need other/terms.md\nSDD ASK')
        self.assertEqual('question', first['status'])
        saved = preserved(self.path)
        self.source.write_text('updated in project')
        (self.extra.parent / 'AGENTS.md').write_text('other rules')
        args = {
            'after': first['last_seq'],
            'text': 'Use these terms.',
            'references': ['other/terms.md'],
        }
        sent = engine.send(self.project, 'demo', 'answer', **args)
        self.assertEqual('queued', sent['status'])
        self.assertTrue(engine.send(self.project, 'demo', 'answer', **args)['duplicate'])
        self.extra.write_text('later change')
        result = self.run_steps('remaining facts', OK)
        self.assertEqual('remaining facts', result['answer'])
        self.assertEqual(['control', 'review'] * 2, [p['role'] for p in self.calls])
        self.assertEqual(1, result['execution']['native']['started'])
        self.assertEqual(['private answer'], self.saved[2])
        self.assertEqual('partial', self.calls[2]['history'][0]['text'])
        self.assertEqual('Need other/terms.md', self.calls[2]['history'][1]['text'])
        self.assertEqual(['guide.md', 'other/terms.md'], result['boundaries']['references'])
        self.assertEqual(
            [
                {
                    'after': first['last_seq'],
                    'previous': first['source_snapshot'],
                    'snapshot': result['source_snapshot'],
                    'references': ['other/terms.md'],
                    'added': ['other/AGENTS.md', 'other/terms.md'],
                    'removed': [],
                    'changed': ['guide.md'],
                }
            ],
            result['source_updates'],
        )
        self.assertNotEqual(result['source_snapshot'], first['source_snapshot'])
        for packet, files in zip(self.calls[2:], self.copies[2:]):
            self.assertEqual(result['source_updates'], packet['source_updates'])
            self.assertEqual('only in the second edition', files['other/terms.md'])
            self.assertEqual('updated in project', files['guide.md'])
            self.assertEqual(result['boundaries'], packet['boundaries'])
            self.assertEqual('Use these terms.', packet['messages'][-1]['text'])
        self.assertEqual(3, self.calls[3]['candidate']['id'])
        self.assertEqual(result['source_snapshot'], self.calls[3]['candidate']['revision'])
        for path, content in saved.items():
            if path.name != 'state.json':
                self.assertEqual(content, path.read_bytes())
        self.assertEqual('later change', self.extra.read_text())
        self.assertFalse(any(p.exists() for p in self.roots))
        self.assertNotIn('only in the second edition', json.dumps(result))
        self.assertNotIn('patch', cli.download(result))
        engine.revise(self.project, 'again', source='demo', feedback='check again', turns=2)
        revised = self.finish('again', 'new draft', OK)
        self.assertEqual(['guide.md', 'other/terms.md'], revised['boundaries']['references'])
        self.assertEqual(['other/terms.md'], revised['source_updates'][0]['changed'])
        self.assertFalse(revised['boundaries']['temporary_agent'])

    def test_second_addition_verifies_all_inputs_and_does_not_forget_previous_sources(self):
        self.start(**self.agent, turns=6)
        a = self.run_steps('one', 'missing\nSDD ASK')
        engine.send(
            self.project, 'demo', 'answer', a['last_seq'], 'more', references=['other/terms.md']
        )
        b = self.run_steps('two', 'still missing\nSDD ASK')
        (self.project / 'third.md').write_text('last')
        engine.send(self.project, 'demo', 'answer', b['last_seq'], 'also', references=['third.md'])
        c = self.run_steps('three', OK)
        self.assertEqual(2, len(c['source_updates']))
        self.assertEqual(b['source_snapshot'], c['source_updates'][1]['previous'])
        self.assertEqual(['guide.md', 'other/terms.md', 'third.md'], c['boundaries']['references'])
        (self.path / f'inputs-after-{a["last_seq"]}.json').write_text('{}')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)
        with self.assertRaises(ValueError):
            engine.revise(self.project, 'bad', source='demo', feedback='missing')

    def test_question_updates_recheck_preflight_and_include_only_current_rules(self):
        rule = self.project / 'AGENTS.md'
        rule.write_text('one')
        self.start(**self.agent, turns=6, preflight='check access')
        a = self.run_steps('one\nSDD PROCEED', 'draft', 'missing\nSDD ASK')
        rule.unlink()
        engine.send(
            self.project, 'demo', 'answer', a['last_seq'], 'more', references=['other/terms.md']
        )
        b = self.run_steps('two\nSDD PROCEED', 'new', OK)
        self.assertEqual(4, b['preflight_id'])
        self.assertEqual('two', b['preflight_result'])
        self.assertEqual(['AGENTS.md'], b['source_updates'][0]['removed'])
        self.assertEqual(['preflight', 'control', 'review'] * 2, [d['role'] for d in self.calls])
        self.assertEqual([None, {'permissions': {'allow': ['Agent']}}, None] * 2, self.rules)

    def test_invalid_or_stale_additions_do_not_consume_the_question(self):
        self.start(**self.agent)
        first = self.run_steps('draft', 'missing\nSDD ASK')
        after = first['last_seq']
        (self.project / 'link.md').symlink_to(self.extra)
        (self.project / 'credentials.json').write_text('not a source')
        before = preserved(self.path)
        for name in (
            '../outside',
            '/root',
            'link.md',
            '.git/config',
            'other',
            'missing',
            'credentials.json',
            'guide.md',
            'GUIDE.md',
            'other/AGENTS.md',
        ):
            with self.subTest(name=name), self.assertRaises((ValueError, OSError)):
                engine.send(self.project, 'demo', 'answer', after, 'more', references=[name])
        for action, cursor in [('message', after), ('answer', after - 1)]:
            with self.assertRaises(ValueError):
                engine.send(
                    self.project, 'demo', action, cursor, 'a', references=['other/terms.md']
                )
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'), self.assertRaises(ValueError):
            engine.send(
                self.project, 'demo', 'answer', after, 'more', references=['other/terms.md']
            )
        self.assertEqual(before, preserved(self.path))
        self.launch.assert_called_once()
        engine.send(self.project, 'demo', 'answer', after, 'Do not add other/terms.md')
        self.assertTrue(self.run_steps('new', OK)['review_passed'])
        self.assertNotIn('other/terms.md', self.copies[-1])

    def test_revision_extends_only_a_native_copy_reuses_context_and_is_idempotent(self):
        self.start(**self.agent, turns=2)
        old = self.run_steps('old text', 'earlier caveat\nSDD APPROVE')
        saved = preserved(self.path)
        args = {
            'source': 'demo',
            'feedback': 'verify',
            'references': ['other/terms.md'],
            'turns': 2,
        }
        engine.revise(self.project, 'next', **args)
        engine.revise(self.project, 'next', **args)
        with self.assertRaises(ValueError):
            engine.revise(self.project, 'next', **dict(args, references=[]))
        self.assertEqual(2, self.launch.call_count)
        new = self.finish('next', 'new text', OK)
        self.assertEqual('old text', self.calls[2]['previous_answer'])
        self.assertEqual('earlier caveat', self.calls[2]['previous_review'])
        self.assertNotIn('previous_review', self.calls[3])
        self.assertEqual([None, None], self.rules[2:])
        self.assertEqual(old['source_snapshot'], new['source_updates'][0]['previous'])
        self.assertEqual(['other/terms.md'], new['source_updates'][0]['added'])
        self.assertEqual(saved, preserved(store.folder(self.project, 'demo')))

    def test_source_list_does_not_grant_permissions_or_copy_donor_answers(self):
        self.start(**self.agent, turns=2)
        old = self.run_steps('unrelated conclusions', OK)
        self.source.write_text('now')
        engine.start(
            self.project,
            'next',
            goal='new',
            criteria=['check'],
            native=True,
            references_from='demo',
            references=['other/terms.md', 'guide.md'],
            turns=2,
        )
        report = self.finish('next', 'answer', OK)
        self.assertEqual(['other/terms.md', 'guide.md'], report['boundaries']['references'])
        self.assertEqual(
            {'key': 'demo', 'revision': old['source_snapshot']},
            report['boundaries']['references_from'],
        )
        self.assertNotIn('unrelated conclusions', json.dumps(self.calls[2:]))
        self.assertNotIn('previous_answer', self.calls[2])
        self.assertEqual([None, None], self.rules[2:])
        self.assertEqual('now', self.copies[-1]['guide.md'])
        self.assertEqual('only in the second edition', self.copies[-1]['other/terms.md'])
        engine.revise(
            self.project,
            'third',
            source='demo',
            feedback='check',
            references_from='next',
            allow_agent=True,
            turns=2,
        )
        out = self.finish('third', 'new', OK)
        self.assertEqual(['other/terms.md'], out['source_updates'][0]['added'])
        self.assertEqual(['guide.md'], out['source_updates'][0]['changed'])
        self.assertEqual('next', out['boundaries']['references_from']['key'])
        self.assertEqual([{'permissions': {'allow': ['Agent']}}, None], self.rules[-2:])

    def test_proposal_only_donates_names_after_a_change_in_the_working_tree(self):
        self.start(propose=['guide.md'], references=['other/terms.md'], turns=4)
        donor = self.run_steps(
            '1 revise\nSDD EDIT',
            edit('original', 'private proposed text'),
            'old conclusion\nSDD DRAFT',
            OK,
        )
        self.assertTrue(donor['review_passed'])
        self.assertIn('private proposed text', donor['proposal']['diff'])
        self.source.write_text('later user edit')
        self.assertEqual('stale', store.snapshot(self.project, 'demo')['status'])
        before = preserved(self.path)
        engine.start(
            self.project,
            'next',
            goal='check original',
            criteria=['check'],
            native=True,
            references_from='demo',
            allow_agent=True,
            turns=2,
        )
        result = self.finish('next', 'new', OK)
        self.assertEqual('later user edit', self.copies[-1]['guide.md'])
        self.assertNotIn('private proposed text', json.dumps(self.calls[-2:]))
        self.assertNotIn('proposal', result)
        self.assertEqual(['guide.md', 'other/terms.md'], result['boundaries']['references'])
        self.assertEqual(
            donor['proposal']['revision'], result['boundaries']['references_from']['revision']
        )
        self.assertEqual(before, preserved(store.folder(self.project, 'demo')))
        with self.assertRaises(ValueError):
            engine.revise(
                self.project, 'wrong', source='demo', feedback='x', references=['guide.md']
            )

    def test_old_review_cannot_approve_a_new_snapshot_after_answer(self):
        self.start(**self.agent, turns=4)
        old = self.run_steps('draft', 'missing\nSDD ASK')
        engine.send(
            self.project, 'demo', 'answer', old['last_seq'], 'more', references=['other/terms.md']
        )
        out = self.run_steps('new', (OK, 'ok', 'new-2'))
        self.assertEqual('turns_exhausted', out['status'])
        self.assertTrue(out['execution']['attempts'][-1]['reused'])
        self.assertFalse(out['review_passed'])

    def test_cannot_increase_the_budget_by_attaching_files(self):
        self.start(**self.agent, turns=3)
        first = self.run_steps('draft', 'missing\nSDD ASK')
        with self.assertRaises(ValueError):
            engine.send(
                self.project,
                'demo',
                'answer',
                first['last_seq'],
                'more',
                references=['other/terms.md'],
            )
        self.assertEqual(first['last_seq'], store.snapshot(self.project, 'demo')['last_seq'])
        self.launch.assert_called_once()

    def test_noncopy_and_unauthorized_donors_are_rejected(self):
        self.start(native=True, turns=2)
        self.run_steps('draft', OK)
        with self.assertRaises(ValueError):
            engine.revise(
                self.project, 'x', source='demo', feedback='read', references=['guide.md']
            )
        with self.assertRaises(ValueError):
            engine.start(
                self.project,
                'bad',
                goal='read',
                criteria=['check'],
                references_from='demo',
                native=True,
            )
        with self.assertRaises(ValueError):
            engine.start(
                self.project, 'bad', goal='read', criteria=['check'], references_from='demo'
            )
        with self.assertRaises(ValueError):
            Server(self.project, True, True).call(
                'v2_revise',
                {
                    'key': 'new',
                    'source': 'demo',
                    'feedback': 'x',
                    'references': ['other/terms.md'],
                },
            )
        self.launch.assert_called_once()

    def test_unverified_tampered_or_unsafe_donor_cannot_extend_a_copy(self):
        self.start(**self.agent)
        start = {'goal': 'g', 'criteria': ['c'], 'references_from': 'demo', 'native': True}
        with self.assertRaises(ValueError):
            engine.start(self.project, 'next', **start)
        self.run_steps('yes', OK)
        self.source.unlink()
        self.source.symlink_to(self.extra)
        with self.assertRaises(ValueError):
            engine.start(self.project, 'next', **start)
        self.source.unlink()
        self.source.write_text('ok')
        (self.path / 'turn-1/prompt.txt').write_text('changed')
        with self.assertRaises(ValueError):
            engine.start(self.project, 'next', **start)
        self.launch.assert_called_once()

    def test_cli_accepts_files_only_on_deliberate_actions(self):
        with (
            patch.object(cli, 'output'),
            patch.object(cli, 'watch') as watch,
            patch.object(cli, 'send', return_value={'status': 'queued'}) as send,
        ):
            cli.main(
                ['answer', 'demo', '--after', '4', '--reference', 'terms.md', 'yes', '--downloads']
            )
            self.assertEqual(['terms.md'], send.call_args.kwargs['references'])
            self.assertTrue(watch.call_args.kwargs['downloads'])
        with patch.object(cli, 'output'), patch.dict(cli.LAUNCH, {'revise': self.launch}):
            cli.main(
                [
                    'revise',
                    'b',
                    '--from',
                    'a',
                    '--references-from',
                    'list',
                    '--feedback',
                    'review',
                    '--reference',
                    'a.md',
                    '--reference',
                    'b.md',
                ]
            )
            self.assertEqual('list', self.launch.call_args.kwargs['references_from'])
            self.assertEqual(['a.md', 'b.md'], self.launch.call_args.kwargs['references'])

    def test_read_returns_are_observations_for_the_right_role_only(self):
        root = Path.cwd()
        reads = CopyReads(root, ['a.md', 'b.md'], native=True)

        def read(key, name, content='sensitive', error=False, nested=None, bridge=False):
            tool, args = 'read_file', {'file_path': str(root / name)}
            if bridge:
                tool, args = 'tool_call', {'arguments': args, 'name': tool}
            reads.event(
                {
                    'type': 'assistant',
                    'parent_call_id': nested,
                    'message': {
                        'content': [
                            {'id': key, 'type': 'tool_use', 'name': tool, 'input': args},
                        ]
                    },
                }
            )
            reads.event(
                {
                    'type': 'user',
                    'parent_call_id': nested,
                    'message': {
                        'content': [
                            {
                                'tool_use_id': key,
                                'type': 'tool_result',
                                'is_error': error,
                                'content': content,
                            },
                        ]
                    },
                }
            )

        read('ok', 'a.md')
        read('bridge', 'a.md', bridge=True)
        read('missing', 'other.md')
        read('empty', 'b.md', '')
        read('failed', 'b.md', error=True)
        read('sub', 'b.md', nested='elsewhere')
        read('dup', 'b.md')
        read('dup', 'b.md')
        data = reads.report(None)
        self.assertEqual({'a.md': 2}, data['read_returns'])
        self.assertNotIn('sensitive', json.dumps(data))
        self.assertNotIn('other.md', json.dumps(data))
