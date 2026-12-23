from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from controller import read
import operator_task


class WebLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_web_command_help(self):
        launcher = Path(__file__).resolve().parents[1] / 'sdd'
        for args, expected in [(('--help',), 'web'), (('web', '--help'), 'usage:')]:
            result = subprocess.run([sys.executable, str(launcher), *args],
                                    text=True, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(expected, result.stdout.lower())

    def test_packet_keeps_original_text_and_cannot_write_attachment_paths(self):
        subprocess.run(['git', 'init', '-q', str(self.root/'project')], check=True)
        brief = dict(project=str(self.root/'project'), title='Task', description='Make it work',
                     criteria='Works offline\nKeeps data', constraints='Do not delete', references='https://example.org',
                     attachments=[{'name': '../../outside.txt', 'text': 'reference text'}])
        result = operator_task.packet(self.root, brief)
        requirements = Path(result['file']).read_text(encoding='utf-8')
        self.assertIn('REQ-TASK-003', requirements)
        self.assertIn('Make it work', requirements)
        self.assertEqual(read(Path(result['packet'])/'task-brief.json'), brief)
        self.assertFalse((self.root/'outside.txt').exists())
        self.assertTrue((Path(result['packet'])/'reference-1.txt').exists())
