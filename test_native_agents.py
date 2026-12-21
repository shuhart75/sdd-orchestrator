"""Synthetic stream and child journals. No user documents or GigaCode installation."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from native_agents import NativeTasks
from session_activity import SessionActivity
from v2.native import capture


def launch(key, *, bridge=False):
    args = {'subagent_type': 'Explore', 'run_in_background': True, 'prompt': 'PRIVATE'}
    return {
        'type': 'tool_use',
        'id': key,
        'name': 'tool_call' if bridge else 'agent',
        'input': {'name': 'agent', 'arguments': args} if bridge else args,
    }


def event(kind, *parts, **kwargs):
    return {'type': kind, 'session_id': 'owner', 'message': {'content': list(parts)}, **kwargs}


def task(key, status=None):
    data = {'task_id': 'Explore-' + key, 'tool_use_id': key, 'description': 'PRIVATE'}
    if status:
        data.update(status=status, usage={'tool_uses': 1, 'duration_ms': 300})
    return event('system', subtype='task_notification' if status else 'task_started', data=data)


def child(name):
    return [
        {
            'type': 'assistant',
            'message': {
                'parts': [
                    {'thought': True, 'text': 'private reasoning'},
                    {
                        'functionCall': {
                            'name': 'read_file',
                            'id': 'r',
                            'args': {'file_path': name},
                        }
                    },
                ]
            },
        },
        {
            'type': 'tool_result',
            'message': {
                'parts': [
                    {'functionResponse': {'id': 'r', 'response': {'output': 'private source'}}},
                ]
            },
        },
        {'type': 'assistant', 'message': {'parts': [{'text': 'private answer'}]}},
    ]


def lines(events):
    return ''.join(json.dumps(e) + '\n' for e in events)


class Agents(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        home = patch.object(Path, 'home', return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.logs = self.root / '.gigacode/projects/p/subagents/owner'
        self.logs.mkdir(parents=True)
        self.path = self.logs / 'agent-Explore-a.jsonl'
        self.tasks = NativeTasks()
        self.tasks.observe(event('assistant', launch('a'), launch('b', bridge=True)))

    def test_live_launch_replies_do_not_finish_work(self):
        stream = self.root / 'stdout.jsonl'
        reader = SessionActivity(stream)
        stream.write_text(
            lines(
                [
                    event('assistant', launch('a'), launch('b', bridge=True)),
                    task('b'),
                    task('a'),
                    event(
                        'user',
                        *[
                            {'type': 'tool_result', 'tool_use_id': k, 'content': 'PRIVATE'}
                            for k in 'ab'
                        ],
                    ),
                ]
            )
        )
        snapshot = reader.poll()
        self.assertEqual(0, snapshot['pending_calls'])
        self.assertEqual(2, snapshot['native']['outstanding'])
        self.assertNotIn('PRIVATE', json.dumps(snapshot))
        with stream.open('a') as out:
            out.write(lines([task('b', 'completed')] * 2))
        self.assertEqual(1, reader.poll()['native']['outstanding'])
        with stream.open('a') as out:
            out.write(lines([task('a', 'failed')]))
        data = reader.poll()['native']
        self.assertEqual(0, data['outstanding'])
        self.assertEqual(2, data['peak_outstanding'])
        self.assertEqual({'completed': 1, 'failed': 1}, data['notifications'])

    def test_denial_and_prose_are_not_start_evidence(self):
        for k in 'ab':
            self.tasks.observe(
                event(
                    'user',
                    {
                        'type': 'tool_result',
                        'tool_use_id': k,
                        'is_error': True,
                        'content': 'PRIVATE',
                    },
                )
            )
        self.tasks.observe(event('result', permission_denials=[{'tool_use_id': 'a'}]))
        self.tasks.observe(event('assistant', {'type': 'text', 'text': lines([task('a')])}))
        self.tasks.observe(task('shell'))
        data = self.tasks.summary()
        self.assertEqual((2, 2, 0), (data['attempted'], data['launch_errors'], data['started']))

    def test_wrong_parent_session_pair_and_conflicts(self):
        for ev in (task('a'), task('a'), task('b')):
            self.tasks.observe(ev)
        done = task('b', 'completed')
        self.tasks.observe(dict(done, parent_tool_use_id='nested'))
        self.tasks.observe(dict(done, session_id='other'))
        done['data']['tool_use_id'] = 'a'
        self.tasks.observe(done)
        self.tasks.observe(task('b', 'unknown'))
        self.assertEqual(2, self.tasks.summary()['outstanding'])
        self.tasks.observe(task('a', 'failed'))
        self.tasks.observe(task('a', 'completed'))
        self.assertEqual({'failed': 1}, self.tasks.summary()['notifications'])
        self.assertIn('conflicting_notification', self.tasks.gaps)
        self.assertIn('unmatched_notification', self.tasks.gaps)

    def test_public_answers_and_returns_survive_a_partial_journal(self):
        self.tasks.observe(task('a'))
        self.tasks.observe(task('b'))
        self.path.write_text(lines(child(str(self.root / 'guide.md'))) + '{')
        data = capture(self.tasks, self.root, self.root, {'guide.md': 'input'})
        first, second = data['children']
        self.assertEqual('unavailable', second['journal'])
        self.assertEqual(['guide.md'], first['read_files'])
        self.assertEqual(1, first['matched_replies'])
        self.assertEqual(1, first['unparsed_lines'])
        self.assertNotIn('private', json.dumps(data))
        local = (self.root / 'child-1.json').read_text()
        self.assertNotIn('private reasoning', local)
        self.assertIn('private source', local)
        self.assertEqual('private answer', json.loads(local)['answer'])

    def test_no_arbitrary_paths_or_ambiguous_sources(self):
        self.tasks.observe(task('a'))
        invalid = task('b')
        invalid['data']['task_id'] = '../other'
        self.tasks.observe(invalid)
        self.assertNotIn('../other', self.tasks.tasks)
        other = self.root / 'other'
        other.write_text(lines(child('secret')))
        self.path.symlink_to(other)
        for stage in ('symlink', 'duplicate'):
            if stage == 'duplicate':
                self.path.unlink()
                self.path.write_bytes(other.read_bytes())
                (self.root / '.gigacode/projects/second/subagents/owner').mkdir(parents=True)
            data = capture(self.tasks, self.root, None, None)
            self.assertEqual('unavailable', data['children'][0]['journal'])
            self.assertFalse((self.root / 'child-1.json').exists())
