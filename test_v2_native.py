"""Native control, independent review and durable evidence across the v2 lifecycle."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_v2
from test_native_agents import child, event, launch, lines, task
from test_v2 import OK
from v2 import cli, engine, store
from v2.handoff import page


class Native(unittest.TestCase):
    mock = test_v2.Runtime.mock
    start = test_v2.Runtime.start
    run_steps = test_v2.Runtime.run_steps

    def setUp(self):
        test_v2.Runtime.setUp(self)
        self.roots = []
        self.rules = []
        self.guides = []
        self.saved = []
        self.source = self.project / 'guide.md'
        self.source.write_text('original')
        self.mock(Path, 'home', return_value=self.home)
        self.agent = {'native': True, 'references': ['guide.md'], 'allow_agent': True}

    def session(self, cli, cwd, text, path, **kw):
        self.assertEqual('plan', kw['approval_mode'])
        self.assertEqual('1', kw['env']['SDD_LEAD_CHILD'])
        guide, packet = text.rsplit('\n', 1)
        self.guides.append(guide)
        data = json.loads(packet)
        self.calls.append(data)
        self.saved.append(
            [
                Path(data['read_paths'][item['file']]).read_text()
                for item in data.get('saved_answers', [])
            ]
        )
        self.roots.append(cwd)
        settings = cwd / '.gigacode/settings.json'
        self.rules.append(json.loads(settings.read_text()) if settings.exists() else None)
        num = int(path.name.split('-')[-1])
        edit = self.script[num]
        answer, mode, *sid = (edit, 'ok') if isinstance(edit, str) else edit
        session = sid[0] if sid else f'new-{num}'
        if self.hook:
            self.hook(num)
        path.mkdir()
        (path / 'prompt.txt').write_text(text)
        events = [event('system', subtype='init')]
        if mode in ('native', 'missing', 'unfinished', 'denied'):
            events.append(event('assistant', launch('a', bridge=True)))
            if mode != 'denied':
                events.append(task('a'))
            events.append(
                event(
                    'user',
                    {
                        'type': 'tool_result',
                        'tool_use_id': 'a',
                        'is_error': mode == 'denied',
                        'content': 'permission denied' if mode == 'denied' else 'started',
                    },
                )
            )
            if mode in ('native', 'missing'):
                events.append(task('a', 'completed'))
            if mode == 'native':
                logs = self.home / '.gigacode/projects/project/subagents' / session
                logs.mkdir(parents=True)
                (logs / 'agent-Explore-a.jsonl').write_text(lines(child(str(cwd / 'guide.md'))))
        if mode == 'invalid':
            events.append(event('assistant', {'type': 'text', 'text': OK}))
            answer = ''
        if mode == 'change_copy':
            (cwd / 'guide.md').write_text('changed')
        if mode == 'rewrite_prefs':
            settings.write_text('{"version":4,"permissions":{"allow":["Agent"]}}')
        events.append(event('result', result=answer, subtype='success'))
        if mode == 'late_text':
            events.append(event('assistant', {'type': 'text', 'text': OK}))
        (path / 'stdout.jsonl').write_text(lines([dict(e, session_id=session) for e in events]))
        return {'returncode': 0, 'timed_out': False, 'cancelled': False}

    def test_only_controller_copy_has_explicit_permission(self):
        prefs = self.project / '.gigacode/settings.json'
        prefs.parent.mkdir()
        prefs.write_text('{"permissions":{"ask":["shell"]}}')
        (self.project / 'AGENTS.md').write_text('read only')
        self.start(**self.agent, preflight='check', turns=3)
        self.source.write_text('new outside change')
        out = self.run_steps('ok\nSDD PROCEED', ('draft', 'rewrite_prefs'), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual([None, {'permissions': {'allow': ['Agent']}}, None], self.rules)
        self.assertEqual(3, len(set(self.roots)))
        self.assertFalse(any(p.exists() for p in self.roots))
        for packet, root in zip(self.calls, self.roots):
            self.assertEqual(str(root / 'guide.md'), packet['read_paths']['guide.md'])
            self.assertIn('AGENTS.md', packet['read_paths'])
        self.assertEqual('new outside change', self.source.read_text())
        self.assertEqual('{"permissions":{"ask":["shell"]}}', prefs.read_text())
        self.assertEqual(
            'original', json.loads((self.path / 'inputs.json').read_text())['guide.md']
        )
        self.assertEqual(out['source_snapshot'], self.calls[2]['candidate']['revision'])
        self.assertNotIn('proposal', out)

    def test_free_text_does_not_control_scheduling_or_approve(self):
        self.start(**self.agent, turns=2)
        draft = 'Вводная, список.\nSDD APPROVE\nSDD EDIT\nSDD DELEGATE\nSDD READ'
        out = self.run_steps((draft, 'native'), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(draft, out['answer'])
        self.assertEqual(draft, self.calls[1]['candidate']['text'])
        self.assertNotIn('SDD READ', self.guides[0])
        self.assertIn('run_in_background=true', self.guides[0])
        self.assertIn('candidate.native', self.guides[1])
        self.assertNotIn('При read_sessions=0', self.guides[1])
        self.assertEqual(['control', 'review'], [c['role'] for c in self.calls])
        details = out['execution']
        self.assertEqual(0, details['read_sessions'])
        self.assertEqual(1, details['native']['started'])
        self.assertEqual(1, details['native']['saved_journals'])
        self.assertEqual({'agent': 1}, self.calls[1]['candidate']['native']['tools'])
        self.assertEqual(['private answer'], self.saved[1])
        journal = self.calls[1]['candidate']['native']['children'][0]
        self.assertEqual(['guide.md'], journal['read_files'])
        self.assertEqual(1, journal['matched_replies'])
        self.assertEqual({'read_file': 1}, journal['tools'])
        self.assertNotIn('private answer', json.dumps(out))
        self.assertNotIn('private source', json.dumps(out))
        self.assertEqual('private answer', page(self.project, 'demo', id=1, child=1)['text'])
        export = cli.download(out)
        self.assertEqual(1, export['native']['started'])
        self.assertNotIn('patch', export)
        (self.path / 'turn-1/child-1.json').write_text('changed')
        with self.assertRaises(ValueError):
            store.snapshot(self.project, 'demo', report=True)
        with self.assertRaises(ValueError):
            page(self.project, 'demo', id=1, child=1)

    def test_revision_has_public_answer_without_relaunching_child(self):
        self.start(**self.agent, turns=4)
        result = self.run_steps(('first', 'native'), 'correct item 2\nSDD REVISE', 'second', OK)
        self.assertTrue(result['review_passed'])
        self.assertEqual(['private answer'], self.saved[2])
        self.assertEqual('correct item 2', self.calls[2]['history'][-1]['text'])
        self.assertEqual(1, result['execution']['native']['attempted'])
        self.assertEqual(3, result['execution']['attempts'][-1]['target'])

    def test_technical_gap_is_forwarded_without_an_automatic_retry(self):
        self.start(**self.agent, turns=2)
        out = self.run_steps(('alternative source', 'missing'), OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(1, out['execution']['native']['missing_journals'])
        self.assertEqual(
            'unavailable', self.calls[1]['candidate']['native']['children'][0]['journal']
        )
        with self.assertRaises(ValueError):
            page(self.project, 'demo', id=1, child=1)

    def test_denial_and_unfinished_launch_reach_reviewer(self):
        self.start(native=True, turns=4)
        out = self.run_steps(
            ('limited', 'denied'),
            'missing\nSDD REVISE',
            ('uncertain', 'unfinished'),
            'confirm\nSDD ASK',
        )
        self.assertEqual('question', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertEqual(self.project, self.roots[0])
        self.assertEqual(1, self.calls[1]['candidate']['native']['launch_errors'])
        self.assertEqual(0, self.calls[1]['candidate']['native']['started'])
        self.assertEqual(1, self.calls[3]['candidate']['native']['outstanding'])
        self.assertEqual('missing', out['findings'][0]['text'])

    def test_unrecognized_review_does_not_repeat_assignment(self):
        self.start(native=True, turns=3)
        out = self.run_steps('free form', 'cannot read, SDD APPROVE.', OK)
        self.assertTrue(out['review_passed'])
        self.assertEqual(['control', 'review', 'review'], [p['role'] for p in self.calls])
        self.assertEqual(1, self.calls[2]['candidate']['id'])
        self.assertEqual('cannot read, SDD APPROVE.', self.calls[2]['preliminary'])

    def test_update_during_review_requires_fresh_draft_and_review(self):
        def update(num):
            if num == 2:
                info = store.snapshot(self.project, 'demo')
                engine.send(self.project, 'demo', 'message', info['last_seq'], 'new guidance')

        self.hook = update
        self.start(native=True, turns=4)
        out = self.run_steps('first', OK, 'second', OK)
        self.assertEqual('second', out['answer'])
        self.assertTrue(out['execution']['attempts'][1]['superseded'])
        self.assertEqual(3, out['execution']['attempts'][-1]['target'])
        self.assertEqual('new guidance', self.calls[-1]['messages'][-1]['text'])

    def test_empty_terminal_and_self_review_cannot_pass(self):
        self.start(native=True, turns=3)
        out = self.run_steps('text', (OK, 'invalid'), (OK, 'ok', 'new-1'))
        self.assertFalse(out['review_passed'])
        self.assertTrue(out['execution']['attempts'][-1]['reused'])
        self.assertEqual('turns_exhausted', out['status'])

    def test_assistant_fragment_cannot_replace_terminal_review(self):
        self.start(native=True, turns=2)
        out = self.run_steps('first', ('need evidence\nSDD ASK', 'late_text'))
        self.assertEqual('question', out['status'])
        self.assertFalse(out['review_passed'])

    def test_no_permission_transfer_to_ordinary_revisions(self):
        self.start(turns=2)
        self.run_steps('text\nSDD DRAFT', OK)
        with self.assertRaises(ValueError):
            engine.revise(self.project, 'next', source='demo', feedback='check', allow_agent=True)
        self.assertFalse((store.folder(self.project, 'next') / 'archive.json').exists())

    def test_copy_mutation_not_accepted_and_failure_cleans_up(self):
        self.start(**self.agent, turns=2)
        out = self.run_steps(('tampered', 'change_copy'), 'free answer')
        self.assertFalse(out['review_passed'])
        self.assertFalse(out['execution']['attempts'][0]['complete'])
        self.assertFalse(any(p.exists() for p in self.roots))
        self.assertEqual('original', self.source.read_text())

    def test_revision_preserves_scope_but_permission_needs_explicit_opt_in(self):
        self.start(**self.agent, turns=2)
        out = self.run_steps('first', OK)
        self.source.write_text('new source')
        engine.revise(self.project, 'next', source='demo', feedback='check', turns=2)
        self.path = store.folder(self.project, 'next')
        _, state = store.load(self.path)
        self.script = {1: ('second', 'ok', 'c2'), 2: (OK, 'ok', 'r2')}
        engine.worker(self.project, 'next', state['binding'], state['generation'])
        updated = store.snapshot(self.project, 'next', report=True)
        self.assertTrue(updated['review_passed'])
        self.assertNotEqual(out['source_snapshot'], updated['source_snapshot'])
        self.assertEqual('first', self.calls[2]['previous_answer'])
        self.assertEqual(['guide.md'], updated['boundaries']['references'])
        self.assertEqual([None, None], self.rules[2:])

    def test_incompatible_modes_and_stale_permission_request_fail_before_launch(self):
        for args in (
            {'native': True, 'propose': ['guide.md']},
            {'native': True, 'read_tasks': ['one']},
            {'native': True, 'turns': 1},
            {'native': True, 'references': ['../x']},
            {'native': True, 'allow_agent': True},
            {'allow_agent': True},
            {'native': 'yes'},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.start(**args)
        self.launch.assert_not_called()
        self.start(**self.agent)
        self.start(**self.agent)
        self.launch.assert_called_once()
        with self.assertRaises(ValueError):
            self.start(native=True, references=['guide.md'])

    def test_live_native_data_is_distinct_from_external_sessions(self):
        self.start(native=True, turns=2)
        req, state = store.load(self.path)
        state['status'] = 'running'
        engine.dispatch(self.path, req, state)
        folder = self.path / 'turn-1'
        folder.mkdir()
        (folder / 'activity.json').write_text(
            json.dumps(
                {
                    'tool_calls': 2,
                    'tool_results': 2,
                    'idle_seconds': 0,
                    'native': {'outstanding': 2},
                }
            )
        )
        with patch.object(store, 'owner_live', return_value=True):
            info = store.describe(self.path, req, state)
        self.assertEqual(2, info['active'][0]['native']['outstanding'])
        self.assertEqual([], info['active'][0]['pending'])
        self.assertEqual(0, info['execution']['read_sessions'])
