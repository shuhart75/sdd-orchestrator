"""Controller Rule Integration - applies learned rules at key controller moments.

Provides hooks for the controller to apply rules without tight coupling.
"""

from typing import Dict, Optional, Any

from investigation_manager import InvestigationManager
from rule_applicator import RuleApplicator
from logging_setup import setup_logger


class ControllerRuleIntegration:
    """Integration layer between controller and rule system."""

    def __init__(self, runner):
        """
        Initialize rule integration.

        Args:
            runner: Controller runner instance
        """
        self.runner = runner
        self.logger = setup_logger(__name__, runner.root / 'logs')
        self.enabled = runner.cfg.get('rules_enabled', True)

        if self.enabled:
            try:
                self.investigation_manager = InvestigationManager(runner)
                self.applicator = RuleApplicator(self.investigation_manager)
                self.logger.info('Controller rule integration enabled')
            except Exception as e:
                self.logger.warning('Failed to initialize rule integration: %s', e)
                self.enabled = False
                self.investigation_manager = None
                self.applicator = None
        else:
            self.logger.info('Controller rule integration disabled in config')
            self.investigation_manager = None
            self.applicator = None

    def apply_before_build(self, task: str, workspace: str) -> Dict[str, Any]:
        """
        Apply rules before build stage.

        Args:
            task: Task name
            workspace: Workspace path

        Returns:
            Application result with 'blocked' flag
        """
        if not self.enabled:
            return self._disabled_result()

        try:
            context = {
                'stage': 'before_build',
                'workspace': workspace,
                'task': task
            }
            return self.applicator.apply_rules(when='before_build', task=task, context=context)
        except Exception as e:
            self.logger.exception('Rule application failed (before_build): %s', e)
            return self._error_result(e)

    def apply_after_build(self, task: str, workspace: str) -> Dict[str, Any]:
        """
        Apply rules after build stage.

        Args:
            task: Task name
            workspace: Workspace path

        Returns:
            Application result with 'blocked' flag
        """
        if not self.enabled:
            return self._disabled_result()

        try:
            context = {
                'stage': 'after_build',
                'workspace': workspace,
                'task': task
            }
            return self.applicator.apply_rules(when='after_build', task=task, context=context)
        except Exception as e:
            self.logger.exception('Rule application failed (after_build): %s', e)
            return self._error_result(e)

    def apply_before_service_start(self, task: str, workspace: str,
                                   service_spec: Optional[Dict] = None) -> Dict[str, Any]:
        """
        Apply rules before starting a service.

        Args:
            task: Task name
            workspace: Workspace path
            service_spec: Service specification (optional)

        Returns:
            Application result with 'blocked' flag
        """
        if not self.enabled:
            return self._disabled_result()

        try:
            context = {
                'stage': 'before_service_start',
                'workspace': workspace,
                'task': task,
                'service_spec': service_spec
            }
            return self.applicator.apply_rules(when='before_service_start', task=task, context=context)
        except Exception as e:
            self.logger.exception('Rule application failed (before_service_start): %s', e)
            return self._error_result(e)

    def apply_before_service_request(self, task: str, workspace: str, service_spec=None) -> Dict[str, Any]:
        """
        Apply rules before service_request (validation rules).

        Args:
            task: Task name
            workspace: Workspace path

        Returns:
            Application result with 'blocked' flag
        """
        if not self.enabled:
            return self._disabled_result()

        try:
            context = {
                'stage': 'service_request',
                'workspace': workspace,
                'service_spec': service_spec,
                'task': task
            }
            return self.applicator.apply_rules(when='before_service_request', task=task, context=context)
        except Exception as e:
            self.logger.exception('Rule application failed (before_service_request): %s', e)
            return self._error_result(e)

    def apply_before_execution(self, task: str, workspace: str) -> Dict[str, Any]:
        """
        Apply rules before execution stage.

        Args:
            task: Task name
            workspace: Workspace path

        Returns:
            Application result with 'blocked' flag
        """
        if not self.enabled:
            return self._disabled_result()

        try:
            context = {
                'stage': 'before_execution',
                'workspace': workspace,
                'task': task
            }
            return self.applicator.apply_rules(when='before_execution', task=task, context=context)
        except Exception as e:
            self.logger.exception('Rule application failed (before_execution): %s', e)
            return self._error_result(e)

    def get_context_additions(self, task: str) -> list:
        """
        Get context additions (instructions to add to agent prompt).

        Args:
            task: Task name

        Returns:
            List of instruction strings to add to context
        """
        if not self.enabled:
            return []

        try:
            rules = self.investigation_manager.get_applicable_rules(
                task=task, rule_type='context_addition', when='agent_initialization')

            additions = []
            for rule in rules:
                execution = rule.get('execution', {})
                content = execution.get('content', '')
                if content:
                    additions.append(content)

            return additions
        except Exception as e:
            self.logger.exception('Failed to get context additions: %s', e)
            return []

    def get_stats(self) -> Dict[str, Any]:
        """
        Get rule system statistics.

        Returns:
            Statistics dictionary
        """
        if not self.enabled or not self.investigation_manager:
            return {'enabled': False}

        try:
            return {
                'enabled': True,
                **self.investigation_manager.get_stats()
            }
        except Exception as e:
            self.logger.exception('Failed to get rule stats: %s', e)
            return {'enabled': True, 'error': str(e)}

    def _disabled_result(self) -> Dict[str, Any]:
        """Return result when rules are disabled."""
        return {
            'applied_count': 0,
            'success_count': 0,
            'failure_count': 0,
            'results': [],
            'blocked': False,
            'block_reason': None,
            'disabled': True
        }

    def _error_result(self, error: Exception) -> Dict[str, Any]:
        """Return result when rule application fails."""
        return {
            'applied_count': 0,
            'success_count': 0,
            'failure_count': 0,
            'results': [],
            'blocked': True,
            'block_reason': str(error),
            'error': str(error)
        }
