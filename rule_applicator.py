"""Rule Applicator - executes learned rules at appropriate controller moments.

Applies rules generated from incident investigations to prevent future failures.
"""

import json
import logging
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Any


logger = logging.getLogger(__name__)


class RuleApplicator:
    """Executes rules at appropriate controller lifecycle points."""

    def __init__(self, investigation_manager):
        self.investigation_manager = investigation_manager

    def apply_rules(self, when: str, task: Optional[str] = None,
                   context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Apply all relevant rules for the given timing and context.

        Args:
            when: Execution timing (e.g., 'before_build', 'after_build', 'before_service_start')
            task: Task name (optional)
            context: Additional context for rule execution

        Returns:
            {
                'applied_count': int,
                'success_count': int,
                'failure_count': int,
                'results': [...],
                'blocked': bool,
                'block_reason': str or None
            }
        """
        context = context or {}

        # Get applicable rules
        rules = self.investigation_manager.get_applicable_rules(task=task, when=when)

        if not rules:
            return {
                'applied_count': 0,
                'success_count': 0,
                'failure_count': 0,
                'results': [],
                'blocked': False,
                'block_reason': None
            }

        logger.info('Applying %d rules for when=%s task=%s', len(rules), when, task)

        results = []
        success_count = 0
        failure_count = 0
        blocked = False
        block_reason = None

        for rule in rules:
            try:
                result = self._execute_rule(rule, context)
                results.append(result)

                # Record application
                success = result.get('success', False)
                prevented = result.get('prevented_incident', False)
                self.investigation_manager.record_rule_application(
                    rule['rule_id'], success, prevented)

                if success:
                    success_count += 1
                else:
                    failure_count += 1

                # Check if rule blocks execution
                if result.get('blocked'):
                    blocked = True
                    block_reason = result.get('reason')
                    logger.warning('Rule %s blocked execution: %s',
                                 rule['rule_id'], block_reason)
                    break  # Stop on first blocking rule

            except Exception as e:
                logger.exception('Rule execution failed: %s', rule.get('rule_id'))
                failure_count += 1
                results.append({
                    'rule_id': rule.get('rule_id'),
                    'success': False,
                    'error': str(e)
                })
                self.investigation_manager.record_rule_application(
                    rule['rule_id'], success=False)

        return {
            'applied_count': len(results),
            'success_count': success_count,
            'failure_count': failure_count,
            'results': results,
            'blocked': blocked,
            'block_reason': block_reason
        }

    def _execute_rule(self, rule: Dict[str, Any],
                     context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute a single rule based on its type.

        Args:
            rule: Rule dictionary from repository
            context: Execution context

        Returns:
            Execution result
        """
        rule_type = rule.get('rule_type')
        rule_id = rule.get('rule_id')

        logger.info('Executing rule: %s (type=%s)', rule_id, rule_type)

        if rule_type == 'post_build_hook':
            return self._execute_shell_hook(rule, context)
        elif rule_type == 'pre_service_hook':
            return self._execute_python_function(rule, context)
        elif rule_type == 'workflow_validation':
            return self._execute_validation(rule, context)
        elif rule_type == 'setup_step':
            return self._execute_setup(rule, context)
        elif rule_type == 'validation':
            return self._execute_validation_check(rule, context)
        elif rule_type == 'context_addition':
            return self._execute_context_addition(rule, context)
        elif rule_type == 'workflow_modification':
            return self._execute_workflow_change(rule, context)
        else:
            logger.warning('Unknown rule type: %s', rule_type)
            return {
                'rule_id': rule_id,
                'success': False,
                'error': f'Unknown rule type: {rule_type}'
            }

    def _execute_shell_hook(self, rule: Dict[str, Any],
                           context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute shell command hook."""
        rule_id = rule.get('rule_id')
        execution = rule.get('execution', {})

        # Get platform-specific commands
        import platform
        system = platform.system().lower()
        platform_key = 'posix' if system in ('linux', 'darwin') else 'windows'

        commands = execution.get('commands', {}).get(platform_key, [])
        if not commands:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': f'No commands for platform: {platform_key}'
            }

        # Get working directory from context
        cwd = context.get('workspace') or context.get('cwd')
        if not cwd:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': 'No workspace/cwd in context'
            }

        # Execute commands
        script = '\n'.join(commands)
        timeout = execution.get('timeout_seconds', 60)

        try:
            result = subprocess.run(
                ['bash', '-c', script] if platform_key == 'posix' else ['cmd', '/c', script],
                cwd=cwd,
                timeout=timeout,
                capture_output=True,
                text=True
            )

            success = result.returncode == 0

            return {
                'rule_id': rule_id,
                'success': success,
                'return_code': result.returncode,
                'stdout': result.stdout[:1000],  # Limit output
                'stderr': result.stderr[:1000],
                'prevented_incident': success  # If it ran successfully, it may have prevented an issue
            }

        except subprocess.TimeoutExpired:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': f'Command timeout after {timeout}s'
            }
        except Exception as e:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': str(e)
            }

    def _execute_python_function(self, rule: Dict[str, Any],
                                 context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute Python function hook."""
        rule_id = rule.get('rule_id')
        execution = rule.get('execution', {})

        function_name = execution.get('function')
        parameters = execution.get('parameters', {})
        implementation = execution.get('implementation', '')

        if not function_name or not implementation:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': 'Missing function or implementation'
            }

        try:
            # Create namespace with standard imports
            namespace = {
                'Path': Path,
                'json': json,
                'subprocess': subprocess
            }

            # Execute function definition
            exec(implementation, namespace)

            # Get function
            func = namespace.get(function_name)
            if not func or not callable(func):
                return {
                    'rule_id': rule_id,
                    'success': False,
                    'error': f'Function {function_name} not found or not callable'
                }

            # Call function with parameters
            result = func(**parameters)

            # Check result
            if isinstance(result, dict):
                success = result.get('killed', False) or result.get('dereferenced', 0) > 0
                return {
                    'rule_id': rule_id,
                    'success': True,
                    'function_result': result,
                    'prevented_incident': success
                }
            else:
                return {
                    'rule_id': rule_id,
                    'success': True,
                    'function_result': result
                }

        except Exception as e:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': str(e)
            }

    def _execute_validation(self, rule: Dict[str, Any],
                           context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute workflow validation."""
        rule_id = rule.get('rule_id')
        execution = rule.get('execution', {})

        check = execution.get('check')
        implementation = execution.get('implementation', {})

        # Check specific validation type
        if check == 'build_completed_before_service':
            return self._validate_build_before_service(rule_id, implementation, context)
        else:
            logger.warning('Unknown validation check: %s', check)
            return {
                'rule_id': rule_id,
                'success': True,  # Don't block on unknown checks
                'skipped': True
            }

    def _validate_build_before_service(self, rule_id: str,
                                       implementation: Dict[str, Any],
                                       context: Dict[str, Any]) -> Dict[str, Any]:
        """Validate that build completed before service_request."""
        sequence = implementation.get('validate_sequence', [])

        # Check if we're at service_request stage
        stage = context.get('stage')
        if stage != 'service_request':
            return {
                'rule_id': rule_id,
                'success': True,
                'skipped': True,
                'reason': 'Not at service_request stage'
            }

        # Check if build artifacts exist
        workspace = context.get('workspace')
        if not workspace:
            return {
                'rule_id': rule_id,
                'success': True,
                'skipped': True,
                'reason': 'No workspace in context'
            }

        workspace_path = Path(workspace)

        # Look for build stage requirements
        build_stage = next((s for s in sequence if s.get('stage') == 'build'), None)
        if not build_stage:
            return {'rule_id': rule_id, 'success': True}

        required_outputs = build_stage.get('required_outputs', [])

        # Check if any of the required outputs exist
        found_artifacts = []
        for artifact in required_outputs:
            artifact_path = workspace_path / artifact
            if artifact_path.exists():
                found_artifacts.append(artifact)

        if not found_artifacts:
            # Build artifacts not found - block execution
            error_message = implementation.get('on_violation_message') or \
                          'Cannot call service_request before build completes'

            return {
                'rule_id': rule_id,
                'success': False,
                'blocked': True,
                'reason': error_message,
                'prevented_incident': True  # Prevented the error from occurring
            }

        return {
            'rule_id': rule_id,
            'success': True,
            'found_artifacts': found_artifacts
        }

    def _execute_setup(self, rule: Dict[str, Any],
                      context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute setup step (e.g., dependency installation)."""
        rule_id = rule.get('rule_id')
        execution = rule.get('execution', {})

        package_manager = execution.get('package_manager', 'npm')
        commands = execution.get('commands', {}).get(package_manager, [])

        if not commands:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': f'No commands for package manager: {package_manager}'
            }

        cwd = context.get('workspace') or context.get('cwd')
        timeout = execution.get('timeout_seconds', 300)

        try:
            # Execute installation commands
            for cmd in commands:
                result = subprocess.run(
                    cmd.split(),
                    cwd=cwd,
                    timeout=timeout,
                    capture_output=True,
                    text=True
                )

                if result.returncode != 0:
                    return {
                        'rule_id': rule_id,
                        'success': False,
                        'return_code': result.returncode,
                        'stderr': result.stderr[:1000]
                    }

            return {
                'rule_id': rule_id,
                'success': True,
                'prevented_incident': True
            }

        except Exception as e:
            return {
                'rule_id': rule_id,
                'success': False,
                'error': str(e)
            }

    def _execute_validation_check(self, rule: Dict[str, Any],
                                  context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute validation check with optional fix."""
        rule_id = rule.get('rule_id')
        execution = rule.get('execution', {})

        # For now, return success (validation checks need specific implementation)
        return {
            'rule_id': rule_id,
            'success': True,
            'note': 'Validation checks require specific implementation'
        }

    def _execute_context_addition(self, rule: Dict[str, Any],
                                  context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute context addition (add to agent instructions)."""
        rule_id = rule.get('rule_id')
        execution = rule.get('execution', {})

        content = execution.get('content', '')

        # Store in context for controller to use
        if 'added_instructions' not in context:
            context['added_instructions'] = []

        context['added_instructions'].append(content)

        return {
            'rule_id': rule_id,
            'success': True,
            'content_added': len(content)
        }

    def _execute_workflow_change(self, rule: Dict[str, Any],
                                context: Dict[str, Any]) -> Dict[str, Any]:
        """Execute workflow modification."""
        rule_id = rule.get('rule_id')

        # Workflow changes require controller-level integration
        # For now, log and return success
        logger.info('Workflow change rule %s recorded (requires controller integration)', rule_id)

        return {
            'rule_id': rule_id,
            'success': True,
            'note': 'Workflow changes recorded for controller'
        }
