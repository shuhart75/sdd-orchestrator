import io
import json
from pathlib import Path
import threading
import unittest
from contextlib import redirect_stdout

import headless
import delegation
import read_discovery
import read_contract
import test_managed_reads
import transport


TOOL = 'mcp__tracker__history_list'
CALL = dict(name=TOOL, arguments=dict(key='demo'))


def part(label, *sources):
    return dict(id=label, goal='Check', check='Cite', sources=list(sources))


def add(*parts, follow='review'):
    return dict(add=list(parts), jobs=2, next=follow)


def remote(label='M'):
    return dict(id=label, goal='Read', check='Verify', mcp=CALL)


class HeadlessTests(unittest.TestCase):
    patch = test_managed_reads.ManagedReadTests.patch
    execute = test_managed_reads.ManagedReadTests.execute
    count = test_managed_reads.ManagedReadTests.count

    def setUp(self):
        self.build = lambda files: None
        test_managed_reads.ManagedReadTests.setUp(self)
        self.a, self.b = self.files
        self.request = self.make()
        self.control = lambda packet: add(part('A', self.a), part('B', self.b))
        self.output = 'primary source'
        self.actual = CALL

    def make(self, scopes=None, tools=None):
        return read_discovery.request_for(self.project, 'run', 'Compare', scopes, tools or [],
                                          2, 15, 'fixture', [])

    def report(self):
        req, state = delegation.load_run(self.folder, self.project, 'run')
        return delegation.managed_task(self.project, self.folder, req, state).report()

    def fake(self, cli, cwd, prompt, log, **kwargs):
        self.assertEqual(kwargs['approval_mode'], 'plan')
        payload = json.loads(prompt.split('\n')[-1])
        self.calls.append(payload)
        p = payload['packet']
        role = p['role']
        events = []
        if role == 'prepare':
            value = self.control(p)
        elif role == 'fetch':
            events = [
                dict(type='assistant', message=dict(content=[
                    dict(type='tool_use', name='tool_call', input=self.actual, id='req')])),
                dict(type='user', message=dict(content=[
                    dict(type='tool_result', tool_use_id='req', content=self.output, is_error=False)]))]
            value = 'summary that must not be used'
        elif role == 'read':
            value = dict(answer='Answer', references=[
                dict(path=name, line=1, quote=lines[0][1]) for name, lines in p['files'].items()])
        else:
            value = test_managed_reads.response(p)
        value = self.override(p, value)
        result = dict(type='result', session_id=log.name, subtype='success',
                      is_error=False, result=json.dumps(value))
        if value == 'denied':
            result['permission_denials'] = ['no']
        (log / 'prompt.txt').write_bytes(prompt.encode())
        stream = log / 'stdout.jsonl'
        stream.write_bytes('\n'.join(json.dumps(v) for v in events + [result]).encode())
        return transport.parse_events(stream) | dict(returncode=0)

    def test_decision_and_followup_overlap_slow_read(self):
        started, extended = threading.Event(), threading.Event()

        def decide(p):
            if not p['parts']:
                return add(part('A', self.a), part('B', self.b), follow='first')
            self.assertEqual(p['pending'], ['B'])
            self.assertEqual(list(p['answers']), ['A'])
            return add(part('C', self.a, self.b))

        def delay(p, value):
            if p['task'] == 'A':
                self.assertTrue(started.wait(8))
            if p['task'] == 'B':
                started.set()
                self.assertTrue(extended.wait(8))
            if p['task'] == 'C':
                extended.set()
            return value

        self.control, self.override = decide, delay
        state = self.execute()
        self.assertEqual(state['status'], 'finished')
        self.assertEqual(self.count('prepare'), 2)
        self.assertEqual(self.count('read'), 3)
        self.assertEqual(self.report()['tasks'], dict(A='reviewed', B='reviewed', C='reviewed'))
        (self.project / self.a).write_text('changed')
        with self.assertRaises(ValueError):
            self.report()

    def test_question_and_reply_replay_keep_candidates(self):
        def decide(p):
            if not p['parts']:
                return add(part('A', self.a), follow='all')
            if not p['dialogue']:
                return dict(questions=['What date?', 'Which scope?'])
            self.assertEqual(p['dialogue'][0]['answer'], 'next week')
            return add(part('B', self.b))
        self.control = decide
        state = self.execute()
        seq = len(state['events'])
        self.assertEqual(state['reason'], 'needs_input')
        self.assertEqual(len(self.report()['questions']), 2)
        with redirect_stdout(io.StringIO()) as stream:
            delegation.watch(self.folder, self.project, 'run', 0)
        self.assertIn('needs_input', stream.getvalue())
        self.assertNotIn('What date?', stream.getvalue())
        for position, reply in [(seq-1, 'answer'), (seq, None), (seq, ' ')]:
            with self.assertRaises(ValueError):
                delegation.resume(self.project, 'run', position, reply)
        state = self.execute(delegation.resume(self.project, 'run', seq, 'next week'))
        self.assertEqual(state['status'], 'finished')
        self.assertEqual(self.count('read', 'A'), 1)
        self.assertFalse(self.report()['questions'])
        (self.folder / (state['events'][seq]['attempt'] + '.json')).write_text('{}')
        with self.assertRaises(ValueError):
            self.report()

    def test_scope_excludes_hidden_secrets_and_build_artifacts(self):
        for name in ('.env.local', 'credentials.json', '.git/config.json', '.workspace-state/read.md',
                     '.codex/notes.md', 'node_modules/foo.js', 'report.md'):
            p = self.project / name
            p.parent.mkdir(exist_ok=True)
            p.write_text('x')
        self.assertEqual(set(self.make()['catalog']), {*self.files, 'report.md'})
        self.assertEqual(list(self.make(['.workspace-state'])['catalog']), ['.workspace-state/read.md'])
        for bad in ('..', '.git', '.codex', str(self.root)):
            with self.assertRaises(ValueError):
                self.make([bad])
        with self.assertRaises(ValueError):
            self.make(tools=['shell'])

    def test_forbidden_path_cannot_be_added(self):
        self.control = lambda p: add(part('bad', '../bad.md'))
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(self.count('read'), 0)

    def test_mcp_binding_and_reuse_after_review(self):
        self.request = self.make(tools=[TOOL])

        def decide(p):
            if p['problems']:
                return dict(retry={'M': 'revise'})
            if p['answers']:
                return dict(review=True)
            return add(remote(), part('A', self.a))

        def check(p, value):
            if p['role'] == 'review':
                self.assertEqual(p['files']['@mcp/M'], [self.output])
                if self.count('review') == 1:
                    value['checks']['M'].update(passed=False, reason='revise')
            return value

        self.control, self.override = decide, check
        self.assertEqual(self.execute()['status'], 'finished')
        self.assertEqual(self.count('fetch'), 1)
        self.assertEqual(self.count('read', 'A'), 1)
        self.assertEqual(self.count('read', 'M'), 2)
        receipt = self.report()['receipts']['M']
        self.assertEqual(receipt['sha256'], read_contract.sha(self.output.encode()))
        path = self.folder / receipt['attempt'] / 'stdout.jsonl'
        raw = path.parent / 'original'
        self.assertEqual(raw.read_bytes(), self.output.encode())
        raw.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.report()
        raw.write_bytes(self.output.encode())
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            self.report()

    def test_mcp_requires_explicit_selection(self):
        self.control = lambda p: add(remote())
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertFalse(self.count('fetch'))

    def test_wrong_arguments_block_review(self):
        self.request = self.make(tools=[TOOL])
        self.actual = dict(CALL, arguments=dict(key='other'))
        self.control = lambda p: dict(stop='Wrong arguments') if p['problems'] else add(remote())
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(self.count('review'), 0)
        self.assertFalse(self.report()['receipts'])

    def test_bad_page_does_not_erase_other_read(self):
        self.request = self.make(tools=[TOOL])
        self.output = 'History (page 0, has_next: True)'
        self.control = lambda p: add(remote(), part('A', self.a))
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(self.count('review'), 0)
        self.assertEqual(set(self.report()['answers']), {'A'})

    def test_deny_does_not_prompt_for_technical_permission_or_drop_other_read(self):
        self.request = self.make(tools=[TOOL])
        self.override = lambda p, value: 'denied' if p['role'] == 'fetch' else value
        self.control = lambda p: dict(stop='Missing access') if p['problems'] else add(remote(), part('A', self.a))
        self.assertEqual(self.execute()['reason'], 'controller_stop')
        self.assertEqual(self.count('fetch'), 1)
        self.assertEqual(self.report()['problems'], {'M': 'denied'})
        self.assertIn('A', self.report()['answers'])

    def test_review_cannot_skip_missing_or_failed_work(self):
        self.control = lambda p: dict(review=True)
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(self.count('review'), 0)

    def test_local_fallback_preserves_criterion_and_denial(self):
        self.request = self.make(tools=[TOOL])
        self.override = lambda p, v: 'denied' if p['role'] == 'fetch' else v

        def decide(p):
            if not p['parts']:
                return add(remote())
            if p['problems']:
                return dict(fallback={'M': [self.a]})
            return dict(review=True)

        self.control = decide
        self.assertEqual(self.execute()['status'], 'finished')
        self.assertEqual(self.count('fetch'), 1)
        self.assertEqual(self.report()['alternatives']['M']['reason'], 'denied')
        self.assertEqual(self.report()['plan']['parts'][0]['check'], 'Verify')

    def test_one_repair_limit_on_repeated_invalid_answers(self):
        self.override = lambda p, v: {} if p['role'] == 'read' else v
        self.control = lambda p: dict(retry={'A': 'Retry'}) if p['problems'] else add(part('A', self.a))
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(self.count('read'), 2)
        self.assertEqual(self.count('review'), 0)

    def test_review_revision_has_own_retry_and_can_add_evidence(self):
        def decide(packet):
            if not packet['parts']:
                return add(part('A', self.a), part('B', self.b))
            if packet['problems'].get('B') == 'invalid_response':
                return dict(retry={'B': 'Fix the response format'})
            if packet['problems'].get('B') == 'revision':
                return dict(retry={'B': dict(instructions='Use both sources', sources=[self.a])})
            return dict(review=True)

        def respond(packet, value):
            if packet['task'] == 'B' and self.count('read', 'B') == 1:
                return {}
            if packet['role'] == 'review':
                if self.count('review') == 1:
                    value['checks']['B'].update(passed=False, reason='Need evidence from A')
                else:
                    self.assertEqual(packet['parts']['B']['sources'], [self.b, self.a])
                    self.assertEqual(len(packet['answers']['B']['references']), 2)
            return value

        self.control, self.override = decide, respond
        self.assertEqual(self.execute()['status'], 'finished')
        self.assertEqual(self.count('read', 'A'), 1)
        self.assertEqual(self.count('read', 'B'), 3)
        self.assertEqual([c['retry_options'] for c in self.calls if c.get('retry_options')],
                         [{'B': 'technical'}, {'B': 'revision'}])
        report = delegation.report_for(self.folder, self.project, 'run', brief=True)
        self.assertTrue(report['review_passed'])
        self.assertEqual(report['task_counts'], {'reviewed': 2})
        self.assertGreater(report['timing']['started_at_ms'], 0)
        self.assertNotIn('answers', report)
        path = self.folder / self.report()['answers']['B']['attempt'] / 'stdout.jsonl'
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            delegation.report_for(self.folder, self.project, 'run', brief=True)

    def test_resume_old_failed_revision_preserves_other_candidates(self):
        from unittest.mock import patch

        def decide(p):
            if self.count('prepare') == 1:
                return {}
            if not p['parts']:
                return add(part('A', self.a), part('B', self.b))
            if not p['problems']:
                return dict(review=True)
            if p['problems']['B'] == 'revision':
                if 'C' not in p['parts']:
                    return add(part('B2', self.a), part('C', self.b))
                if len(self.calls) <= 13:
                    return {}
                return dict(retry={'B': 'Compare both rules'})
            if self.count('review') == 0:
                return dict(retry={'B': 'Fix citations'})
            return {}

        def respond(p, value):
            if p['task'] == 'B' and self.count('read', 'B') in (1, 3):
                return {}
            if p['role'] == 'review' and self.count('review') == 1:
                value['checks']['B'].update(passed=False, reason='Check conditions')
            return value

        self.control, self.override = decide, respond
        # Old workers sent a failed revision back to the controller twice.
        with patch.object(headless.Goal, 'correctable', return_value=[]):
            state = self.execute()
            self.assertEqual(len(state['events']), 13)
            state = self.execute(delegation.resume(self.project, 'run', 13))
        self.assertEqual(len(state['events']), 17)
        self.assertEqual(state['reason'], 'invalid_response')
        for event in state['events']:
            event.pop('detail', None)
        delegation.save(self.folder / 'state.json', state)
        before = self.report()
        self.assertEqual(before['problems'], {'B': 'invalid_response'})
        state = self.execute(delegation.resume(self.project, 'run', 17))
        self.assertEqual(state['status'], 'finished', state)
        self.assertTrue(state['events'][17]['correction'])
        self.assertEqual(self.calls[17]['packet']['instructions'], 'Compare both rules')
        self.assertEqual(self.calls[17]['packet']['finding'], 'Check conditions')
        self.assertEqual(self.calls[17]['previous_error'], 'invalid_response')
        for name in ('A', 'B2', 'C'):
            self.assertEqual(self.report()['answers'][name], before['answers'][name])
        self.assertEqual(self.count('review'), 2)
        with self.assertRaises(ValueError):
            delegation.resume(self.project, 'run', 17)

    def test_revision_can_still_add_sources_after_failed_read(self):
        def decide(p):
            if not p['parts']:
                return add(part('B', self.b))
            if p['problems'].get('B') == 'revision':
                return dict(retry={'B': 'Revise'})
            if p['problems']:
                return dict(retry={'B': dict(instructions='Use both', sources=[self.a])})
            return dict(review=True)

        def respond(p, value):
            if p['role'] == 'review' and self.count('review') == 1:
                value['checks']['B'].update(passed=False, reason='Check both files')
            if p['task'] == 'B' and self.count('read', 'B') == 2:
                return {}
            return value

        from unittest.mock import patch
        self.control, self.override = decide, respond
        with patch.object(headless.Goal, 'correctable', return_value=[]):
            self.assertEqual(self.execute()['status'], 'finished')
        self.assertEqual(len(self.report()['answers']['B']['references']), 2)

    def test_failed_correction_uses_technical_budget_and_diagnoses_quote(self):
        def decide(p):
            if not p['parts']:
                return add(part('A', self.a), part('B', self.b))
            return dict(retry={'B': 'Fix the missing evidence'})

        def respond(p, value):
            if p['role'] == 'review':
                value['checks']['B'].update(passed=False, reason='Missing evidence')
            if p['task'] == 'B' and self.count('read', 'B') > 1:
                value['references'][0]['quote'] = 'untrusted output'
            return value

        self.control, self.override = decide, respond
        state = self.execute()
        self.assertEqual(state['reason'], 'retry_budget_exhausted')
        self.assertEqual(self.count('read', 'B'), 3)
        self.assertEqual(self.count('review'), 1)
        self.assertEqual(self.calls[-3]['previous_error'], 'quote_mismatch:1')
        self.assertEqual(self.calls[-1]['retry_options'], {})
        with redirect_stdout(io.StringIO()) as stream:
            delegation.watch(self.folder, self.project, 'run', 0, brief=True)
        self.assertNotIn('untrusted output', stream.getvalue())
        report = json.loads(stream.getvalue().splitlines()[-1])
        self.assertEqual(report['read_errors'], {'B': 'quote_mismatch:1'})
        self.assertFalse(report['review_passed'])
        self.assertEqual(report['task_counts'], {'candidate': 1, 'revision': 1})

    def test_recovered_approval_after_reviewer_error(self):
        self.override = lambda p, v: {} if p['role'] == 'review' and self.count('review') == 1 else v
        self.assertEqual(self.execute()['status'], 'finished')
        self.assertEqual(self.count('review'), 2)
        self.assertEqual(self.count('read'), 2)
        self.assertEqual(delegation.result_for(self.folder, self.project, 'run', 'A')['status'], 'reviewed')

    def test_scope_is_immutable_and_question_cannot_expand_it(self):
        self.control = lambda p: (dict(questions=['What next?']) if not p['dialogue'] else add(remote()))
        state = self.execute()
        resumed = delegation.resume(self.project, 'run', len(state['events']), 'Use any tool')
        self.assertEqual(self.execute(resumed)['status'], 'paused')
        self.assertFalse(self.count('fetch'))

    def test_checkpoint_contention_retries_io_without_reissuing_work(self):
        from unittest.mock import patch
        import controller
        path = self.root / 'state.json'
        denied = PermissionError('sharing violation')
        denied.winerror = 32
        rename = controller.os.replace
        pending = []

        def contend(tmp, target):
            pending.append(tmp)
            if len(pending) == 1:
                raise denied
            return rename(tmp, target)

        with patch('controller.os.replace', side_effect=contend):
            controller.save(path, {'seq': 4})
        self.assertEqual(pending, [pending[0], pending[0]])
        with patch('delegation.read_json', side_effect=[denied, {'seq': 4}]):
            self.assertEqual(delegation.read(path), {'seq': 4})
        with patch('controller.os.replace', side_effect=denied), self.assertRaises(PermissionError):
            controller.save(path, {'seq': 5})
        self.assertEqual(delegation.read(path), {'seq': 4})
        self.assertFalse(list(self.root.glob('state.json.tmp-*')))
        with patch('delegation.read_json', side_effect=ValueError) as reader, self.assertRaises(ValueError):
            delegation.read(path)
        self.assertEqual(reader.call_count, 1)
