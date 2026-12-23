"""Guarded copy sessions never fall back to an unguarded client."""

import json
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_v2_native_edit as fixture
from v2 import engine, mcp, native_edit, tool_guard


class GuardedEdit(unittest.TestCase):
    mock = fixture.NativeEdit.mock
    start = fixture.NativeEdit.start
    run_group = fixture.NativeEdit.run_group
    setUp = fixture.NativeEdit.setUp
    tearDown = fixture.NativeEdit.tearDown

    def session(self, executable, cwd, prompt, path, **kwargs):
        self.assertEqual('protected-cli', executable[0])
        self.assertEqual(cwd.parent, Path(kwargs['env']['TMPDIR']).parent)
        return fixture.NativeEdit.session(self, executable, cwd, prompt, path, **kwargs)

    def test_client_never_starts_without_enforcement(self):
        with patch.object(tool_guard, 'prepare', side_effect=ValueError('probe failed')):
            self.start(guarded_tools=True, turns=8)
            out = self.run_group()
        self.assertEqual([], self.calls)
        self.assertEqual('blocked', out['status'])
        attempt, = out['execution']['attempts']
        self.assertEqual('unavailable', attempt['tool_guard'])
        self.assertEqual('guard', attempt['stop_reason'])
        self.assertNotIn('diff', out['proposal'])

    def test_per_session_probe_only_editor_gets_paths(self):
        with patch.object(tool_guard, 'prepare', side_effect=lambda *args: ['protected-cli']) as probe:
            self.start(guarded_tools=True, native_edit=[fixture.A])
            out = self.run_group('plan', ('draft', {fixture.A: 'new'}), fixture.OK)
        self.assertTrue(out['review_passed'])
        self.assertTrue(out['boundaries']['guarded_tools'])
        self.assertEqual([[], [fixture.A], []], [args.args[2] for args in probe.call_args_list])
        for args, rules in zip(probe.call_args_list, self.rules):
            self.assertFalse(args.args[5].exists())
            self.assertIn('run_shell_command', rules['permissions']['deny'])
            self.assertIn('exec', rules['tools']['exclude'])
        self.assertEqual([[], [f'Edit(./{fixture.A})'], []],
                         [r['permissions']['allow'] for r in self.rules])
        self.assertEqual(['passed'] * 3, [r['tool_guard'] for r in out['execution']['attempts']])

    def test_out_of_scope_review_cannot_release_a_patch(self):
        with patch.object(tool_guard, 'prepare', return_value=['protected-cli']):
            self.start(guarded_tools=True)
            out = self.run_group('plan', ('draft', {fixture.A: 'new'}), (fixture.OK, {}, 'outside'))
        self.assertEqual('blocked', out['status'])
        self.assertFalse(out['review_passed'])
        self.assertNotIn('diff', out['proposal'])
        self.assertEqual('rejected', out['execution']['attempts'][-1]['tool_guard'])

    def test_incompatible_options(self):
        with self.assertRaises(ValueError):
            self.start(guarded_tools=True, allow_agent=True)
        with self.assertRaises(ValueError):
            engine.start(self.project, 'read', goal='g', criteria=['c'], guarded_tools=True)
        with self.assertRaises(ValueError):
            mcp.call(self.project, 'v2_run', {'guarded_tools': True})
        self.launch.assert_not_called()


class Isolation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name).resolve()
        self.project = path / 'project'
        self.store = path / 'run'
        self.root = self.store / 'private copy'
        self.scratch = self.store / 'cache'
        self.log = self.store / 'turn-1'
        for folder in (self.project, self.store, self.root, self.scratch, self.log):
            folder.mkdir()
        (self.project / 'source').write_text('not selected')
        (path / 'unrelated').write_text('not selected')
        (self.store / 'request.json').write_text('{}')
        (self.root / 'doc.md').write_text('old')
        (self.root / 'ref.md').write_text('source')
        native_edit.configure(self.root, ['doc.md'], guarded=True)

    def prepare(self, names):
        return tool_guard.prepare(str(tool_guard._interpreter()), self.root, names, self.project,
                                  self.log, self.scratch, 10)

    def test_no_shell_wrapper_or_unavailable_backend(self):
        script = self.scratch / 'wrapper'
        script.write_text('#!/bin/sh\nexit 0')
        with self.assertRaises(ValueError):
            tool_guard._executable(script)
        with patch.object(tool_guard, 'SANDBOX', self.scratch / 'absent'):
            with self.assertRaises(ValueError):
                self.prepare([])

    def test_reject_false_probe_and_path_substitution(self):
        with patch.object(tool_guard.sys, 'platform', 'darwin'), \
                patch.object(tool_guard, 'SANDBOX', Path(sys.executable)), \
                patch.object(tool_guard, '_executable', return_value=[sys.executable]), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'')) as probe:
            with self.assertRaises(ValueError):
                self.prepare(['../request.json'])
            probe.assert_not_called()
            with self.assertRaises(ValueError):
                self.prepare(['doc.md'])
            probe.assert_called_once()
            self.assertNotIn('old', probe.call_args.args[0])
            self.assertEqual(subprocess.DEVNULL, probe.call_args.kwargs['stdin'])

    @unittest.skipUnless(Path('/bin/sh').is_file(), 'POSIX shell')
    def test_shell_replacing_the_probe_cannot_look_like_success(self):
        # Use the same harmless command without a guard as a negative control.
        result = subprocess.run([sys.executable, '-I', '-B', '-S', '-c', tool_guard._PROBE],
                                capture_output=True, timeout=10)
        self.assertEqual(3, result.returncode)
        self.assertNotIn(b'GUARD_OK', result.stdout)

    @unittest.skipUnless(sys.platform == 'darwin', 'Seatbelt on the pilot Mac')
    def test_real_mac_shell_read_and_edit_boundaries(self):
        program = """
import os, subprocess, sys
from pathlib import Path
def denied(action):
    try:
        action()
    except PermissionError:
        return
    raise SystemExit('unexpected grant')
denied(lambda: os.execv('/bin/sh', ['sh', '-c', 'exit 3']))
denied(lambda: subprocess.run(['/bin/sh', '-c', 'exit 0']))
denied(lambda: Path(sys.argv[1]).read_bytes())
denied(lambda: Path(sys.argv[1]).parents[1].joinpath('unrelated').read_bytes())
denied(lambda: Path('ref.md').write_text('bad'))
denied(lambda: Path('.gigacode/settings.json').write_text('bad'))
assert Path('ref.md').read_text() == 'source'
if sys.argv[2] == 'editor':
    Path('doc.md').write_text('edited')
else:
    denied(lambda: Path('doc.md').write_text('bad'))
print('verified')
"""
        # Only a synthetic fixture may expose diagnostic stderr in CI.
        run = subprocess.run

        def checked_probe(argv, **kwargs):
            result = run(argv, **kwargs)
            if result.returncode:
                # Diagnose which operation prevents an empty interpreter from
                # starting. Never run a task or the guard probe with a partial policy.
                startup = {}
                for key in ('all', 'process-', 'file-read', 'file-write'):
                    lines = argv[2].splitlines()
                    profile = '\n'.join(s for s in lines if key == 'all' or key in s
                                        or s in ('(version 1)', '(allow default)'))
                    empty = [*argv[:2], profile, *argv[3:argv.index('-c')], '-c', 'pass']
                    startup[key] = run(empty, **kwargs).returncode
                self.fail(f'probe {result.returncode}, startup {startup}, '
                          f'interpreter {argv[3]}, stderr {result.stderr!r}')
            return result

        for names in ([], ['doc.md']):
            with patch.object(subprocess, 'run', side_effect=checked_probe):
                cmd = self.prepare(names)
            with (self.log / 'stdout.jsonl').open('wb') as stream:
                result = subprocess.run(
                    [*cmd, '-I', '-B', '-S', '-c', program, str(self.project / 'source'),
                     'editor' if names else 'reader'],
                    cwd=self.root, stdout=stream, stderr=subprocess.PIPE, timeout=10,
                )
            self.assertEqual(0, result.returncode, result.stderr.decode())
            self.assertEqual('verified', (self.log / 'stdout.jsonl').read_text().strip())
            self.assertEqual('edited' if names else 'old', (self.root / 'doc.md').read_text())
        self.assertEqual('source', (self.root / 'ref.md').read_text())
        self.assertTrue(json.loads((self.root / '.gigacode/settings.json').read_text()))


class ClientLauncher(unittest.TestCase):
    MACH = b'\xcf\xfa\xed\xfe' + b'fixture'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cli = self.home / 'bin' / 'gigacode'
        self.target = self.home / 'client' / 'gigacode'
        self.node = self.home / 'node'
        self.write(self.target, self.MACH)

    @staticmethod
    def write(path, data):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o700)

    def forward(self, line):
        self.write(self.cli, ('#!/bin/bash\n' + line + '\n').encode())

    def test_literal_bash_launcher_never_enters_command(self):
        for line in [f'{self.target} "$@"', f'# comment\n\nexec "{self.target}" "$@"',
                     f"\t'{self.target}'\t\"$@\" "]:
            self.forward(line)
            details = {}
            with patch.object(subprocess, 'run', side_effect=AssertionError):
                self.assertEqual(tool_guard._executable(self.cli, details=details), [str(self.target)])
            self.assertEqual(details, {'entry': 'bash', 'target': 'native'})
        spaced = self.home / 'with spaces' / 'gigacode'
        self.write(spaced, self.MACH)
        self.forward(f'"{spaced}" "$@"')
        self.assertEqual(tool_guard._executable(self.cli), [str(spaced)])

    def test_node_entry_and_forwarded_symlink_use_native_node_directly(self):
        entry = self.home / 'package' / 'cli.js'
        self.write(entry, b'#!/usr/bin/env node\n// fixture')
        self.write(self.node, self.MACH)
        self.target.unlink()
        self.target.symlink_to(entry)
        self.forward(f'{self.target} "$@"')
        with patch.object(shutil, 'which', return_value=str(self.node)):
            for cli in (self.cli, self.target):
                self.assertEqual(tool_guard._executable(cli), [str(self.node), str(entry)])

    def test_no_shell_syntax_other_actions_or_partial_parsing(self):
        valid = f'{self.target} "$@"'
        for text in ('', 'exit 0', 'gigacode "$@"', './gigacode "$@"',
                     f'{self.target} $@', f"{self.target} '$@'", f'{self.target} --other "$@"',
                     'export VAR=secret\n' + valid, 'cd /\n' + valid, valid + '\n' + valid,
                     valid + ' > /tmp/result', valid + '; true', valid + ' &', valid + '\nexit 0',
                     '/tmp/../bin/gigacode "$@"', '/tmp/$HOME/gigacode "$@"',
                     '"/tmp/$(id)/gigacode" "$@"', '/tmp/*/gigacode "$@"', '/bin/bash "$@"',
                     valid + '\n#' + 'x' * 4096 + '\nexit 0', valid + '\0'):
            with self.subTest(text=text[:60]):
                self.forward(text)
                with self.assertRaises(tool_guard.LauncherError) as caught:
                    tool_guard._executable(self.cli)
                self.assertNotIn(str(self.home), str(caught.exception))
                self.assertNotIn('secret', str(caught.exception))

    def test_missing_disabled_nested_recursive_and_redirected_targets_fail_closed(self):
        self.forward(f'{self.target} "$@"')
        self.target.chmod(0o600)
        with self.assertRaises(tool_guard.LauncherError):
            tool_guard._executable(self.cli)
        self.target.unlink()
        with self.assertRaises(tool_guard.LauncherError):
            tool_guard._executable(self.cli)
        self.write(self.target, self.cli.read_bytes())
        with self.assertRaises(tool_guard.LauncherError):
            tool_guard._executable(self.cli)
        self.target.unlink()
        other = self.home / 'bash'
        self.write(other, self.MACH)
        self.target.symlink_to(other)
        with self.assertRaises(tool_guard.LauncherError):
            tool_guard._executable(self.cli)
        self.forward(f'{self.cli} "$@"')
        with self.assertRaises(tool_guard.LauncherError):
            tool_guard._executable(self.cli)

    def test_reject_missing_node_and_shell_disguised_as_runtime(self):
        self.forward(f'{self.target} "$@"')
        self.write(self.target, b'#!/usr/bin/env node\n')
        self.write(self.node, b'#!/bin/bash\nexit 0')
        for name in (None, str(self.node)):
            with patch.object(shutil, 'which', return_value=name), self.assertRaises(tool_guard.LauncherError):
                tool_guard._executable(self.cli)

    @unittest.skipUnless(sys.platform == 'darwin', 'Seatbelt on the pilot Mac')
    def test_real_mac_profile_allows_only_resolved_client(self):
        self.forward(f'{self.target} "$@"')
        shutil.copyfile('/usr/bin/true', self.target)
        project = self.home / 'project'
        root = self.home / 'run' / 'copy'
        scratch = root.parent / 'scratch'
        for folder in (project, root, scratch):
            folder.mkdir(parents=True)
        (root.parent / 'request.json').write_text('{}')
        native_edit.configure(root, [], guarded=True)
        command = tool_guard.prepare(self.cli, root, [], project, root.parent / 'turn', scratch, 10)
        self.assertEqual(command[3:], [str(self.target)])
        self.assertNotIn(str(self.cli), command[2])
        self.assertNotIn('/bin/bash', command[2])
        self.assertEqual(command[2].count('(allow process-exec '), 1)
        subprocess.run(command, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True)
