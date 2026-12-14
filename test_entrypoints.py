"""Standalone entry points stay usable without installing a Python package."""
from pathlib import Path
import subprocess
import sys
import unittest
import tempfile
import json
import shutil


class EntrypointTests(unittest.TestCase):
    def invoke(self, *args):
        return subprocess.run([sys.executable, str(Path(__file__).with_name('sdd')), *args],
                              text=True, capture_output=True, timeout=20)

    def test_help_and_version_need_no_config_or_cli(self):
        for flag in ('--help', '--version'):
            with self.subTest(flag=flag):
                result = self.invoke(flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('SDD' if flag == '--version' else 'web', result.stdout)

    def test_entrypoint_delegates_arguments_without_package_install(self):
        for command in ('web', 'controller', 'browser-check', 'view', 'inventory', 'bind-read', 'delegate'):
            with self.subTest(command=command):
                result = self.invoke(command, '--help')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout.lower())

    def test_launcher_preserves_unicode_arguments_and_exit_code(self):
        with tempfile.TemporaryDirectory(prefix='sdd launcher ') as directory:
            root = Path(directory)
            shutil.copyfile(Path(__file__).with_name('sdd'), root/'sdd')
            (root/'operator_web.py').write_text('import json,sys\nprint(json.dumps(sys.argv[1:]))\nraise SystemExit(17)\n')
            result = subprocess.run([sys.executable, str(root/'sdd'), 'web', '--config', 'юникод with spaces'],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertEqual(json.loads(result.stdout), ['--config', 'юникод with spaces'])

    def test_unknown_command_never_starts_controller(self):
        result = self.invoke('not-a-command')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Unknown command', result.stderr)


if __name__ == '__main__':
    unittest.main()
