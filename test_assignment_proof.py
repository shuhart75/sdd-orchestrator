import hashlib
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from general_plan import GeneralPlan, validate_plan
from tool_evidence import NAV, SNAP, valid_requirements


def png_fixture():
    def chunk(name, data):
        return struct.pack('>I', len(data)) + name + data + struct.pack('>I', zlib.crc32(name + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes(4))) + chunk(b'IEND', b''))


def journal(path, urls, size=0):
    rows = []
    for index, (name, requested, observed) in enumerate(urls):
        call = dict(type='tool_use', name=name, id=str(index), input={'url': requested} if name == NAV else {})
        result = dict(type='tool_result', tool_use_id=str(index), is_error=False,
                      content='Page URL: ' + observed + '\n' + 'x' * size)
        for kind, item in [('assistant', call), ('user', result)]:
            rows.append(dict(type=kind, message=dict(content=[item])))
    rows.append(dict(type='result', subtype='success', result='{"result":"ok"}'))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b''.join(json.dumps(row).encode()+b'\n' for row in rows))


class AssignmentProofTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ui = SimpleNamespace(folder=self.root, write=lambda **kw: None, notify=lambda s: None)
        self.plan = GeneralPlan(ui, None, Event(), {'project': 'fixture'})
        self.url = 'https://expected.invalid/report'
        step = dict(id='a', title='Open via Playwright', mode='write', depends_on=[], check='Open ' + self.url)
        self.plan.state['steps'] = validate_plan(dict(steps=[step], sources=[]))
        self.step, = self.plan.state['steps']

    def bind(self, step, rows, size=0):
        path = self.root/'sessions'/('execution-' + step['id'] * 32)/'stdout.jsonl'
        journal(path, rows, size)
        self.plan.record_attempt(step, 'write', dict(session=path.parent.name,
                                 events_sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        return path

    def test_retry_only_when_process_did_not_start(self):
        self.step.update(status='reconcile')
        with self.assertRaises(ValueError):
            self.plan.accept_output(self.step, {'retry': '?'})
        path = self.bind(self.step, [])
        path.write_bytes(b'')
        self.step['attempts'][-1].update(launch_failed_before_start=True,
                                         events_sha256=hashlib.sha256(b'').hexdigest())
        self.plan.accept_output(self.step, {'retry': 'CLI restored'})
        self.assertTrue(self.step['write_retry'])
        path.write_bytes(b'changed')
        self.plan.write_step(self.step)
        self.assertEqual(self.step['status'], 'reconcile')

    def test_prose_cannot_replace_evidence(self):
        self.assertEqual(self.step['required_tools'], [NAV, SNAP])
        with self.assertRaises(ValueError):
            self.plan.accept_output(self.step, {'result': 'ok'})

    def test_repeated_name_requires_distinct_outcomes(self):
        tools = [NAV, SNAP, NAV]
        self.assertTrue(valid_requirements(tools))
        self.step.update(required_tools=tools)
        self.bind(self.step, [(name, self.url, self.url) for name in tools])
        self.plan.require_tools(self.step)

    def test_other_page_or_redirect(self):
        other = self.url + '/login'
        for requested, actual in ((other, other), (self.url, other), (other, self.url)):
            self.bind(self.step, [(NAV, requested, actual), (SNAP, '', actual)])
            with self.assertRaises(ValueError):
                self.plan.require_tools(self.step)

    def test_large_report_preserves_small_and_index(self):
        small = dict(self.step, id='b', attempts=[])
        rows = [(tool, self.url, self.url) for tool in (NAV, SNAP)]
        self.bind(self.step, [(NAV, self.url, self.url)] * 15 + rows[1:], 1200)
        self.bind(small, rows)
        reports = self.plan.tool_reports([self.step, small])
        self.assertEqual(reports['a']['omitted_actions'], 16)
        self.assertEqual(len(reports['b']['actions']), 2)

    def test_lost_after_step_or_during_final_review(self):
        path = self.bind(self.step, [(tool, self.url, self.url) for tool in (NAV, SNAP)])
        self.step.update(status='review', candidate='done')
        self.plan.accept_review(self.step, {'accepted': True})
        def review(*args):
            path.write_bytes(b'')
            return '{"result":"ok"}'
        self.plan.session = review
        self.assertIsNone(self.plan.final_review())
        self.plan.session = lambda *args: self.fail('checked missing source too late')
        from general_recovery import AuditBlocked
        with self.assertRaises(AuditBlocked):
            self.plan.final_review()

    def test_rewording_cannot_reset_budget(self):
        for index in range(3):
            self.plan.correct(self.step, {'correction': str(index)})
        with self.assertRaises(ValueError):
            self.plan.correct(self.step, {'correction': 'another wording'})
        self.assertEqual(len(self.step['corrections']), 3)
