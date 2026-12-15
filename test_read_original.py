"""Interrupt a real local worker with synthetic receipts. No network or CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import mcp_batch
from read_contract import InvalidEvidence
from read_discovery import capture
from release_reads import history


def request(i):
    return dict(name='mcp__demo__read', arguments=dict(page=i))


def response(i):
    return 'History (1 entry, page %s, has_next: False)\n- fixture' % i


def fake(cli, project, prompt, log, **kwargs):
    call = json.loads(prompt.splitlines()[-1])
    page = call['arguments']['page']
    with (project / 'contacts').open('a') as stream:
        stream.write(str(page) + '\n')
    (log/'prompt.txt').write_bytes(prompt.encode())
    events = [dict(message=dict(content=[
        dict(type='tool_use', name=call['name'], input=call['arguments'], id='first'),
        dict(type='tool_result', tool_use_id='first', content=response(page), is_error=False)])),
        dict(type='result', subtype='success', session_id=log.name, result='OK')]
    (log/'stdout.jsonl').write_bytes(b'\n'.join(json.dumps(e).encode() for e in events))
    return dict(ok=True, terminal_result=True, returncode=0)


def collect(root, interrupt=False):
    def validate(text, i):
        if interrupt and i == 17:
            os._exit(47)
        return history(text, i)
    requests = [(f'p{i}', request(i), lambda text, i=i: validate(text, i)) for i in range(30)]
    with patch.object(mcp_batch, 'app_root', return_value=root), patch.object(
            mcp_batch, 'find_cli', return_value='fake'), patch.object(mcp_batch, 'run_session', fake):
        batch = mcp_batch.Batch(root, root/'reads', lambda data: None, 1, 10)
        return batch.collect(requests)


class OriginalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root/'reads'
        self.folder.mkdir()

    def test_kill_after_18_and_resume_only_12(self):
        child = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(self.root)], timeout=60)
        self.assertEqual(child.returncode, 47)
        self.assertEqual(len(list(self.folder.glob('*/original.json'))), 18)
        self.assertEqual(len(list(self.folder.glob('p*.json'))), 17)
        self.assertEqual(len(collect(self.root)), 30)
        self.assertEqual(len(collect(self.root)), 30)
        self.assertEqual((self.root/'contacts').read_text().splitlines(), list(map(str, range(30))))

    def test_stop_after_extraction_and_tamper(self):
        collect(self.root)
        path = self.folder/'p0.json'
        log = self.folder/json.loads(path.read_bytes())['attempt']
        path.unlink()
        self.assertEqual(len(collect(self.root)), 30)
        self.assertEqual(len((self.root/'contacts').read_text().splitlines()), 30)
        (log/'original').write_bytes(response(1).encode())
        with self.assertRaises(InvalidEvidence):
            collect(self.root)
        (log/'original').write_bytes(response(0).encode())
        (log/'original.json').write_bytes(b'{}')
        with self.assertRaises(InvalidEvidence):
            collect(self.root)

    def test_other_page_and_truncation_not_verified(self):
        with patch.object(mcp_batch, 'app_root', return_value=self.root), patch.object(
                mcp_batch, 'find_cli', return_value='fake'), patch.object(mcp_batch, 'run_session', fake):
            batch = mcp_batch.Batch(self.root, self.folder, lambda event: None, 1, 10)
            with patch.object(batch, 'choose', side_effect=InvalidEvidence('pause')):
                with self.assertRaises(InvalidEvidence):
                    batch.one('wrong', request(0), lambda text: history(text, 1))
        log, = self.folder.glob('*/original')
        self.assertEqual(log.read_bytes(), response(0).encode())
        self.assertEqual(json.loads((log.parent/'extraction.json').read_bytes())['status'], 'failed')
        self.assertFalse((self.folder/'wrong.json').exists())
        with self.assertRaises(InvalidEvidence):
            history(response(0).splitlines()[0], 0)
        stream = log.parent/'stdout.jsonl'
        stream.write_bytes(stream.read_bytes().replace(b'fixture', b'output was too large'))
        with self.assertRaises(InvalidEvidence):
            capture(stream, request(0))

    def test_conflicting_session_cannot_supply_a_result(self):
        fake([], self.root, json.dumps(request(1)), self.folder)
        stream = self.folder/'stdout.jsonl'
        stream.write_bytes(b'{"session_id":"foreign"}\n' + stream.read_bytes())
        with self.assertRaises(ValueError):
            mcp_batch.observation(self.folder, request(1))
        self.assertFalse((self.folder/'original').exists())

    def test_exec_text_is_not_a_direct_source(self):
        fake([], self.root, json.dumps(request(1)), self.folder)
        stream = self.folder/'stdout.jsonl'
        stream.write_bytes(stream.read_bytes().replace(b'mcp__demo__read', b'exec'))
        with self.assertRaises(ValueError):
            mcp_batch.observation(self.folder, request(1))
        self.assertFalse((self.folder/'original').exists())


if __name__ == '__main__':
    collect(Path(sys.argv[1]), interrupt=True)
