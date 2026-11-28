"""Extraction keeps saved run identity and retry budgets while preserving adapters."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import bootstrap
import browser_check
import retry_budget


class RelocationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def fixture_runtime(self):
        runtime = self.root/'runtime'
        runtime.mkdir()
        (runtime/'runner.py').write_text('runtime bytes', encoding='utf-8')
        self.addCleanup(patch.stopall)
        patch.object(retry_budget, '__file__', str(runtime/'retry_budget.py')).start()
        return runtime

    def mapping(self, runtime, actual, old='a'*64):
        value = {'schema': 1, 'extracted_revision': old, 'packaged_revision': actual}
        (runtime/'runtime-compatibility.json').write_text(json.dumps(value), encoding='utf-8')
        return value

    def test_matching_package_preserves_saved_counters_and_paths(self):
        runtime = self.fixture_runtime()
        actual = retry_budget.runtime_revision()
        self.mapping(runtime, actual)
        state = {'runtime_revision': 'a'*64, 'failures': 6, 'strategy': 2,
                 'workspace': str(self.root/'saved run/work/main'), 'evidence_files': {'receipt': 'hash'},
                 'external_blocker': 'operator decision'}
        before = copy.deepcopy(state)
        self.assertEqual(retry_budget.runtime_revision(), 'a'*64)
        self.assertFalse(retry_budget.renew(state, {'failures': 0, 'strategy': 0}, retry_budget.runtime_revision()))
        self.assertEqual(state, before)

    def test_later_code_change_gets_real_revision_and_normal_budget_history(self):
        runtime = self.fixture_runtime()
        actual = retry_budget.runtime_revision()
        self.mapping(runtime, actual)
        (runtime/'runner.py').write_text('runtime changed', encoding='utf-8')
        new = retry_budget.runtime_revision()
        self.assertNotEqual(new, actual)
        self.assertNotEqual(new, 'a'*64)
        state = {'runtime_revision': 'a'*64, 'failures': 6, 'workspace': 'preserved'}
        self.assertTrue(retry_budget.renew(state, {'failures': 0}, new))
        self.assertEqual(state['budget_history'][0]['counters']['failures'], 6)
        self.assertEqual(state['workspace'], 'preserved')

    def test_bad_mapping_falls_back_to_actual_bytes(self):
        runtime = self.fixture_runtime()
        actual = retry_budget.runtime_revision()
        good = self.mapping(runtime, actual)
        values = [None, [], {}, {**good, 'schema': True}, {**good, 'schema': 2},
                  {**good, 'extracted_revision': 'bad'}, {**good, 'packaged_revision': 'b'*64},
                  {**good, 'packaged_revision': []}, {**good, 'extra': 'ignored?'}]
        mapping = runtime/'runtime-compatibility.json'
        for value in values:
            with self.subTest(value=value):
                mapping.write_text(json.dumps(value), encoding='utf-8')
                self.assertEqual(retry_budget.runtime_revision(), actual)
        for raw in ('{broken', ' '*4097, '['*2000):
            mapping.write_text(raw, encoding='utf-8')
            self.assertEqual(retry_budget.runtime_revision(), actual)
        mapping.unlink()
        self.assertEqual(retry_budget.runtime_revision(), actual)

    def test_symlink_mapping_cannot_claim_compatibility(self):
        runtime = self.fixture_runtime()
        actual = retry_budget.runtime_revision()
        value = self.mapping(runtime, actual)
        mapping = runtime/'runtime-compatibility.json'
        mapping.unlink()
        outside = self.root/'external.json'
        outside.write_text(json.dumps(value), encoding='utf-8')
        try:
            mapping.symlink_to(outside)
        except OSError:
            self.skipTest('symlinks require platform privilege')
        self.assertEqual(retry_budget.runtime_revision(), actual)

    def test_adapter_root_restores_declared_repository_discovery(self):
        home = self.root/'home'; home.mkdir()
        harness = home/'Documents/analyst-harness'; harness.mkdir(parents=True)
        runtime = home/'Applications/sdd-orchestrator'; runtime.mkdir(parents=True)
        (runtime/'.git').mkdir()
        code = home/'projects/code'; code.mkdir(parents=True)
        (harness/'.analyst-workspace.json').write_text(json.dumps({'code': {'path': str(code)}}), encoding='utf-8')
        roots = bootstrap.workspace_roots(home, runtime/'bootstrap.py', {'SDD_HARNESS_ROOT': str(harness)})
        self.assertEqual(roots, [home/'work', harness, runtime])
        with patch.object(bootstrap, 'is_product_repo', side_effect=lambda p: p == code):
            self.assertEqual(bootstrap.declared_code_roots(harness), [code])
        self.assertEqual(bootstrap.workspace_roots(home, runtime/'bootstrap.py', {}), [home/'work', runtime])

    def test_invalid_adapter_roots_do_not_expand_scan_scope(self):
        for value in ('relative-path', str(self.root/'missing'), str(self.root), str(Path(self.root.anchor))):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bootstrap.workspace_roots(self.root, self.root/'launcher.py', {'SDD_HARNESS_ROOT': value})

    def test_existing_platform_state_locations_are_unchanged(self):
        self.assertEqual(bootstrap.app_root(self.root, 'darwin', {}), self.root/'Library/Application Support/GigaCode SDD')
        self.assertEqual(bootstrap.app_root(self.root, 'linux', {}), self.root/'.local/state/gigacode-sdd')
        self.assertEqual(bootstrap.app_root(self.root, 'win32', {}), self.root/'AppData/Local/GigaCode SDD')

    def test_browser_legacy_harness_argument_never_shadows_installed_runtime(self):
        harness = self.root/'legacy harness'; harness.mkdir()
        argv = ['browser_check.py', '--harness', str(harness), '--config', str(self.root/'missing.json'),
                '--url', 'http://127.0.0.1:8080']
        previous_path = list(sys.path)
        try:
            with patch.object(sys, 'argv', argv), self.assertRaises(FileNotFoundError):
                browser_check.main()
            self.assertEqual(sys.path[0], str(Path(browser_check.__file__).resolve().parent))
            self.assertNotIn(str(harness/'tools/gigacode-sdd'), sys.path)
        finally:
            sys.path[:] = previous_path


if __name__ == '__main__':
    unittest.main()
