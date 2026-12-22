"""Author and reviewer use distinct short-lived copies. No GigaCode or real project."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

import test_v2
from test_native_agents import child, event, launch, lines, task
from test_v2 import DRAFT, OK
from test_v2_proposals import edit
from v2 import cli, engine, mcp, store
from v2.handoff import handoff

A = 'docs/Первый файл.md'
B = 'docs/second.md'
REF = 'sources/terms.md'


class NativeEdit(unittest.TestCase):
    mock = test_v2.Runtime.mock

    def setUp(self):
        test_v2.Runtime.setUp(self)
        self.mock(Path, 'home', return_value=self.home)
        self.originals = {
            A: 'local draft\r\nOld\r\n',
            B: 'two',
            REF: 'source',
            'AGENTS.md': 'rules',
            'docs/GIGACODE.md': 'more rules',
            '.gigacode/settings.json': 'private project settings',
            'outside.md': 'not selected',
        }
        for name, content in self.originals.items():
            dest = self.project / name
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(content.encode())
        self.guides = []
        self.rules = []
        self.modes = []
        self.copies = []
        self.roots = []
        self.serial = 0

    def tearDown(self):
        for root in self.roots:
            self.assertFalse(root.exists())
        for name, text in self.originals.items():
            self.assertEqual(text.encode(), (self.project / name).read_bytes(), name)

    def session(self, executable, cwd, prompt, path, **kwargs):
        guide, encoded = prompt.rsplit('\n', 1)
        packet = json.loads(encoded)
        if not packet.get('native'):
            return test_v2.Runtime.session(self, executable, cwd, prompt, path, **kwargs)
        self.serial += 1
        number = int(path.name.split('-')[-1])
        step = self.script[number]
        text, actions, *modes = (step, {}) if isinstance(step, str) else step
        self.guides.append(guide)
        self.calls.append(packet)
        self.modes.append(kwargs['approval_mode'])
        self.roots.append(cwd)
        prefs = cwd / '.gigacode/settings.json'
        self.rules.append(json.loads(prefs.read_text()) if prefs.exists() else None)
        self.copies.append(
            {n: Path(p).read_bytes().decode() for n, p in packet['read_paths'].items()}
        )
        path.mkdir()
        (path / 'prompt.txt').write_text(prompt)
        sid = 'same' if 'reuse' in modes else f'native-test-{self.serial}'
        rows = [event('system', subtype='init', permission_mode=kwargs['approval_mode'])]
        denials = []
        if packet['role'] == 'review' and 'proposal' in packet and 'no-attachments' not in modes:
            for label in ('brief_file', 'summary_file'):
                name = packet['proposal'][label]
                rows += [
                    event(
                        'assistant',
                        {
                            'type': 'tool_use',
                            'id': label,
                            'name': 'read_file',
                            'input': {'file_path': packet['read_paths'][name]},
                        },
                    ),
                    event(
                        'user',
                        {
                            'type': 'tool_result',
                            'tool_use_id': label,
                            'content': self.copies[-1][name],
                        },
                    ),
                ]
        if 'explore' in modes:
            rows += [
                event('assistant', launch('a', bridge=True)),
                task('a'),
                event(
                    'user',
                    {'type': 'tool_result', 'tool_use_id': 'a', 'content': 'started'},
                ),
                task('a', 'completed'),
            ]
            folder = self.home / '.gigacode/projects/project/subagents' / sid
            folder.mkdir(parents=True)
            (folder / 'agent-Explore-a.jsonl').write_text(lines(child(str(cwd / REF))))
        for n, (name, new) in enumerate(actions.items()):
            ident = f'call-{n}'
            args = {'file_path': str(cwd / name)}
            call = {'type': 'tool_use', 'name': 'edit', 'id': ident, 'input': args}
            if 'bridge' in modes:
                call.update(name='tool_call', input={'name': 'edit', 'arguments': args})
            rows.append(event('assistant', call))
            if new is None:
                denials.append({'tool_name': 'edit', 'tool_use_id': ident, 'tool_input': args})
            else:
                (cwd / name).write_bytes(new.encode())
            rows.append(
                event(
                    'user',
                    {
                        'type': 'tool_result',
                        'tool_use_id': ident,
                        'is_error': new is None,
                        'content': 'non-interactive mode cannot prompt'
                        if new is None
                        else 'updated',
                    },
                )
            )
        if 'outside' in modes:
            rows += [
                event(
                    'assistant',
                    {'type': 'tool_use', 'name': 'write_file', 'id': 'outside', 'input': {}},
                ),
                event('user', {'type': 'tool_result', 'tool_use_id': 'outside', 'content': 'ok'}),
            ]
        if 'rewrite' in modes:
            allowed = self.rules[-1]['permissions']['allow']
            prefs.write_text(json.dumps({'version': 4, 'permissions': {'allow': allowed[::-1]}}))
        if 'format' in modes:
            prefs.write_text(json.dumps(self.rules[-1]))
        if self.hook:
            self.hook(number, cwd)
        if 'truncated' not in modes:
            rows.append(event('result', subtype='success', result=text, permission_denials=denials))
        (path / 'stdout.jsonl').write_text(lines([dict(row, session_id=sid) for row in rows]))
        return {'returncode': 0, 'timed_out': False, 'cancelled': False}

    def start(self, key='demo', **kw):
        options = {
            'goal': 'goal',
            'criteria': ['criterion'],
            'native_edit': [A, B],
            'references': [REF],
            'turns': 3,
        }
        return engine.start(self.project, key, **(options | kw))

    def run_group(self, *steps, key='demo'):
        path = store.folder(self.project, key)
        _, state = store.load(path)
        self.script = dict(enumerate(steps, state['count'] + 1))
        engine.worker(self.project, key, state['binding'], state['generation'])
        return store.snapshot(self.project, key, report=True)

    def test_related_changes_use_one_writer_and_review_the_actual_revision(self):
        self.start(allow_agent=True)
        plan = 'Вводная.\n1? два файла, со ссылками.\nSDD APPROVE'
        answer = 'Обоснование с произвольной разметкой.\nSDD PATCH'
        changed = {A: 'local draft\r\nNew\r\n', B: 'новый текст'}
        out = self.run_group((plan, {}, 'explore'), (answer, changed, 'rewrite'), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(out['answer'], answer)
        self.assertEqual(['plan', 'default', 'plan'], self.modes)
        self.assertEqual(
            {'control': 'plan', 'edit': 'default', 'review': 'plan'},
            out['boundaries']['approval_modes'],
        )
        self.assertFalse(out['boundaries']['project_writes_authorized'])
        self.assertEqual(
            [
                {'permissions': {'allow': ['Agent']}},
                {'permissions': {'allow': [f'Edit(./{A})', f'Edit(./{B})']}},
                None,
            ],
            self.rules,
        )
        self.assertEqual(3, len(set(self.roots)))
        self.assertEqual(['control', 'edit', 'review'], [c['role'] for c in self.calls])
        self.assertEqual(1, out['execution']['native']['saved_journals'])
        self.assertEqual(1, out['execution']['edit_sessions'])
        self.assertEqual({A: 2, B: 2}, out['proposal']['versions'])
        self.assertEqual('ready', out['proposal']['status'])
        for packet, files in zip(self.calls, self.copies):
            self.assertNotIn('outside.md', files)
            self.assertNotIn('.gigacode/settings.json', files)
            self.assertEqual('more rules', files['docs/GIGACODE.md'])
            self.assertEqual(packet['role'] == 'edit', packet['boundaries']['writes_authorized'])
            if packet['role'] == 'edit':
                self.assertEqual(plan, packet['planner']['text'])
            if packet['role'] in ('edit', 'review'):
                self.assertEqual('private answer', files[packet['saved_answers'][0]['file']])
        self.assertNotIn('<<<<<<< SEARCH', self.guides[1])
        self.assertNotIn('SDD EDIT', self.guides[0])
        self.assertIn('контрпример', self.guides[-1])
        self.assertIn('planner.native', self.guides[-1])
        review = self.calls[-1]
        for name, text in changed.items():
            self.assertEqual(text, self.copies[-1][name])
            self.assertEqual(
                self.originals[name],
                self.copies[-1][review['proposal']['originals'][name]],
            )
        for field, name, content in (
            ('planner', 'brief_file', plan),
            ('candidate', 'summary_file', answer),
        ):
            self.assertNotIn('text', review[field])
            self.assertNotIn(content.splitlines()[0], json.dumps(review, ensure_ascii=False))
            self.assertEqual(content, self.copies[-1][review[field][name]])
        self.assertNotIn('private answer', json.dumps(review))
        attempt = out['execution']['attempts'][-1]
        self.assertEqual('file', attempt['brief_delivery'])
        self.assertEqual('file', attempt['summary_delivery'])
        self.assertEqual(review['candidate']['revision'], out['proposal']['revision'])
        self.assertEqual(review['proposal']['diff'], out['proposal']['diff'])
        self.assertEqual('permissions_unchanged', review['candidate']['editor_settings'])
        self.assertNotIn('private answer', json.dumps(out))
        self.assertNotIn('_updates', json.dumps(out))
        self.assertNotIn('diff', handoff(self.project, 'demo')['proposal'])
        export = cli.download(out)
        tree = shutil.copytree(self.project, self.home / 'apply')
        subprocess.run(
            ['git', 'apply', '-'],
            cwd=tree,
            input=Path(export['patch']).read_bytes(),
            check=True,
        )
        for name, text in changed.items():
            self.assertEqual(text.encode(), (tree / name).read_bytes())

    def test_rework_keeps_other_files_and_includes_originals_and_delta(self):
        self.start(turns=6)
        out = self.run_group(
            'plan',
            ('draft', {A: 'one', B: 'two revised'}, 'bridge'),
            'fix only b\nSDD REVISE',
            'plan correction',
            ('fixed', {B: 'last'}, 'format'),
            OK,
        )
        self.assertTrue(out['review_passed'])
        self.assertEqual({A: 2, B: 5}, out['proposal']['versions'])
        self.assertEqual('one', self.copies[4][A])
        self.assertEqual('two revised', self.copies[4][B])
        self.assertEqual('reformatted', out['execution']['attempts'][4]['editor_settings'])
        review = self.calls[-1]
        self.assertEqual([B], review['proposal']['since_review']['files'])
        self.assertEqual(5, review['candidate']['id'])
        self.assertEqual(4, review['planner']['id'])
        self.assertEqual(2, out['findings'][0]['target'])
        self.assertNotIn('two revised', out['proposal']['diff'])
        self.assertIn(
            'two revised',
            self.copies[-1][review['proposal']['since_review']['diff_file']],
        )
        self.assertIn('fix only b', json.dumps(self.calls[4]))
        (self.path / 'edit-2.json').write_text(json.dumps({A: 'one', B: 'tampered'}))
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)

    def test_denied_is_one_attempt_and_partial_diff_can_be_reviewed_after_answer(self):
        self.start(turns=6)
        out = self.run_group(
            'plan', ('permission denied', {A: 'done', B: None}), 'clarify\nSDD ASK'
        )
        self.assertEqual('question', out['status'])
        self.assertEqual('unreviewed', out['proposal']['status'])
        self.assertNotIn('patch', cli.download(out))
        candidate = self.calls[2]['candidate']
        self.assertEqual({A: 2}, out['proposal']['versions'])
        self.assertEqual(['returned', 'denied'], [c['result'] for c in candidate['edit_calls']])
        self.assertIn('+done', self.calls[2]['proposal']['diff'])
        self.assertEqual(['edit'], out['execution']['incidents'][0]['denied'])
        engine.send(self.project, 'demo', 'answer', out['last_seq'], text='keep b unchanged')
        result = self.run_group('keep b', ('no further changes', {}), OK)
        self.assertTrue(result['review_passed'])
        self.assertEqual('done', self.copies[4][A])
        self.assertEqual({A: 2}, result['proposal']['versions'])
        self.assertEqual('keep b unchanged', self.calls[-1]['messages'][-1]['text'])

    def test_no_change_does_not_fabricate_a_patch(self):
        self.start()
        out = self.run_group('plan', ('nothing required', {}), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual('no_changes', out['proposal']['status'])
        self.assertNotIn('patch', cli.download(out))

    def test_denial_with_successful_exit_reaches_reviewer_without_changes(self):
        self.start(native_edit=[A])
        out = self.run_group('plan', ('no permission', {A: None}), 'what next?\nSDD ASK')
        self.assertEqual('question', out['status'])
        candidate = self.calls[-1]['candidate']
        self.assertTrue(candidate['complete'])
        self.assertEqual('denied', candidate['edit_calls'][0]['result'])
        self.assertEqual({}, candidate['outputs'])
        self.assertEqual('', self.calls[-1]['proposal']['diff'])
        self.assertNotIn('patch', cli.download(out))

    def test_successful_unrelated_tool_rejects_even_valid_edits(self):
        self.start()
        out = self.run_group('plan', ('ok', {A: 'valid'}, 'outside'))
        self.assertEqual('blocked', out['status'])
        self.assertEqual(['outside'], out['execution']['attempts'][1]['outside_editor_scope'])
        self.assertEqual({}, out['proposal']['versions'])
        self.assertNotIn('patch', cli.download(out))

    def test_lost_terminal_or_reused_session_cannot_publish_a_file(self):
        for case in ('truncated', 'reuse'):
            with self.subTest(case=case):
                self.start(case, turns=3)
                out = self.run_group(
                    ('first', {}, 'reuse'),
                    ('invalid', {B: 'wrong'}, case),
                    'new plan',
                    key=case,
                )
                self.assertFalse(out['review_passed'])
                self.assertEqual({}, out['proposal']['versions'])
                self.assertEqual('two', self.copies[-1][B])
                self.assertNotIn('patch', cli.download(out))

    def test_incomplete_review_retries_only_review(self):
        self.start(turns=4)
        out = self.run_group('plan', ('one', {A: 'done'}), 'maybe', OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(['control', 'edit', 'review', 'review'], [p['role'] for p in self.calls])
        self.assertEqual('maybe', self.calls[3]['preliminary'])
        self.assertEqual(self.calls[2]['candidate'], self.calls[3]['candidate'])

    def test_reject_mixed_batch_outside_scope_and_never_export(self):
        self.start()
        out = self.run_group('plan', ('claimed success', {A: 'ok', REF: 'outside'}))
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertTrue(out['execution']['attempts'][1]['rejected_copy'])
        self.assertEqual({}, out['proposal']['versions'])
        self.assertNotIn('patch', cli.download(out))
        self.assertFalse(list(self.path.glob('edit-*.json')))

    def test_untrusted_changes_are_not_promoted(self):
        changes = {
            'without-call': lambda c: (c / B).write_text('unobserved'),
            'extra': lambda c: (c / 'unknown.md').write_text('new'),
            'link': lambda c: (c / 'other').symlink_to(c / A),
            'hardlink': lambda c: os.link(c / B, c / 'hardcopy'),
            'rules': lambda c: (c / 'AGENTS.md').write_text('new'),
            'delete': lambda c: (c / REF).unlink(),
            'settings': lambda c: (c / '.gigacode/settings.json').write_text(
                '{"permissions":{"allow":["Edit"]}}'
            ),
            'absent-prefs': lambda c: (c / '.gigacode/settings.json').unlink(),
            'duplicate-prefs': lambda c: (c / '.gigacode/settings.json').write_text(
                '{"permissions": {}, "permissions":{}}'
            ),
            'binary': lambda c: (c / B).write_bytes(b'\0\x80'),
        }
        for name, mutate in changes.items():
            with self.subTest(name=name):
                self.start(name)
                self.hook = lambda n, c, mutate=mutate: mutate(c) if n == 2 else None
                out = self.run_group('plan', ('draft', {A: 'allowed'}), key=name)
                self.assertEqual('blocked', out['status'])
                self.assertFalse(out['review_passed'])
                self.assertEqual({}, out['proposal']['versions'])
                self.assertTrue(out['warnings'])

    def test_real_tool_error_alone_does_not_authorize_a_postimage(self):
        self.start()
        self.hook = lambda n, c: (c / A).write_text('no') if n == 2 else None
        out = self.run_group('plan', ('attempted', {A: None}))
        self.assertTrue(out['execution']['attempts'][1]['rejected_copy'])
        self.assertEqual('blocked', out['status'])
        self.assertEqual({}, out['proposal']['versions'])

    def test_live_change_during_review_marks_patch_stale(self):
        self.start()

        def change(n, c):
            if n == 3:
                self.originals[REF] = 'later version'
                (self.project / REF).write_text('later version')

        self.hook = change
        out = self.run_group('plan', ('updated', {B: 'change'}), OK)
        self.assertEqual('stale', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertNotIn('patch', cli.download(out))
        self.assertEqual('source', self.copies[-1][REF])

    def test_message_while_editing_discards_superseded_batch(self):
        self.start(turns=5)

        def interrupt(n, c):
            if n == 2:
                seq = store.snapshot(self.project, 'demo')['last_seq']
                engine.send(self.project, 'demo', 'message', seq, 'keep a, change b')

        self.hook = interrupt
        out = self.run_group(
            'plan', ('first', {A: 'wrong'}), 'revise', ('second', {B: 'right'}), OK
        )
        self.assertTrue(out['review_passed'])
        self.assertTrue(out['execution']['attempts'][1]['superseded'])
        self.assertEqual({B: 4}, out['proposal']['versions'])
        self.assertEqual(self.originals[A], self.copies[2][A])
        self.assertNotIn('wrong', out['proposal']['diff'])

    def test_preflight_does_not_get_permissions(self):
        self.start(turns=4, preflight='check', allow_agent=True)
        out = self.run_group('ready\nSDD PROCEED', 'plan', ('draft', {A: 'done'}), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(['plan', 'plan', 'default', 'plan'], self.modes)
        self.assertIsNone(self.rules[0])
        self.assertEqual(1, out['preflight_id'])

    def test_invalid_paths_and_implicit_grants_rejected_before_launch(self):
        for names in (
            [],
            ['../x'],
            ['.gigacode/settings.json'],
            ['AGENTS.md'],
            [A, A.upper()],
            ['a*'],
            ['a[1]'],
            ['a)'],
            ['folder/{x,y}'],
            ['./a'],
            ['a?'],
        ):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.start(native_edit=names)
        for opts in (
            {'turns': 2},
            {'turns': 3, 'preflight': 'check'},
            {'propose': [B]},
            {'native': True},
            {'read_tasks': ['other']},
            {'from_proposal': 'demo'},
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.start(**opts)
        with self.assertRaises(ValueError):
            mcp.call(
                self.project,
                'v2_run',
                {'key': 'hidden', 'goal': 'goal', 'criteria': ['c'], 'native_edit': [B]},
            )
        self.launch.assert_not_called()

    def test_native_revision_requires_fresh_explicit_permissions(self):
        self.start(allow_agent=True)
        out = self.run_group('plan', ('first', {A: 'one', B: 'revision'}), OK)
        self.assertTrue(out['review_passed'])
        state_bytes = (self.path / 'state.json').read_bytes()
        opts = {'source': 'demo', 'feedback': 'review a', 'turns': 3}
        for name, extra in [('implicit', {}), ('broad', {'native_edit': [REF]})]:
            with self.assertRaises(ValueError):
                engine.revise(self.project, name, **opts, **extra)
        engine.revise(self.project, 'new', native_edit=[A], **opts)
        self.calls.clear()
        result = self.run_group('check', ('done', {A: 'new version'}), OK, key='new')
        self.assertTrue(result['review_passed'])
        self.assertEqual([B], result['proposal']['inherited'])
        self.assertEqual(
            [None, {'permissions': {'allow': [f'Edit(./{A})']}}, None], self.rules[-3:]
        )
        self.assertEqual('first', self.calls[0]['previous_answer'])
        self.assertEqual('verified', self.calls[0]['previous_review'])
        self.assertNotIn('SDD FETCH', self.guides[-2])
        self.assertIn('SDD FETCH', self.guides[-1])
        self.assertEqual(state_bytes, (self.path / 'state.json').read_bytes())

    def test_seed_from_verified_legacy_proposal_keeps_frozen_edits(self):
        engine.start(
            self.project,
            'old',
            goal='old',
            criteria=['proof'],
            propose=[A, B],
            references=[REF],
            turns=4,
        )
        old = self.run_group('2 change\nSDD EDIT', edit('two', 'carry'), DRAFT, OK, key='old')
        self.assertTrue(old['review_passed'])
        base = store.folder(self.project, 'old')
        original = {p: p.read_bytes() for p in base.rglob('*') if p.is_file()}
        self.calls.clear()
        with self.assertRaises(ValueError):
            self.start('bad', from_proposal='old', native_edit=[REF])
        opts = {'native_edit': [A], 'from_proposal': 'old', 'references': []}
        self.start(**opts)
        out = self.run_group('check both', ('done', {A: 'corrected'}), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual('carry', self.copies[0][B])
        self.assertIn(REF, self.copies[-1])
        self.assertEqual('two', self.copies[-1][self.calls[-1]['proposal']['originals'][B]])
        self.assertEqual(old['proposal']['revision'], out['seed_proposal']['revision'])
        self.assertEqual([B], out['proposal']['inherited'])
        self.assertEqual([A], self.calls[-1]['proposal']['since_review']['files'])
        self.assertIn('+carry', out['proposal']['diff'])
        self.assertIn('+corrected', out['proposal']['diff'])
        self.assertEqual('reviewed', self.start(**opts)['status'])
        for p, content in original.items():
            self.assertEqual(content, p.read_bytes())
        (self.project / REF).write_text('changed')
        self.originals[REF] = 'changed'
        with self.assertRaisesRegex(ValueError, 'изменились'):
            self.start('stale', **opts)

    def test_seed_protects_unchanged_inherited_files(self):
        self.start()
        self.run_group('plan', ('first', {B: 'carry'}), OK)
        self.start('new', from_proposal='demo', native_edit=[A])
        out = self.run_group('check', ('draft', {A: 'ok', B: 'out of scope'}), key='new')
        self.assertEqual('blocked', out['status'])
        self.assertEqual([B], out['proposal']['inherited'])
        self.assertNotIn('patch', cli.download(out))

    def test_references_from_carries_names_only(self):
        self.start(allow_agent=True)
        self.run_group('plan', ('first', {A: 'carry', B: 'proposal'}), OK)
        self.start('new', references_from='demo', native_edit=[B], references=[])
        out = self.run_group('plan', ('draft', {B: 'update'}), OK, key='new')
        self.assertTrue(out['review_passed'])
        self.assertEqual([A, REF], out['boundaries']['references'])
        self.assertEqual(self.originals[A], self.copies[-1][A])
        self.assertEqual('two', self.copies[-2][B])
        self.assertIsNone(self.rules[-3])
        self.assertNotIn('seed_proposal', out)
