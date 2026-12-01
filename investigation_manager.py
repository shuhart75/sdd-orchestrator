"""Investigation Manager - orchestrates incident investigation and rule learning.

Monitors recovery incidents, triggers investigation, analyzes root causes,
generates rules, and stores them for controller application.
"""

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any

from incident_investigator import IncidentInvestigator
from root_cause_analyzer import RootCauseAnalyzer
from rule_generator import RuleGenerator
from rule_repository import RuleRepository


logger = logging.getLogger(__name__)


class InvestigationManager:
    """Manages automatic incident investigation and rule learning."""

    def __init__(self, runner):
        self.runner = runner
        self.root = runner.root / 'investigations'
        self.root.mkdir(exist_ok=True)

        # Initialize pipeline components
        self.investigator = IncidentInvestigator(runner)
        self.analyzer = RootCauseAnalyzer(runner)
        self.generator = RuleGenerator(runner)
        self.repository = RuleRepository(runner.root)

        # Track processed incidents to avoid duplicates
        self.processed_incidents = self._load_processed_incidents()
        self.lock = threading.Lock()

        logger.info('Investigation manager initialized')

    def check_and_investigate(self, recovery_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Check recovery incidents and trigger investigation if needed.

        Args:
            recovery_data: Recovery packet from observer

        Returns:
            Summary of investigation results, or None if no new incidents
        """
        incidents = recovery_data.get('incidents', [])
        if not incidents:
            return None

        # Find new incidents that need investigation
        new_incidents = []
        for incident_data in incidents:
            incident_id = incident_data.get('id')
            status = incident_data.get('status')

            # Only investigate failed or exhausted incidents
            if status not in ('failed', 'exhausted'):
                continue

            # Skip already processed
            if self._occurrence(incident_data) in self.processed_incidents:
                continue

            new_incidents.append(incident_data)

        if not new_incidents:
            return None

        logger.info('Found %d new incidents requiring investigation', len(new_incidents))

        results = []
        for incident_data in new_incidents:
            try:
                result = self._investigate_incident(incident_data)
                results.append(result)

                # Mark as processed
                if result.get('rule_stored') and result.get('investigation_saved'):
                    with self.lock:
                        self.processed_incidents.add(self._occurrence(incident_data))
                        try:
                            self._save_processed_incidents()
                        except OSError:
                            self.processed_incidents.discard(self._occurrence(incident_data))
                            raise

            except Exception as e:
                logger.exception('Investigation failed for incident %s: %s',
                               incident_data.get('id'), e)

        return {
            'investigated_count': len(results),
            'rules_generated': sum(1 for r in results if r.get('rule_stored')),
            'results': results
        }

    def _investigate_incident(self, incident_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Run full investigation pipeline for a single incident.

        Args:
            incident_data: Incident from recovery packet

        Returns:
            Investigation result with rule information
        """
        incident_id = incident_data.get('id')
        logger.info('Investigating incident: %s', incident_id)

        # Convert recovery incident to investigation incident format
        incident = self._convert_to_incident(incident_data)

        # Step 1: Investigate
        investigation = self.investigator.investigate(incident)
        logger.info('Investigation completed: %d evidence items, %d timeline events',
                   len(investigation.get('evidence', [])),
                   len(investigation.get('timeline', [])))

        # Step 2: Analyze root cause
        analysis = self.analyzer.analyze(investigation)
        analysis_path = self.root / ('analysis-' + self._occurrence(incident_data) + '.json')
        from controller import save
        save(analysis_path, {'incident_id': incident_id, 'analysis': analysis,
                            'investigation': investigation.get('report_path'), 'verified': False})
        logger.info('Root cause analysis: %s (confidence: %.2f)',
                   analysis.get('root_cause'),
                   analysis.get('confidence', 0))

        # Step 3: Generate rule (if confidence is high enough)
        rule = None
        rule_stored = False

        hypothesis_advice = analysis.get('pattern') == 'llm_analyzed'
        if analysis.get('confidence', 0) >= 0.70 or hypothesis_advice:
            proposed = dict(analysis)
            if hypothesis_advice:
                # Tool-free model output may inform the next guarded execution;
                # it never selects an automatic mutation or confirms a fix.
                proposed['recommended_action'] = 'add_context_rule'
                proposed['root_cause'] = 'Unverified incident hypothesis: ' + str(analysis.get('root_cause'))
            rule = self.generator.generate(proposed, incident)
            logger.info('Rule generated: %s', rule.get('rule_id'))

            # Step 4: Store rule
            if rule.get('rule_type') != 'failed':
                rule_stored = self.repository.store(rule)
                if rule_stored:
                    logger.info('Rule stored successfully: %s', rule.get('rule_id'))
                else:
                    logger.warning('Failed to store rule: %s', rule.get('rule_id'))
        else:
            logger.info('Analysis confidence too low (%.2f), skipping rule generation',
                       analysis.get('confidence', 0))

        return {
            'incident_id': incident_id,
            'investigation_saved': bool(investigation.get('report_path')) and not investigation.get('error'),
            'analysis_path': str(analysis_path),
            'root_cause': analysis.get('root_cause'),
            'confidence': analysis.get('confidence'),
            'pattern': analysis.get('pattern'),
            'recommended_action': analysis.get('recommended_action'),
            'rule_id': rule.get('rule_id') if rule else None,
            'rule_type': rule.get('rule_type') if rule else None,
            'rule_stored': rule_stored
        }

    def _convert_to_incident(self, incident_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Convert recovery incident format to investigation incident format.

        Args:
            incident_data: Incident from recovery packet

        Returns:
            Incident in investigation format
        """
        # Extract task and candidate from incident ID or context
        incident_id = incident_data.get('id', '')
        task_id = incident_data.get('task_id', 'unknown')

        # Try to extract candidate from model field
        model = incident_data.get('model', 'unknown')
        candidate = model  # Use model as candidate identifier

        # Determine incident type from cause/stage
        cause = incident_data.get('cause', '')
        message = incident_data.get('reason') or incident_data.get('evidence_excerpt') or ''
        diagnostic = (cause + ' ' + message).lower()
        stage = incident_data.get('stage', '')

        incident_type = 'recovery_failure'
        if 'artifact' in diagnostic or 'symlink' in diagnostic:
            incident_type = 'service_artifact_error'
        elif 'port' in diagnostic:
            incident_type = 'port_conflict_error'
        elif 'dependency' in diagnostic or 'module' in diagnostic:
            incident_type = 'dependency_error'
        elif 'timeout' in diagnostic:
            incident_type = 'timeout_error'

        return {
            'type': incident_type,
            'message': message,
            'task': task_id,
            'candidate': candidate,
            'timestamp': incident_data.get('updated_at', datetime.now().isoformat()),
            'context': {
                'recovery_id': incident_id,
                'stage': stage,
                'cause': cause,
                'action': incident_data.get('action', ''),
                'status': incident_data.get('status', ''),
                'attempt': incident_data.get('attempt', 0),
                'verification': incident_data.get('verification', ''),
                'evidence_excerpt': incident_data.get('evidence_excerpt', '')
            }
        }

    def get_applicable_rules(self, task: Optional[str] = None,
                            when: Optional[str] = None, rule_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Get rules applicable to current context.

        Args:
            task: Task name (optional)
            when: Execution timing (optional)

        Returns:
            List of applicable rules
        """
        return self.repository.query(task=task, when=when, rule_type=rule_type, enabled_only=True)

    @staticmethod
    def _occurrence(incident):
        import operator_questions
        return operator_questions.fingerprint({k: incident.get(k) for k in
            ('id', 'updated_at', 'attempt', 'occurrences', 'reason', 'evidence_excerpt')})

    def get_stats(self) -> Dict[str, Any]:
        """
        Get investigation and rule statistics.

        Returns:
            Statistics dictionary
        """
        repo_stats = self.repository.get_stats()

        return {
            'investigations_completed': len(self.processed_incidents),
            'rules_total': repo_stats.get('total_rules', 0),
            'rules_enabled': repo_stats.get('enabled_rules', 0),
            'rules_applied': repo_stats.get('total_applications', 0),
            'incidents_prevented': repo_stats.get('total_prevented_incidents', 0),
            'rules_by_type': repo_stats.get('rules_by_type', {}),
            'top_performers': repo_stats.get('top_performers', []),
            'underperformers': repo_stats.get('underperformers', [])
        }

    def record_rule_application(self, rule_id: str, success: bool,
                               prevented_incident: bool = False) -> bool:
        """
        Record that a rule was applied.

        Args:
            rule_id: Rule that was applied
            success: Whether application succeeded
            prevented_incident: Whether rule prevented an incident

        Returns:
            True if recorded successfully
        """
        return self.repository.record_application(rule_id, success, prevented_incident)

    def disable_rule(self, rule_id: str, reason: str = '') -> bool:
        """
        Disable a problematic rule.

        Args:
            rule_id: Rule to disable
            reason: Reason for disabling

        Returns:
            True if disabled successfully
        """
        return self.repository.disable(rule_id, reason)

    def enable_rule(self, rule_id: str) -> bool:
        """
        Re-enable a disabled rule.

        Args:
            rule_id: Rule to enable

        Returns:
            True if enabled successfully
        """
        return self.repository.enable(rule_id)

    def export_rules(self, output_file: Path) -> bool:
        """
        Export all rules for backup or sharing.

        Args:
            output_file: Path to export file

        Returns:
            True if exported successfully
        """
        return self.repository.export(output_file)

    def import_rules(self, input_file: Path, merge: bool = True) -> Dict[str, Any]:
        """
        Import rules from export file.

        Args:
            input_file: Path to import file
            merge: If True, merge with existing; if False, replace

        Returns:
            Import result summary
        """
        return self.repository.import_rules(input_file, merge)

    def _load_processed_incidents(self) -> set:
        """Load set of already processed incident IDs."""
        processed_file = self.root / 'processed.json'
        if not processed_file.exists():
            return set()

        try:
            with open(processed_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return set(data.get('incidents', []))
        except Exception as e:
            logger.warning('Failed to load processed incidents: %s', e)
            return set()

    def _save_processed_incidents(self):
        """Save set of processed incident IDs."""
        processed_file = self.root / 'processed.json'
        from controller import save
        save(processed_file, {'incidents': sorted(self.processed_incidents),
                              'updated_at': datetime.now().isoformat()})
