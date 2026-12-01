"""Regression coverage for the December service/recovery audit."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock, patch

from controller import read, save
import managed_services as ms
import operator_questions as oq
from rule_repository import RuleRepository
from rule_applicator import RuleApplicator
from rule_generator import RuleGenerator


class ServiceSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runner = SimpleNamespace(root=self.root, cfg={}, logger=Mock(), progress=Mock())
        self.manager = ms.Manager(self.runner)
        save(self.root / 'config.json', {'requirements_sha256': 'requirements'})

    def record(self, letter, name='frontend', port=3002):
        identity = letter * 64
        value = {'identity': identity, 'status': 'stopped', 'spec': {'id': name, 'ports': [port]}}
        save(self.manager.folder / identity / 'service.json', value)
        return value

    def test_legacy_versions_ask_before_any_launch_and_remember_selection(self):
        a, b = self.record('a'), self.record('b')
        self.record('c', 'backend', 8082)
        with patch.object(self.manager, 'ensure') as launch:
            with self.assertRaises(oq.WaitingForOperator):
                self.manager.restore(threading.Event())
            launch.assert_not_called()
            question = oq.questions(self.root, pending_only=True)[0]
            oq.answer(self.root, question['id'], b['identity'])
            self.manager.restore(threading.Event())
            self.assertEqual({c.args[0] for c in launch.call_args_list}, {'b' * 64, 'c' * 64})
        self.assertEqual(self.manager._selection()['frontend'], b['identity'])
        self.assertEqual(read(self.manager.folder / a['identity'] / 'service.json'), a)

    def test_selected_port_conflict_blocks_every_launch(self):
        self.record('a')
        self.record('b', 'other')
        with patch.object(self.manager, 'ensure') as launch:
            with self.assertRaisesRegex(ValueError, 'conflict'):
                self.manager.restore(threading.Event())
            launch.assert_not_called()

    def test_restart_uses_selected_version_not_historical_count(self):
        self.record('a')
        self.record('b')
        save(self.manager.folder / 'selected.json', {'frontend': 'b' * 64})
        with patch.object(self.manager, 'ensure', return_value={'status': 'ready'}) as launch:
            self.manager.restart('frontend', threading.Event())
            self.assertEqual(launch.call_args.args[0], 'b' * 64)


class RuleRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.a, self.b = RuleRepository(self.root), RuleRepository(self.root)

    def rule(self, identity='rule_test'):
        return {'rule_id': identity, 'rule_type': 'context_addition', 'confidence': .8,
                'action': 'add_agent_instruction', 'applicable_to': {'tasks': ['be'], 'when': 'agent_initialization'},
                'execution': {'content': 'Inspect actual evidence; do not waive checks.'}}

    def test_new_rules_and_enable_changes_visible_to_existing_reader(self):
        self.assertTrue(self.a.store(self.rule()))
        self.assertEqual(len(self.b.query(task='be')), 1)
        self.assertTrue(self.a.disable('rule_test'))
        self.assertEqual(self.b.query(task='be'), [])
        self.assertTrue(self.b.enable('rule_test'))
        self.assertEqual(len(self.a.query(task='be')), 1)

    def test_independent_writers_do_not_lose_stats(self):
        self.a.store(self.rule())
        threads = [threading.Thread(target=lambda repo=repo: [repo.record_application('rule_test', True) for _ in range(10)])
                   for repo in (self.a, self.b)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.a.get_stats('rule_test')['applied_count'], 20)

    def test_failed_index_write_is_not_reported_as_stored(self):
        with patch.object(self.a, '_save_index', side_effect=OSError('disk full')):
            self.assertFalse(self.a.store(self.rule()))

    def test_traversal_rule_id_is_rejected(self):
        self.assertFalse(self.a.store(self.rule('../escape')))
        self.assertFalse((self.root / 'escape.json').exists())

    def test_context_additions_reach_integration(self):
        from controller_rule_integration import ControllerRuleIntegration
        integration = ControllerRuleIntegration(SimpleNamespace(root=self.root, cfg={}))
        self.a.store(self.rule())
        self.assertEqual(integration.get_context_additions('be'), [self.rule()['execution']['content']])
        self.assertEqual(integration.get_context_additions('fe'), [])

    def test_integration_error_fails_closed_without_name_error(self):
        from controller_rule_integration import ControllerRuleIntegration
        integration = ControllerRuleIntegration(SimpleNamespace(root=self.root, cfg={}))
        with patch.object(integration.applicator, 'apply_rules', side_effect=OSError('disk')):
            for hook in (integration.apply_after_build, integration.apply_before_execution,
                         integration.apply_before_service_start, integration.apply_before_service_request):
                self.assertTrue(hook('be', str(self.root))['blocked'])

    def test_persisted_python_cannot_signal_process_or_execute_code(self):
        rule = {'rule_id': 'legacy', 'rule_type': 'pre_service_hook', 'action': 'cleanup_port',
                'execution': {'implementation': 'raise AssertionError("must not execute")'}}
        applicator = RuleApplicator(Mock())
        with patch('managed_services.port_open', return_value=True):
            result = applicator._execute_rule(rule, {'service_spec': {'ports': [9999]}})
        self.assertTrue(result['blocked'])
        self.assertFalse(result['success'])
        self.assertFalse(result['prevented_incident'])

    def test_unsupported_workflow_is_not_success(self):
        result = RuleApplicator(Mock())._execute_rule({'rule_id': 'x', 'rule_type': 'workflow_modification'}, {})
        self.assertFalse(result['success'])

    def test_artifact_error_blocks_and_skipped_rule_does_not_inflate_stats(self):
        manager = Mock()
        manager.get_applicable_rules.return_value = [
            {'rule_id': 'skip', 'action': 'install_dependency'},
            {'rule_id': 'broken', 'action': 'dereference_artifacts', 'execution': {'artifact': '../escape'}}]
        result = RuleApplicator(manager).apply_rules('after_build', 'be', {'workspace': str(self.root)})
        self.assertTrue(result['blocked'])
        self.assertEqual(result['skipped_count'], 1)
        self.assertEqual(result['success_count'], 0)
        self.assertEqual(result['applied_count'], 1)
        manager.record_rule_application.assert_called_once_with('broken', False, False)

    def test_occurrence_changes_retry_and_unsaved_investigation_is_not_processed(self):
        from investigation_manager import InvestigationManager
        manager = InvestigationManager(SimpleNamespace(root=self.root))
        incident = {'id': 'same', 'status': 'exhausted', 'updated_at': '2026-12-01T10:00:00Z'}
        with patch.object(manager, '_investigate_incident', return_value={'rule_stored': False, 'investigation_saved': False}) as investigate:
            manager.check_and_investigate({'incidents': [incident]})
            manager.check_and_investigate({'incidents': [incident]})
            self.assertEqual(investigate.call_count, 2)
        with patch.object(manager, '_investigate_incident', return_value={'rule_stored': True, 'investigation_saved': True}) as investigate:
            manager.check_and_investigate({'incidents': [incident]})
            manager.check_and_investigate({'incidents': [incident]})
            manager.check_and_investigate({'incidents': [{**incident, 'occurrences': 2}]})
            self.assertEqual(investigate.call_count, 2)

    def test_model_hypothesis_is_saved_and_delivered_only_as_unverified_advice(self):
        from investigation_manager import InvestigationManager
        manager = InvestigationManager(SimpleNamespace(root=self.root))
        incident = {'id': 'unknown', 'task_id': 'be', 'status': 'failed', 'reason': 'new error'}
        with patch.object(manager.investigator, 'investigate', return_value={'report_path': 'evidence.json'}), \
             patch.object(manager.analyzer, 'analyze', return_value={'root_cause': 'hypothesis', 'confidence': .69,
                 'pattern': 'llm_analyzed', 'recommended_action': 'install_dependency', 'details': {'fix': 'inspect input'}}):
            result = manager._investigate_incident(incident)
        self.assertTrue(result['rule_stored'])
        self.assertTrue(Path(result['analysis_path']).exists())
        rule = manager.repository.get(result['rule_id'])
        self.assertEqual(rule['rule_type'], 'context_addition')
        self.assertIn('Unverified', rule['execution']['content'])
        self.assertFalse(read(result['analysis_path'])['verified'])

    def test_rule_ids_are_unique_and_dependency_is_advice_not_installation(self):
        generator = RuleGenerator(SimpleNamespace(root=self.root))
        ids = {generator._generate_rule_id('test', {'task': 'be'}) for _ in range(100)}
        self.assertEqual(len(ids), 100)
        rule = generator.generate({'recommended_action': 'install_dependency', 'confidence': .9}, {'task': 'be'})
        self.assertEqual(rule['rule_type'], 'context_addition')


class EvidenceRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_recovery_writer_dates_visible_in_metrics(self):
        from run_status import _aggregate_metrics
        from recovery_incidents import _now
        save(self.root / 'recovery/incidents/a.json', {'status': 'exhausted', 'created_at': _now(), 'updated_at': _now()})
        metrics = _aggregate_metrics(self.root, {}, 0, time.time() + 1)
        self.assertEqual(metrics['recovery_exhausted'], 1)
        self.assertIsNotNone(metrics['last_failure_at'])

    def test_metrics_events_survive_accepted_stage_and_empty_checks_not_success(self):
        from run_status import _aggregate_metrics
        events = [{'at': time.time(), 'stage': 'execute', 'ok': True},
                  {'at': time.time(), 'stage': 'checks', 'ok': False}]
        save(self.root / 'progress/a.json', {'stage': 'accepted', 'status': 'accepted', 'model': 'm',
                                           'metrics_events': events})
        metrics = _aggregate_metrics(self.root, {}, 0, time.time() + 1)
        self.assertEqual(metrics['execution_success'], 1)
        self.assertEqual(metrics['check_attempts'], 1)
        self.assertEqual(metrics['check_success'], 0)

    def test_idle_operation_and_completed_run_use_lifecycle(self):
        from stall_detection import detect_stall
        save(self.root / 'state.json', {'status': 'running'})
        save(self.root / 'console-status.json', {'observed_at': time.time(),
             'operations': [{'idle_seconds': 11000, 'title': 'live', 'kind': 'llm'}]})
        self.assertEqual(detect_stall(self.root)['reason'], 'operation_idle')
        save(self.root / 'state.json', {'status': 'complete'})
        self.assertIsNone(detect_stall(self.root))

    def test_metrics_keep_previous_scope_without_double_counting_projection(self):
        from run_status import _aggregate_metrics
        for scope in ('previous', 'current'):
            value = {'task': 'be', 'model': 'm', 'scope': scope, 'metrics_events': [
                {'at': time.time(), 'stage': 'execute', 'ok': True}]}
            save(self.root/'execution-cycles'/scope/'m/candidate.json', value)
        save(self.root/'progress/a.json', value)
        metrics = _aggregate_metrics(self.root, {}, 0, time.time() + 1)
        self.assertEqual(metrics['execution_attempts'], 2)
        self.assertEqual(metrics['execution_success'], 2)

    def test_diagnostic_reads_component_log_and_never_kills_by_port(self):
        import diagnose
        logs = self.root / 'logs'
        logs.mkdir()
        (logs / 'controller.log').write_text('Current controller')
        (logs / 'controller_rule_integration.log').write_text('Controller rule integration enabled')
        self.assertTrue(diagnose.check_controller_logs(self.root)['has_rule_integration'])
        with patch('diagnose.subprocess.run') as run:
            self.assertEqual(diagnose.kill_port_processes([{'port': 3002, 'pids': [777]}]), [])
            run.assert_not_called()

    def test_broken_artifact_uses_recorded_workspace(self):
        from incident_investigator import IncidentInvestigator
        work = self.root / 'workers/be-random'
        work.mkdir(parents=True)
        try:
            (work / 'dist').symlink_to('missing')
        except OSError:
            self.skipTest('Symlinks unavailable')
        save(self.root / 'progress/a.json', {'task': 'be', 'model': 'model', 'workspace': str(work)})
        investigator = IncidentInvestigator(SimpleNamespace(root=self.root))
        value = investigator._inspect_artifact('dist', {'task': 'be', 'candidate': 'model'})
        self.assertTrue(value['found'])
        self.assertTrue(value['symlink_broken'])

    def test_materialization_confines_nested_links_and_detects_cycles(self):
        from artifact_snapshot import materialize, check_tree
        work = self.root / 'work'
        work.mkdir()
        (work / 'real').mkdir()
        (work / 'real/x').write_text('content')
        try:
            (work / 'dist').symlink_to('real', target_is_directory=True)
        except OSError:
            self.skipTest('Symlinks unavailable')
        materialize(work / 'dist', work / 'dist', work)
        self.assertFalse((work / 'dist').is_symlink())
        self.assertEqual((work / 'dist/x').read_text(), 'content')
        (work / 'real/loop').symlink_to('.', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            check_tree(work / 'real', work)
