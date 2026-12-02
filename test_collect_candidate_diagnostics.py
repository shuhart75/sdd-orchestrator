from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.collect_candidate_diagnostics import main


class CandidateDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.run_dir = self.home / 'Application Support' / 'runs' / 'old-run'
        self.cycles = self.run_dir / 'execution-cycles'
        self.cycle = self.cycles / ('a' * 64)
        self.cycle.mkdir(parents=True)

    def candidate(self, cycle, slot, content):
        path = cycle / (slot * 16) / 'candidate.json'
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        return path

    def test_writes_only_selected_candidates_as_complete_utf8_text_in_downloads(self):
        originals = ['{\r\n  "model": "Модель", "history": ["старый результат"]\r\n}\r\n'.encode(),
                     b'{"model": "second", "review_draft": {"text": "full text"}}']
        candidates = [self.candidate(self.cycle, str(slot), data)
                      for slot, data in enumerate(originals)]
        self.candidate(self.cycles / ('b' * 64), '0', b'{"other_cycle": true}')
        (candidates[0].parent / 'candidate.patch').write_bytes(b'unrelated file')
        stdout = StringIO()
        with patch.object(Path, 'home', return_value=self.home), redirect_stdout(stdout):
            main([str(self.run_dir), self.cycle.name[:12]])
        report = Path(stdout.getvalue().strip())
        self.assertEqual(report.parent, self.home / 'Downloads')
        self.assertEqual(report.suffix, '.txt')
        self.assertEqual(list(report.parent.iterdir()), [report])
        output = report.read_bytes()
        for source, data in zip(candidates, originals):
            self.assertIn(source.relative_to(self.run_dir).as_posix().encode(), output)
            self.assertIn(hashlib.sha256(data).hexdigest().encode(), output)
            self.assertIn(data + b'\n=== END FILE ===', output)
            self.assertEqual(source.read_bytes(), data)
        self.assertNotIn(b'other_cycle', output)
        self.assertNotIn(b'unrelated file', output)

    def test_ambiguous_prefix_does_not_create_a_report(self):
        (self.cycles / ('a' * 63 + 'b')).mkdir()
        with patch.object(Path, 'home', return_value=self.home), redirect_stderr(StringIO()) as error:
            with self.assertRaises(SystemExit) as exc:
                main([str(self.run_dir), self.cycle.name[:12]])
        self.assertEqual(exc.exception.code, 1)
        self.assertIn('найдено циклов: 2', error.getvalue())
        self.assertFalse((self.home / 'Downloads').exists())

    def test_damaged_candidate_does_not_create_a_partial_report(self):
        self.candidate(self.cycle, '0', b'{"model": "first"}')
        self.candidate(self.cycle, '1', b'{"model"')
        with patch.object(Path, 'home', return_value=self.home), redirect_stderr(StringIO()) as error:
            with self.assertRaises(SystemExit) as exc:
                main([str(self.run_dir), self.cycle.name])
        self.assertEqual(exc.exception.code, 1)
        self.assertIn('Не удалось прочитать', error.getvalue())
        self.assertFalse((self.home / 'Downloads').exists())
