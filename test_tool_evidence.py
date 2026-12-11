import hashlib
import json
import tempfile
from pathlib import Path
import unittest

import tool_evidence


class ToolEvidenceTests(unittest.TestCase):
    def test_only_ordered_outcomes_from_the_bound_stream_count(self):
        first = 'mcp__example__first'
        second = 'mcp__example__second'

        def call(name, key):
            return dict(type='tool_use', name=name, id=key)

        def returned(key):
            return dict(type='tool_result', tool_use_id=key, is_error=False, content='Observed result')

        for label, parts, denials, expected in (
            ('ordered', [call(first, 'x'), returned('x'), call(second, 'y'), returned('y')], [], []),
            ('overlap', [call(first, 'x'), call(second, 'y'), returned('x'), returned('y')], [], [second]),
            ('duplicate', [call(first, 'x'), returned('x'), returned('x'),
                           call(second, 'y'), returned('y')], [], [first, second]),
            ('denied', [call(first, 'x'), returned('x'), call(second, 'y'), returned('y')],
             [dict(tool_use_id='y')], [second]),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'stdout.jsonl'
                events = ([dict(type='assistant', message=dict(content=[part])) for part in parts]
                          + [dict(type='result', permission_denials=denials)])
                payload = ''.join(json.dumps(row)+'\n' for row in events).encode()
                digest = hashlib.sha256(payload).hexdigest()
                path.write_bytes(payload)
                records = tool_evidence.read_journal(path, digest)
                self.assertEqual(tool_evidence.coverage([first, second], records)[1], expected)
                path.write_bytes(payload + b'\n')
                self.assertIsNone(tool_evidence.read_journal(path, digest))
