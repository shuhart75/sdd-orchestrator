"""Project setup, stdio handshake and instructions for each role."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lead
import lead_connect as connect
from lead_control import prompt
from lead_mcp import Server


class ProjectConnection(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name).resolve() / 'проект 1'
        self.project.mkdir()
        self.path = self.project / '.gigacode' / 'settings.json'
        self.config = connect.entry(self.project, True, True)

    def test_cli_check_has_no_project_side_effects(self):
        result = subprocess.check_output(
            [sys.executable, str(connect.SDD), 'lead-connect', '--check', '--allow-run', '--allow-control'],
            cwd=self.project, encoding='utf-8', timeout=45,
        )
        info = json.loads(result)
        self.assertEqual('available', info['status'])
        self.assertEqual(19, len(info['stdio']))
        self.assertTrue(
            {'v2_handoff', 'v2_note', 'v2_result', 'v2_revise', 'v2_combine'} <= set(info['stdio'])
        )
        self.assertEqual(str(self.project), info['project'])
        self.assertEqual([], list(self.project.iterdir()))

    def test_stdio_scopes_are_explicit(self):
        for run, control in ((False, False), (True, False), (False, True)):
            tools = connect.probe(connect.entry(self.project, run, control))
            self.assertEqual(run, 'lead_run' in tools)
            self.assertEqual(control, 'lead_answer' in tools)
            self.assertNotIn('v2_combine', tools)

    def test_install_preserves_other_settings_and_dirty_files(self):
        dirty = self.project / 'uncommitted.md'
        dirty.write_bytes(b'work in progress')
        original = b'{\r\n "x": ["mcpServers", {"v": "}"}], "mcpServers" : { "other":{"token":"sdd-secret-sentinel-72de91"}}}'
        self.path.parent.mkdir()
        self.path.write_bytes(original)
        args = ['connect', '--project', str(self.project), '--install', '--allow-run', '--allow-control']
        with (
            patch.object(sys, 'argv', args), patch.object(connect, 'find_cli', return_value='gigacode'),
            patch('builtins.print') as output,
        ):
            connect.main()
            self.assertEqual('installed', json.loads(output.call_args.args[0])['status'])
            self.assertNotIn('sdd-secret-sentinel-72de91', str(output.call_args))
            data = self.path.read_bytes()
            self.assertIn(b'\r\n "x"', data)
            self.assertTrue(data.endswith(b' "other":{"token":"sdd-secret-sentinel-72de91"}}}'))
            expected = json.loads(original)
            expected['mcpServers']['sdd-lead'] = self.config
            self.assertEqual(expected, json.loads(data))
            with patch.object(connect, 'install', side_effect=AssertionError):
                connect.main()
            self.assertEqual('configured', json.loads(output.call_args.args[0])['status'])
        self.assertEqual(b'work in progress', dirty.read_bytes())
        self.assertEqual([self.path], list(self.path.parent.iterdir()))

    def test_new_file_and_existing_maps(self):
        for original in (None, b'{}', b' {"keep": 1}', b'{"mcpServers":{}}', b'{"mcpSe\\u0072vers":{ }}'):
            new = connect.prepare(original, self.config)
            self.assertEqual(self.config, json.loads(new)['mcpServers']['sdd-lead'])
            self.assertEqual(new, connect.prepare(new, self.config))
        connect.install(self.project, None, connect.prepare(None, self.config))
        self.assertEqual(self.config, json.loads(self.path.read_bytes())['mcpServers']['sdd-lead'])

    def test_reject_conflicts_or_ambiguous_settings(self):
        for original in (b'', b'[]', b'{"mcpServers":[]}', b'{"key":1,"key":2}',
                         b'{"mcpServers":{"sdd-lead":null}}', b'{"mcpServers":{"sdd-lead":{"trust":true}}}',
                         connect.prepare(None, connect.entry(self.project, False, False))):
            with self.assertRaises(ValueError):
                connect.prepare(original, self.config)

    def test_concurrent_settings_not_overwritten(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b'{"edited":true}')
        for previous in (None, b'{}'):
            with self.assertRaises((OSError, ValueError)):
                connect.install(self.project, previous, connect.prepare(previous, self.config))
            self.assertEqual(b'{"edited":true}', self.path.read_bytes())
            self.assertEqual([self.path], list(self.path.parent.iterdir()))

    def test_home_and_child_are_protected(self):
        with self.assertRaises(ValueError):
            connect.settings_path(Path.home().resolve())
        with (patch.dict(os.environ, SDD_LEAD_CHILD='1'), patch.object(sys, 'argv', ['connect', '--install']),
              self.assertRaises(ValueError)):
            connect.main()

    @unittest.skipIf(os.name == 'nt', 'Creating symlinks can require elevation on Windows')
    def test_linked_settings_are_rejected(self):
        self.path.parent.symlink_to(self.project.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            connect.settings_path(self.project)
        self.path.parent.unlink()
        self.path.parent.mkdir()
        self.path.symlink_to(self.project.parent / 'missing')
        with self.assertRaises(ValueError):
            connect.settings_path(self.project)

    def test_instructions_match_capabilities(self):
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}
        for run in (False, True):
            for control in (False, True):
                result = Server(self.project, run, control).handle(request)['result']
                self.assertEqual(run, 'lead_run' in result['instructions'])
                self.assertEqual(control, 'lead_answer' in result['instructions'])
                self.assertEqual(run and control, 'v2_handoff' in result['instructions'])
                self.assertEqual(run and control, 'read_tasks' in result['instructions'])
                self.assertIn('review_passed', result['instructions'])
        with patch.dict(os.environ, SDD_LEAD_CHILD='1'):
            self.assertNotIn('instructions', Server(self.project, True, True).handle(request)['result'])

    def test_review_and_control_have_distinct_output_rules(self):
        request = {
            'goal': 'short', 'criteria': ['only requested fields'], 'jobs': 2,
            'materials': [], 'suggestions': [], 'review': None,
        }
        control = prompt(request, 'control', [], 60, lead.RULES)
        review = prompt(request, 'review', [], 60, lead.RULES)
        self.assertIn('При точном формате оставь только', control)
        self.assertIn('Цифры, даты и цитаты сверяй с первоисточником', review)
        for text in (control, review):
            self.assertNotIn('ограничениями и оставшимися вопросами', text)
            self.assertIn('tool_errors', text)
            self.assertEqual(request['criteria'], json.loads(text.splitlines()[-1])['criteria'])
