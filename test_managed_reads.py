import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import delegation
import managed_reads
import read_advice
import read_contract
import transport


def response(packet):
    role = packet['role']
    if role == 'prepare':
        return dict(jobs=2, add=[dict(id=label, goal='Check', check='Cite the source', sources=[name])
                                for label, name in zip('AB', packet['catalog'])], next='review')
    if role == 'plan':
        return dict(jobs=2, parts=[
            dict(id=label, goal='Check ' + path, check='Find fact', sources=[path])
            for label, path in zip('AB', packet['sources'])])
    if role == 'repair':
        return dict(instructions={name: 'Use a different line' for name in packet['problems']})
    if role == 'read':
        name, = packet['files']
        return dict(answer='private answer', references=[
            dict(path=name, line=1, quote=packet['files'][name][0][1])])
    return dict(checks={label: dict(passed=True, reason='verified') for label in packet['parts']},
                summary='Verified both files')


class ManagedReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.app = self.root / 'app'
        self.project = self.root / 'проект'
        self.project.mkdir()
        self.files = ['file one.txt', 'второй.md']
        for name in self.files:
            (self.project / name).write_text(name + '\nend', encoding='utf-8')
        self.calls = []
        self.override = lambda packet, value: value
        self.patch('app_root', return_value=self.app)
        self.patch('find_cli', return_value=sys.executable)
        self.launch = self.patch('launch_process')
        self.patch('run_session', side_effect=self.fake)
        self.folder = delegation.folder_for(self.project, 'run')
        self.request = self.build(self.files)
        self.identities = {}

    def patch(self, name, **kwargs):
        change = patch.object(delegation, name, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def build(self, files):
        return read_contract.request_for(self.project, 'run', 'Сравни файлы', files, 2, 30,
                                         'fixture', [])

    def fake(self, cli, cwd, prompt, log, **kwargs):
        self.assertEqual(cwd, self.project)
        self.assertEqual(kwargs['approval_mode'], 'plan')
        payload = json.loads(prompt.split('\n')[-1])
        self.calls.append(payload)
        packet = payload['packet']
        value = self.override(packet, response(packet))
        result = dict(type='result', session_id=self.identities.get(packet['role'], log.name),
                      subtype='success', is_error=False, result=json.dumps(value, ensure_ascii=False))
        if value == 'denied':
            result.update(permission_denials=['test'])
        if value == 'tool':
            result.update(message=dict(content=[dict(type='tool_use', name='shell', id='call')]))
        (log / 'prompt.txt').write_bytes(prompt.encode())
        stream = log / 'stdout.jsonl'
        stream.write_bytes(json.dumps(result).encode())
        return transport.parse_events(stream) | dict(returncode=0)

    def execute(self, state=None):
        state = state or delegation.enqueue(self.project, self.request)
        delegation.worker(self.project, 'run', state['binding'], state['generation'])
        return delegation.snapshot(self.folder, self.project, 'run')

    def report(self):
        request, state = delegation.load_run(self.folder, self.project, 'run')
        return managed_reads.Task(self.project, self.folder, request, state).report()

    def count(self, role, task=None):
        return sum(call['packet']['role'] == role and (not task or call['packet']['task'] == task)
                   for call in self.calls)

    def test_parallel_execution_and_reviewer_with_complete_packet(self):
        barrier = threading.Barrier(2, timeout=5)

        def check(packet, value):
            if packet['role'] == 'read':
                barrier.wait()
            if packet['role'] == 'review':
                self.assertEqual(set(packet['answers']), {'A', 'B'})
            return value

        self.override = check
        first = delegation.enqueue(self.project, self.request)
        self.assertEqual(first, delegation.enqueue(self.project, self.request))
        self.launch.assert_called_once()
        state = self.execute(first)
        self.assertEqual(state['status'], 'finished', state)
        self.assertEqual(state['tasks'], {'A': 'reviewed', 'B': 'reviewed'})
        self.assertEqual(self.report()['review']['summary'], 'Verified both files')
        self.assertEqual(delegation.result_for(self.folder, self.project, 'run', 'B')['status'], 'reviewed')
        self.assertEqual(len({item['session_hash'] for item in state['events']}), 4)
        output = io.StringIO()
        with redirect_stdout(output):
            delegation.watch(self.folder, self.project, 'run', 1)
        self.assertNotIn('private', output.getvalue())
        self.assertNotIn('второй', output.getvalue())
        replay = list(map(json.loads, output.getvalue().splitlines()))
        self.assertEqual([item['seq'] for item in replay[:-1]], [2, 3, 4])
        self.assertEqual(replay[-1]['last_seq'], 4)

    def test_review_finding_repairs_only_the_affected_part(self):
        def reject_once(packet, value):
            if packet['role'] == 'review' and self.count('review') == 1:
                value['checks']['B'] = dict(passed=False, reason='Missing version')
            return value

        self.override = reject_once
        state = self.execute()
        self.assertEqual(state['status'], 'finished', state)
        self.assertEqual(self.count('read', 'A'), 1)
        self.assertEqual(self.count('read', 'B'), 2)
        self.assertEqual(self.count('repair'), 1)
        self.assertEqual(self.count('review'), 2)
        self.assertEqual(self.calls[-2]['packet']['finding'], 'Missing version')
        self.assertEqual(self.calls[-1]['packet']['previous_findings'], {'B': 'Missing version'})
        self.assertEqual(self.report()['tasks']['B'], 'reviewed')

    def test_bad_reference_exhausts_budget_and_resume_reuses_other_answer(self):
        def wrong_line(packet, value):
            if packet['task'] == 'B':
                value['references'][0]['line'] = 2
            return value

        self.override = wrong_line
        state = self.execute()
        self.assertEqual(state['status'], 'paused')
        self.assertEqual(self.count('read', 'B'), 2)
        self.assertEqual(self.count('review'), 0)
        answer = self.report()['answers']['A']
        after = len(state['events'])
        with self.assertRaises(ValueError):
            delegation.resume(self.project, 'run', after - 1)
        resumed = delegation.resume(self.project, 'run', after)
        with self.assertRaises(ValueError):
            delegation.resume(self.project, 'run', after)
        with self.assertRaises(ValueError):
            delegation.worker(self.project, 'run', resumed['binding'], 1)
        self.override = lambda packet, value: value
        self.assertEqual(self.execute(resumed)['status'], 'finished')
        self.assertEqual(self.report()['answers']['A'], answer)
        self.assertEqual(self.count('read', 'A'), 1)

    def test_broken_review_only_retries_review_and_retains_candidates(self):
        self.override = lambda packet, value: {} if packet['role'] == 'review' else value
        state = self.execute()
        self.assertEqual(state['status'], 'paused')
        self.assertEqual(self.count('review'), 2)
        self.assertEqual(self.report()['tasks'], {'A': 'candidate', 'B': 'candidate'})
        self.assertIn('review', state['events'][-1]['advice'])
        self.override = lambda packet, value: value
        self.assertEqual(self.execute(delegation.resume(self.project, 'run', 5))['status'], 'finished')
        self.assertEqual(self.count('read'), 2)
        self.assertEqual(self.count('plan'), 1)

    def test_large_batch_resubmits_only_one_unfinished_item(self):
        self.request['jobs'] = 1

        def simulate(packet, value):
            if packet['role'] == 'plan':
                return dict(jobs=1, parts=[dict(value['parts'][index % 2], id=f'item{index}')
                                           for index in range(1, 31)])
            if packet['task'] == 'item19' and self.count('read', 'item19') == 1:
                state = delegation.read(self.folder / 'state.json')
                self.assertTrue(state['outstanding'])
                return {}
            return value

        self.override = simulate
        state = self.execute()
        self.assertEqual(state['status'], 'finished', state)
        self.assertEqual(self.count('read'), 31)
        self.assertEqual(self.count('read', 'item19'), 2)
        self.assertEqual(len(self.report()['answers']), 30)
        self.assertEqual(state['outstanding'], {})

    def test_missing_checks_do_not_approve_the_entire_task(self):
        def omit(packet, value):
            if packet['role'] == 'review':
                del value['checks']['B']
            return value

        self.override = omit
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertIsNone(self.report()['review'])

    def test_replacement_does_not_accept_a_changed_packet(self):
        def edit(packet, value):
            if packet['role'] == 'review':
                first = packet['answers']['A']['attempt']
                (self.folder / first / 'stdout.jsonl').write_bytes(b'changed')
            return value

        self.override = edit
        state = self.execute()
        self.assertEqual(state['status'], 'failed')
        self.assertNotIn('reviewed', [event['status'] for event in state['events']])
        with self.assertRaises(read_contract.InvalidEvidence):
            self.report()

    def test_reused_identity_blocks_review(self):
        self.identities.update(plan='same', review='same')
        state = self.execute()
        self.assertEqual(state['reason'], 'session_reused')
        self.assertEqual(state['status'], 'failed')
        self.assertIsNone(self.report()['review'])

    def test_denied_action_is_not_retried(self):
        self.override = lambda packet, value: 'denied' if packet['task'] == 'A' else value
        state = self.execute()
        self.assertEqual(state['reason'], 'denied')
        self.assertEqual(self.count('read', 'A'), 1)
        self.assertEqual(self.count('review'), 0)
        self.assertEqual(self.report()['tasks']['B'], 'candidate')

    def test_tool_call_cannot_produce_a_verdict(self):
        self.override = lambda packet, value: 'tool' if packet['role'] == 'review' else value
        self.assertEqual(self.execute()['reason'], 'unexpected_tool')
        self.assertIsNone(self.report()['review'])

    def test_changed_stream_or_prompt_blocks_completed_report(self):
        state = self.execute()
        for event in state['events']:
            for name in ('prompt.txt', 'stdout.jsonl'):
                path = self.folder / event['attempt'] / name
                original = path.read_bytes()
                path.write_bytes(original + b' ')
                with self.assertRaises(read_contract.InvalidEvidence):
                    self.report()
                path.write_bytes(original)

    def test_source_change_during_review_fails_closed(self):
        def edit(packet, value):
            if packet['role'] == 'review':
                (self.project / self.files[0]).write_text('different', encoding='utf-8')
            return value

        self.override = edit
        self.assertEqual(self.execute()['status'], 'failed')
        with self.assertRaises(read_contract.InvalidEvidence):
            self.report()

    def test_plan_cannot_change_scope_or_omit_sources(self):
        def incomplete(packet, value):
            value['parts'].pop()
            return value

        self.override = incomplete
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(self.count('read'), 0)
        with self.assertRaises(ValueError):
            read_contract.decode('{"passed":false,"passed":true}')

    def test_source_bounds(self):
        for bad in ('../outside', '.env', '.git/config', '/outside', 'C:/outside', 'private.pem'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.build([bad])
        if os.name == 'posix':
            (self.project / 'link').symlink_to(self.project / self.files[0])
            with self.assertRaises(ValueError):
                self.build(['link'])

    def test_profiles_can_override_and_disable_hints(self):
        original = read_advice.catalog(self.app, 'fixture')['shell']
        read_advice.catalog(self.app, 'fixture', edit=('shell', 'Use reader'))
        self.assertEqual(read_advice.hints(self.app, 'fixture', ['shell'])[0]['text'], 'Use reader')
        self.assertNotEqual(read_advice.catalog(self.app, 'fixture')['shell']['version'], original['version'])
        self.assertEqual(read_advice.catalog(self.app, 'other')['shell']['text'], original['text'])
        read_advice.catalog(self.app, 'fixture', edit=('shell', None))
        self.assertFalse(read_advice.hints(self.app, 'fixture', ['shell']))
        path, = (self.app / 'read-advice').glob('*.json')
        path.write_bytes(b'bad')
        self.assertFalse(read_advice.hints(self.app, 'fixture', ['session']))
        self.assertEqual(self.execute()['status'], 'finished')

    def test_shared_slots_and_cancel(self):
        cancel = delegation.Cancellation(self.project)
        with (managed_reads.reserve(self.root, cancel, 2) as a,
              managed_reads.reserve(self.root, cancel, 2) as b,
              managed_reads.reserve(self.root, cancel, 2) as c):
            self.assertTrue(a and b and c)
            with managed_reads.reserve(self.root, cancel, .01) as acquired:
                self.assertFalse(acquired)
        queued = delegation.enqueue(self.project, self.request)
        (self.folder / 'cancel').touch()
        self.assertEqual(self.execute(queued)['status'], 'cancelled')
        self.assertFalse(self.calls)

    @unittest.skipUnless(os.name == 'posix', 'fake CLI uses a shebang')
    def test_normal_cli_through_detached_process(self):
        executable = self.root / 'gigacode'
        executable.write_text('''#!/usr/bin/env python3
import json, sys, uuid
sys.path.insert(0, ''' + repr(str(Path(__file__).resolve().parent)) + ''')
from test_managed_reads import response
packet = json.loads(sys.stdin.buffer.read().decode().split("\\n")[-1])["packet"]
value = response(packet)
if packet['goal'] == 'Pause' and packet['role'] == 'prepare' and not packet['dialogue']:
    value = dict(questions=['Continue?'])
print(json.dumps(dict(type="result", session_id=uuid.uuid4().hex, subtype="success",
                      result=json.dumps(value), is_error=False)))
''', encoding='utf-8')
        executable.chmod(0o700)
        env = dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / 'state'),
                   PATH=str(self.root) + os.pathsep + os.environ['PATH'])
        prefix = [sys.executable, str(Path(__file__).resolve().with_name('sdd')), 'delegate']

        def call(*args):
            run = subprocess.run([*prefix, *args], cwd=self.project, env=env, timeout=40,
                                 capture_output=True, encoding='utf-8')
            self.assertEqual(run.returncode, 0, run.stderr)
            return list(map(json.loads, run.stdout.splitlines()))

        call('plan', 'example', '--goal', 'Проверка', '--source', self.files[0], '--source', self.files[1])
        feed = call('watch', 'example')
        self.assertEqual(feed[-1]['status'], 'finished', feed)
        self.assertEqual(call('report', 'example')[0]['review']['summary'], 'Verified both files')
        self.assertEqual(call('result', 'example', 'A')[0]['status'], 'reviewed')
        call('plan', 'goal', '--goal', 'Проверка')
        feed = call('watch', 'goal')
        self.assertEqual(feed[-1]['status'], 'finished', feed)
        self.assertEqual(feed[0]['role'], 'prepare')
        self.assertEqual(call('watch', 'goal', '--after', '2'), feed[2:])
        self.assertEqual(set(call('report', 'goal')[0]['sources']), set(self.files))
        self.assertEqual(call('result', 'goal', 'B')[0]['status'], 'reviewed')

        initial = call('plan', 'follow', '--goal', 'Pause', '--follow')
        self.assertEqual(initial[0]['status'], 'watching')
        self.assertEqual(initial[-1]['questions'], ['Continue?'])
        self.assertEqual(initial[-1]['last_seq'], 1)
        resumed = call('resume', 'follow', '--after', '1', '--answer', 'Yes', '--follow')
        self.assertEqual(resumed[1]['seq'], 2)
        self.assertEqual(resumed[-1]['status'], 'finished')
        self.assertTrue(resumed[-1]['review_passed'])
        self.assertNotIn('answers', resumed[-1])
        replay = call('watch', 'follow', '--after', '1', '--brief')
        self.assertEqual(replay[:-1], resumed[1:-1])
        self.assertEqual(replay[-1]['summary'], resumed[-1]['summary'])
