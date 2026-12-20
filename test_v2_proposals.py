"""Proposal mode on disposable text trees. No live project or model required."""

import os
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import test_v2
from lead_mcp import Server
from v2 import cli, engine, proposals, store


def edit(old, new):
    return f'source.md\n<<<<<<< SEARCH\n{old}\n=======\n{new}\n>>>>>>> REPLACE\nSDD PATCH'


class Proposals(unittest.TestCase):
    # Share the existing streaming GigaCode test double, not the live CLI.
    setUp = test_v2.Runtime.setUp
    mock = test_v2.Runtime.mock
    run_steps = test_v2.Runtime.run_steps

    def session(self, cli, cwd, text, path, **kw):
        if not hasattr(self, 'trees'):
            self.trees = {}
        number = int(path.name.split('-')[-1])
        self.trees[number] = (
            cwd,
            {p.relative_to(cwd).as_posix(): p.read_bytes() for p in cwd.rglob('*') if p.is_file()},
        )
        return test_v2.Runtime.session(self, cli, cwd, text, path, **kw)

    def start(self, **opts):
        (self.project / 'a.md').write_bytes(b'user draft\r\nOld\r\n')
        (self.project / 'b.md').write_bytes(b'Two')
        (self.project / 'source.md').write_bytes(b'example')
        (self.project / 'GIGACODE.md').write_bytes(b'project rules')
        (self.project / '.env').write_bytes(b'private')
        self.trees = {}
        return test_v2.Runtime.start(
            self, propose=['a.md', 'b.md'], references=['source.md'], **opts
        )

    def test_parallel_edit_revise_one_and_review_exact_diff(self):
        self.start(jobs=2)
        rendezvous = threading.Barrier(2, timeout=12)
        self.hook = lambda i: rendezvous.wait() if i in (2, 3) else None
        out = self.run_steps(
            '1 First\n2 Second\nSDD EDIT',
            (edit('Old', 'New'), 'deny'),
            edit('Two', 'Three'),
            test_v2.DRAFT,
            'fix b\nSDD REVISE',
            '2 recheck\nSDD EDIT',
            edit('Three', 'Four'),
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual(9, len({path for path, files in self.trees.values()}))
        self.assertEqual(3, out['execution']['edit_sessions'])
        self.assertEqual({'a.md': 2, 'b.md': 7}, out['proposal']['versions'])
        self.assertEqual([], out['pending_edits'])
        self.assertFalse(out['boundaries']['writes_authorized'])
        self.assertEqual(self.trees[2][1], self.trees[3][1])
        self.assertEqual(set(self.trees[1][1]), {'a.md', 'b.md', 'source.md', 'GIGACODE.md'})
        self.assertEqual(b'Three', self.trees[5][1]['b.md'])
        self.assertEqual(b'Four', self.trees[9][1]['b.md'])
        self.assertEqual(b'user draft\r\nNew\r\n', self.trees[9][1]['a.md'])
        self.assertEqual(b'user draft\r\nOld\r\n', (self.project / 'a.md').read_bytes())
        self.assertEqual(b'Two', (self.project / 'b.md').read_bytes())
        first, final = [c for c in self.calls if c['role'] == 'review']
        self.assertNotEqual(first['proposal']['revision'], final['proposal']['revision'])
        self.assertEqual(out['proposal']['diff'], final['proposal']['diff'])
        self.assertEqual(final['proposal']['revision'], final['candidate']['revision'])
        self.assertEqual(2, final['execution']['incidents'][0]['id'])
        self.assertEqual(['run_shell_command'], final['execution']['incidents'][0]['denied'])
        with patch.object(cli.Path, 'home', return_value=self.home):
            result = cli.download(out)
        diff = Path(result['patch']).read_bytes()
        self.assertEqual(out['proposal']['diff'].encode(), diff)
        tree = shutil.copytree(self.project, self.home / 'apply')
        subprocess.run(['git', 'apply', '-'], input=diff, cwd=tree, check=True)
        self.assertEqual(self.trees[9][1]['a.md'], (tree / 'a.md').read_bytes())
        self.assertEqual(b'Four', (tree / 'b.md').read_bytes())
        self.assertFalse(list(self.path.glob('copy-*')))
        self.assertNotIn(
            'diff',
            Server(self.project, True, True).call('v2_handoff', {'key': 'demo'})['proposal'],
        )

    def test_absolute_copy_paths_and_sanitized_read_retries(self):
        self.start()
        out = self.run_steps(
            '1 a\nSDD EDIT', (edit('Old', 'New'), 'retry_path'), test_v2.DRAFT, test_v2.OK
        )
        self.assertTrue(out['review_passed'])
        for i, call in enumerate(self.calls, 1):
            directory, files = self.trees[i]
            paths = call['proposal']['read_paths']
            self.assertEqual(set(files), set(paths))
            for name, path in paths.items():
                self.assertEqual(directory.resolve() / name, Path(path))
            self.assertFalse(directory.exists())
        for text in ('private details', 'private content', str(self.home), 'read_paths'):
            self.assertNotIn(text, str(out))
        stats = out['execution']
        self.assertEqual(stats['attempts'][1]['read_file_paths'], {'relative': 1, 'absolute': 1})
        self.assertEqual(stats['attempts'][-1]['summary_delivery'], 'file')
        self.assertEqual(stats['attempts'][-1]['read_file_paths'], {'absolute': 1})
        failed = stats['incidents'][0]['read_failures'][0]
        self.assertEqual('absolute_path_required', failed['reason'])
        self.assertEqual('a.md', failed['file'])
        self.assertEqual('relative', failed['mode'])
        self.assertEqual('absolute', failed['later_result']['mode'])
        for packet in self.calls[2:]:
            self.assertEqual(stats['incidents'], packet['execution']['incidents'])
            self.assertEqual(
                [{'planner': 1, 'id': 2, 'action': 'PATCH'}],
                packet['execution']['edit_history']['a.md'],
            )

    def test_invalid_plan_and_failed_editor_need_recovery(self):
        self.start()
        out = self.run_steps(
            '3 bad\nSDD EDIT',
            '1 first\n1 second\nSDD EDIT',
            '1 a\n2 b\nSDD EDIT',
            edit('wrong', 'no'),
            edit('Two', 'Good'),
            test_v2.DRAFT,
            '1 repair\nSDD EDIT',
            edit('Old', 'OK'),
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual({'a.md': 8, 'b.md': 5}, out['proposal']['versions'])
        self.assertEqual(['a.md'], self.calls[5]['proposal']['pending'])
        self.assertIn('recovery', self.calls[6]['history'][-1])
        self.assertEqual(b'Good', self.trees[8][1]['b.md'])

    def test_question_reuses_earlier_work_and_stale_sources_suppress_download(self):
        self.start()
        out = self.run_steps('1 a\nSDD EDIT', edit('Old', 'Next'), 'question\nSDD ASK')
        self.assertEqual('question', out['status'])
        self.assertNotIn('diff', out['proposal'])
        engine.send(self.project, 'demo', 'answer', out['last_seq'], 'go')
        finished = self.run_steps(test_v2.DRAFT, test_v2.OK)
        self.assertTrue(finished['review_passed'])
        self.assertEqual({'a.md': 2}, finished['proposal']['versions'])
        (self.project / 'source.md').write_text('different')
        out = store.snapshot(self.project, 'demo', report=True)
        self.assertEqual('stale', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertNotIn('diff', out['proposal'])
        self.assertEqual('stale', store.inbox(self.project)[0]['status'])
        with patch.object(cli.Path, 'home', return_value=self.home):
            self.assertNotIn('patch', cli.download(out))
        (self.project / 'source.md').write_bytes(b'example')
        (self.path / 'edit-2.json').write_bytes(b'"tampered"')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)

    def test_skip_and_reset_leave_no_patch(self):
        self.start()
        out = self.run_steps(
            '1 a\nSDD EDIT',
            edit('Old', 'New'),
            test_v2.DRAFT,
            'not supported\nSDD REVISE',
            '1 undo\n2 check\nSDD EDIT',
            'restore\nSDD RESET',
            'no basis\nSDD SKIP',
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertFalse(out['proposal']['changes'])
        self.assertNotIn('diff', out['proposal'])
        summary = self.calls[-1]['candidate']['summary_file']
        comparison = self.calls[-1]['proposal']['since_review']
        self.assertEqual(['a.md'], comparison['files'])
        self.assertEqual(4, comparison['review_id'])
        delta = proposals.difference('a.md', 'user draft\r\nNew\r\n', 'user draft\r\nOld\r\n')
        self.assertEqual(
            {**self.trees[1][1], summary: b'answer', comparison['diff_file']: delta.encode()},
            self.trees[9][1],
        )
        self.assertNotIn(comparison['diff_file'], out['proposal']['sources'])
        self.assertFalse(list(self.path.glob('copy-*')))

    def test_shared_intent_is_one_series_only_and_not_a_session_or_review_input(self):
        self.start(jobs=1, turns=5, facts=['owner statement'])
        rule = 'One rule for both examples. See source.md.'
        out = self.run_steps(
            f'ОБЩЕЕ {rule}\n1 first\n2 second\nSDD EDIT',
            edit('Old', 'New'),
            edit('Two', 'Three'),
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual(5, out['sessions'])
        self.assertEqual(['first', 'second'], [c['task'] for c in self.calls[1:3]])
        for call in self.calls[1:3]:
            self.assertEqual(rule, call['proposal']['shared'])
            self.assertEqual(['owner statement'], call['boundaries']['facts'])
            self.assertFalse(call['boundaries']['writes_authorized'])
        self.assertNotIn(rule, str(self.calls[-1]))
        self.assertNotIn(rule, out['proposal']['diff'])
        attempts = out['execution']['attempts']
        self.assertEqual(rule, attempts[0]['shared'])
        for r in attempts:
            raw = (self.path / f'turn-{r["id"]}' / 'prompt.txt').read_bytes()
            self.assertEqual(len(raw), r['prompt_bytes'])

    def test_shared_intent_does_not_relax_assignment_constraints(self):
        spec = proposals.selection(['a.md', 'b.md'], [])
        for lines in (
            ['ОБЩЕЕ one'],
            ['ОБЩЕЕ one', 'ОБЩЕЕ two', '1 a'],
            ['ОБЩЕЕ one', '1 a', '1 again'],
            ['ОБЩЕЕ one', '3 unknown'],
        ):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                proposals.assignments(spec, lines)
        self.assertEqual((None, {'a.md': 'original'}), proposals.assignments(spec, ['1 original']))
        self.assertEqual(
            ('rule', {'b.md': 'task'}), proposals.assignments(spec, ['Общее: rule', '2 task'])
        )

    def test_delta_tracks_last_rejected_revision_even_after_checkpoint(self):
        self.start(jobs=1)
        out = self.run_steps(
            'ОБЩЕЕ first rule\n1 a\n2 b\nSDD EDIT',
            edit('Old', 'New'),
            edit('Two', 'Three'),
            test_v2.DRAFT,
            '1. Example wrong\n2. Missing reason\nSDD REVISE',
            'retained evidence\nSDD CHECKPOINT',
            '2 check again\nSDD EDIT',
            (edit('Three', 'Four'), 'read_diff'),
            test_v2.DRAFT,
            '2. Reason still missing\nSDD REVISE',
            'now justified\nSDD DRAFT',
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        plan, editor, draft, review = [self.calls[n - 1] for n in (7, 8, 9, 10)]
        self.assertEqual([], plan['proposal']['since_review']['files'])
        self.assertNotIn('shared', editor['proposal'])
        self.assertNotIn('since_review', editor['proposal'])
        self.assertNotIn('a.md', editor['proposal']['diff'])
        self.assertEqual(proposals.difference('b.md', 'Two', 'Three'), editor['proposal']['diff'])
        name = editor['proposal']['full_diff_file']
        self.assertEqual(plan['proposal']['diff'].encode(), self.trees[8][1][name])
        self.assertEqual(plan['proposal']['patch_sha256'], editor['proposal']['patch_sha256'])
        self.assertEqual(plan['proposal']['revision'], editor['proposal']['revision'])
        self.assertNotIn(name, editor['proposal']['sources'])
        self.assertNotIn(name, out['proposal']['diff'])
        for i, call in ((9, draft), (10, review)):
            data = call['proposal']['since_review']
            self.assertEqual(data['revision'], self.calls[4]['proposal']['revision'])
            self.assertEqual(5, data['review_id'])
            self.assertEqual(['b.md'], data['files'])
            self.assertEqual(
                proposals.difference('b.md', 'Three', 'Four').encode(),
                self.trees[i][1][data['diff_file']],
            )
            self.assertEqual(call['proposal']['diff'], out['proposal']['diff'])
        final = self.calls[-1]
        self.assertEqual(10, final['proposal']['since_review']['review_id'])
        self.assertEqual([], final['proposal']['since_review']['files'])
        self.assertNotIn('diff_file', final['proposal']['since_review'])
        self.assertEqual(
            [i['text'] for i in out['findings']],
            [i['text'] for i in final['history'] if i['action'] == 'REVISE'],
        )
        self.assertEqual(2, len(out['findings']))
        metrics = out['execution']['attempts'][7]
        self.assertEqual('full', metrics['diff_attachment'])
        self.assertTrue(metrics['diff_read_observed'])
        self.assertEqual(len(editor['proposal']['diff']), metrics['diff_chars'])
        self.assertEqual(len(plan['proposal']['diff']), metrics['full_diff_chars'])

    def test_copy_attachments_do_not_overwrite_source_directories_or_files(self):
        files = {}
        name = proposals.attachment(files, 'changes', 'data')
        original = {name.upper() + '/child.txt': 'project text', '_' + name: 'keep'}
        files = dict(original)
        chosen = proposals.attachment(files, 'changes', 'data')
        self.assertEqual('__' + name, chosen)
        self.assertEqual({**original, chosen: 'data'}, files)

    def test_legacy_rejection_without_saved_versions_has_no_inferred_delta(self):
        history = [{'node': 0, 'action': 'REVISE', 'id': 3, 'text': 'check'}]
        proposal = {}
        proposals.since_review(
            self.path, {'revision_of': {'changed_sources': []}}, {}, history, {}, proposal
        )
        self.assertNotIn('since_review', proposal)

    def test_single_path_diff_empty_when_only_another_file_changed(self):
        self.start(turns=6)
        out = self.run_steps(
            '1 a\nSDD EDIT',
            edit('Old', 'New'),
            '2 check\nSDD EDIT',
            'keep\nSDD SKIP',
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        editor = self.calls[3]['proposal']
        self.assertEqual('', editor['diff'])
        self.assertEqual(['a.md'], [c['file'] for c in editor['changes']])
        self.assertEqual(
            out['proposal']['diff'].encode(), self.trees[4][1][editor['full_diff_file']]
        )
        self.assertNotIn('full_diff_file', self.calls[1]['proposal'])
        self.assertNotIn('full_diff_file', self.calls[-1]['proposal'])

    def test_read_only_cannot_enable_edits_by_prompt(self):
        test_v2.Runtime.start(self)
        out = self.run_steps('1 edit\nSDD EDIT', test_v2.DRAFT, test_v2.OK)
        self.assertNotIn('proposal', out)
        self.assertTrue(out['review_passed'])
        self.assertNotIn('edit', out['execution']['sessions_by_role'])

    def test_paths_and_binary_are_rejected_before_dispatch(self):
        for name in [
            '../a',
            '/etc/passwd',
            'a/.git/config',
            '.env',
            'a.key',
            'AGENTS.md',
            'gIGACODE.md',
            'a/../b',
            'a//b',
            'credentials.json',
            'a\\b',
            'a\nother',
            'a:stream',
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                proposals.selection([name], [])
        with self.assertRaises(ValueError):
            proposals.selection(['file.md'], ['File.md'])
        (self.project / 'a').write_bytes(b'\0')
        with self.assertRaises(ValueError):
            test_v2.Runtime.start(self, propose=['a'])
        if os.name == 'posix':
            (self.project / 'link').symlink_to(self.home)
            (self.home / 'outside').write_text('do not copy')
            with self.assertRaises(ValueError):
                test_v2.Runtime.start(self, propose=['link/outside'])
        self.launch.assert_not_called()

    def test_outdated_editor_cannot_create_a_patch(self):
        self.start()

        def change(number):
            if number == 2:
                current = store.snapshot(self.project, 'demo')
                engine.send(
                    self.project,
                    'demo',
                    'message',
                    current['last_seq'],
                    'do not change',
                )

        self.hook = change
        out = self.run_steps(
            '1 a\nSDD EDIT', edit('Old', 'New'), test_v2.DRAFT, 'stop\nSDD BLOCKED'
        )
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['proposal']['changes'])
        self.assertEqual(['a.md'], out['pending_edits'])
        self.assertNotIn('diff', out['proposal'])

    def test_direct_copy_mutation_does_not_approve(self):
        self.start()

        def tamper(number):
            if number == 4:
                (self.trees[number][0] / 'a.md').write_text('tampered')

        self.hook = tamper
        out = self.run_steps(
            '1 a\nSDD EDIT',
            edit('Old', 'New'),
            test_v2.DRAFT,
            test_v2.OK,
            'need check\nSDD BLOCKED',
        )
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertNotIn('diff', out['proposal'])
        self.assertEqual(b'user draft\r\nOld\r\n', (self.project / 'a.md').read_bytes())

    def test_replacements_are_atomic_and_preserve_whitespace(self):
        def block(old, new):
            return edit(old, new).removeprefix('source.md\n').removesuffix('\nSDD PATCH')

        self.assertEqual(
            '  x\nD\n',
            proposals.replace('A\nB\nD\n', block('A', '  x') + '\n' + block('B', '')),
        )
        for before, body in [
            ('a\na\na', block('a\na', 'x')),
            ('a\na', block('a', 'x')),
            ('ab', block('a', 'x')),
            ('a\nb', block('a\nb', 'c') + '\n' + block('b', 'd')),
            ('a', block('a', 'new') + '\nnot a block'),
            ('a', block('a', '')),
        ]:
            with self.assertRaises(ValueError):
                proposals.replace(before, body)

    def test_mcp_preflight_and_queued_siblings_keep_one_base(self):
        server = Server(self.project, True, True)
        for name in ('a.md', 'b.md', 'note.md'):
            (self.project / name).write_text(name)
        opts = {
            'key': 'demo',
            'goal': 'prepare',
            'criteria': ['cite note'],
            'propose': ['a.md', 'b.md'],
            'references': ['note.md'],
            'preflight': 'available?',
            'jobs': 1,
        }
        with patch(
            'v2.mcp.start',
            side_effect=lambda project, wait_ready, **kw: engine.start(project, **kw),
        ):
            server.call('v2_run', opts)
        out = self.run_steps(
            'present\nSDD PROCEED',
            '1 first\n2 second\nSDD EDIT',
            edit('a.md', 'First'),
            edit('b.md', 'Second'),
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual('present', out['preflight_result'])
        self.assertEqual(self.trees[3][1], self.trees[4][1])
        self.assertEqual(b'First', self.trees[5][1]['a.md'])
        self.assertEqual(b'Second', self.trees[5][1]['b.md'])
        self.assertEqual(
            'ready',
            server.call('v2_status', {'key': 'demo', 'report': True})['proposal']['status'],
        )
        with self.assertRaises(ValueError):
            engine.start(self.project, **{**opts, 'propose': ['a.md']})
        (self.path / 'inputs.json').write_bytes(b'{}')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)

    def test_short_budget_and_malformed_mcp_do_not_start(self):
        for args in [
            {'references': ['x']},
            {'propose': ['a.md'], 'turns': 3},
            {'propose': 'a.md'},
            {'propose': ['a.md'], 'references': 'b.md'},
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                test_v2.Runtime.start(self, **args)
        self.launch.assert_not_called()

    def test_patch_for_nested_dirty_utf8_and_untracked_file(self):
        tree = self.project / 'sub'
        tree.mkdir()

        def git(*args):
            return subprocess.check_output(['git', '-C', str(tree), *args])

        git('init', '-q')
        tracked = tree / 'пример 1.md'
        tracked.write_bytes(b'one\n')
        git('add', '.')
        git(
            '-c',
            'user.name=Test',
            '-c',
            'user.email=test@example.org',
            'commit',
            '-qm',
            'base',
        )
        tracked.write_bytes(b'staged\n')
        git('add', '.')
        tracked.write_bytes(b'staged\ndirty\n')
        (tree / 'untracked.md').write_bytes(b'draft')
        before = (git('diff'), git('diff', '--cached'), git('status', '--short'))
        test_v2.Runtime.start(self, propose=['sub/пример 1.md', 'sub/untracked.md'])
        out = self.run_steps(
            '1 edit\n2 edit\nSDD EDIT',
            edit('dirty', 'fixed'),
            edit('draft', 'ready'),
            test_v2.DRAFT,
            test_v2.OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual(before, (git('diff'), git('diff', '--cached'), git('status', '--short')))
        self.assertEqual(b'draft', (tree / 'untracked.md').read_bytes())
        self.assertNotIn('sub/.git/config', self.trees[1][1])
        subprocess.run(
            ['git', 'apply', '--check', '-'],
            input=out['proposal']['diff'].encode(),
            cwd=self.project,
            check=True,
        )
