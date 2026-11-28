"""Standalone entry points stay usable without installing a Python package."""
from pathlib import Path
import subprocess
import sys
import unittest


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
        for command in ('web', 'controller', 'browser-check', 'view', 'inventory'):
            with self.subTest(command=command):
                result = self.invoke(command, '--help')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout.lower())

    def test_unknown_command_never_starts_controller(self):
        result = self.invoke('not-a-command')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Unknown command', result.stderr)


if __name__ == '__main__':
    unittest.main()
