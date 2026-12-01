"""Rule Generator - synthesizes executable rules from root cause analysis.

Takes root cause analysis and generates structured rules that the controller
can apply to prevent future incidents.
"""

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any


logger = logging.getLogger(__name__)


class RuleGenerator:
    """Generates executable rules from root cause analysis."""

    def __init__(self, runner):
        self.runner = runner
        self.root = runner.root

    def generate(self, analysis: Dict[str, Any], incident: Dict[str, Any]) -> Dict[str, Any]:
        """
        Generate executable rule from root cause analysis.

        Args:
            analysis: Root cause analysis from RootCauseAnalyzer
            incident: Original incident that triggered investigation

        Returns:
            {
                'rule_id': str,
                'rule_type': str,
                'action': str,
                'confidence': float,
                'applicable_to': {...},
                'execution': {...},
                'test_case': {...},
                'generated_at': str,
                'source_incident': str
            }
        """
        logger.info('Generating rule for action: %s (confidence: %.2f)',
                   analysis.get('recommended_action'),
                   analysis.get('confidence', 0))

        try:
            action = analysis.get('recommended_action')

            # Route to specific generator based on recommended action
            if action == 'dereference_artifacts_after_build':
                rule = self._generate_dereference_rule(analysis, incident)
            elif action == 'ensure_build_before_service_request':
                rule = self._generate_workflow_ordering_rule(analysis, incident)
            elif action == 'kill_process_on_port':
                rule = self._generate_port_cleanup_rule(analysis, incident)
            elif action == 'install_dependency':
                rule = self._generate_dependency_rule(analysis, incident)
            elif action == 'fix_symlink_target':
                rule = self._generate_symlink_fix_rule(analysis, incident)
            elif action == 'dereference_nested_symlinks_after_build':
                rule = self._generate_nested_dereference_rule(analysis, incident)
            elif action == 'add_context_rule':
                rule = self._generate_context_addition_rule(analysis, incident)
            elif action == 'change_workflow':
                rule = self._generate_workflow_change_rule(analysis, incident)
            elif action == 'add_validation':
                rule = self._generate_validation_rule(analysis, incident)
            else:
                # Generic rule for unknown actions
                rule = self._generate_generic_rule(analysis, incident)

            # Add metadata
            rule['generated_at'] = datetime.now().isoformat()
            rule['source_incident'] = incident.get('type', 'unknown')
            rule['root_cause'] = analysis.get('root_cause')
            rule['pattern'] = analysis.get('pattern')

            logger.info('Rule generated: rule_id=%s type=%s',
                       rule['rule_id'], rule['rule_type'])

            return rule

        except Exception as e:
            logger.exception('Rule generation failed: %s', e)
            return {
                'rule_id': self._generate_rule_id('failed', incident),
                'rule_type': 'failed',
                'error': str(e),
                'analysis': analysis,
                'generated_at': datetime.now().isoformat()
            }

    def _generate_dereference_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to dereference symlinked artifacts after build."""

        artifact_name = analysis.get('details', {}).get('artifact_name', 'dist')

        return {
            'rule_id': self._generate_rule_id('dereference_artifact', incident),
            'rule_type': 'post_build_hook',
            'action': 'dereference_artifacts',
            'confidence': analysis.get('confidence', 0.9),
            'applicable_to': {
                'tasks': ['*'],  # All tasks
                'when': 'after_build',
                'condition': f'artifact_exists({artifact_name})'
            },
            'execution': {
                'type': 'shell_command',
                'platform_specific': True,
                'commands': {
                    'posix': [
                        f'if [ -L "{artifact_name}" ]; then',
                        f'  target=$(readlink -f "{artifact_name}")',
                        f'  rm "{artifact_name}"',
                        f'  cp -rL "$target" "{artifact_name}"',
                        'fi'
                    ],
                    'windows': [
                        f'if exist "{artifact_name}" (',
                        f'  xcopy /E /I /Y "{artifact_name}" "{artifact_name}.tmp"',
                        f'  rmdir /S /Q "{artifact_name}"',
                        f'  move "{artifact_name}.tmp" "{artifact_name}"',
                        ')'
                    ]
                },
                'timeout_seconds': 60,
                'retry_on_failure': False
            },
            'test_case': {
                'setup': f'Create symlink: ln -s /tmp/fake {artifact_name}',
                'verify': f'[ ! -L "{artifact_name}" ] && [ -d "{artifact_name}" ]',
                'cleanup': f'rm -rf {artifact_name}'
            },
            'description': f'Dereference {artifact_name} if it is a symlink after build completes'
        }

    def _generate_workflow_ordering_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to enforce build before service_request."""

        return {
            'rule_id': self._generate_rule_id('workflow_ordering', incident),
            'rule_type': 'workflow_validation',
            'action': 'enforce_build_before_service',
            'confidence': analysis.get('confidence', 0.85),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'before_service_request',
                'condition': 'has_build_artifacts'
            },
            'execution': {
                'type': 'validation',
                'check': 'build_completed_before_service',
                'implementation': {
                    'validate_sequence': [
                        {
                            'stage': 'build',
                            'required_outputs': ['dist/', 'build/', 'out/'],
                            'verify_method': 'check_artifact_exists'
                        },
                        {
                            'stage': 'service_request',
                            'prerequisites': ['build'],
                            'verify_method': 'check_stage_completed'
                        }
                    ],
                    'on_violation': 'block_and_error',
                    'error_message': 'Cannot call service_request before build completes. Build artifacts not found.'
                }
            },
            'test_case': {
                'setup': 'Simulate service_request without prior build',
                'verify': 'Expect Blocked exception with message about build prerequisite',
                'cleanup': 'None'
            },
            'description': 'Ensure build stage completes before service_request is called'
        }

    def _generate_port_cleanup_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to clean up ports before service start."""

        port = analysis.get('details', {}).get('port', 'unknown')

        return {
            'rule_id': self._generate_rule_id('port_cleanup', incident),
            'rule_type': 'pre_service_hook',
            'action': 'cleanup_port',
            'confidence': analysis.get('confidence', 0.9),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'before_service_start',
                'condition': 'service_has_port'
            },
            'execution': {
                'type': 'python_function',
                'function': 'cleanup_port_if_occupied',
                'parameters': {
                    'port': port,
                    'kill_own_process_only': True,
                    'force': False
                },
                'implementation': '''
def cleanup_port_if_occupied(port, kill_own_process_only=True, force=False):
    """Kill process occupying port if it belongs to us."""
    import psutil
    import os

    for conn in psutil.net_connections(kind='inet'):
        if conn.laddr.port == int(port) and conn.status == 'LISTEN':
            proc = psutil.Process(conn.pid)

            # Safety check: only kill our own processes
            if kill_own_process_only:
                if proc.username() != psutil.Process(os.getpid()).username():
                    return {'killed': False, 'reason': 'not_our_process'}

            proc.terminate()
            proc.wait(timeout=5)
            return {'killed': True, 'pid': conn.pid}

    return {'killed': False, 'reason': 'port_not_in_use'}
''',
                'timeout_seconds': 10
            },
            'test_case': {
                'setup': f'Start dummy server on port {port}',
                'verify': f'Port {port} is available after cleanup',
                'cleanup': 'Kill dummy server'
            },
            'description': f'Clean up port {port} before starting service if occupied by our process'
        }

    def _generate_dependency_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to install missing dependency."""

        missing_item = analysis.get('details', {}).get('missing', 'unknown')

        # Guess package manager based on missing item
        package_manager = 'npm'
        if missing_item.endswith('.py') or '/' not in missing_item:
            package_manager = 'pip'

        return {
            'rule_id': self._generate_rule_id('install_dependency', incident),
            'rule_type': 'setup_step',
            'action': 'install_dependency',
            'confidence': analysis.get('confidence', 0.85),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'before_execution',
                'condition': f'missing_dependency({missing_item})'
            },
            'execution': {
                'type': 'shell_command',
                'commands': {
                    'npm': [f'npm install {missing_item}'],
                    'pip': [f'pip install {missing_item}'],
                    'apt': [f'apt-get install -y {missing_item}']
                },
                'package_manager': package_manager,
                'timeout_seconds': 300,
                'retry_on_failure': True,
                'max_retries': 2
            },
            'test_case': {
                'setup': f'Remove {missing_item} if installed',
                'verify': f'Import/require {missing_item} succeeds',
                'cleanup': 'None'
            },
            'description': f'Install missing dependency: {missing_item}'
        }

    def _generate_symlink_fix_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to fix broken symlink."""

        artifact_name = analysis.get('details', {}).get('artifact_name', 'unknown')
        target = analysis.get('details', {}).get('symlink_target', 'unknown')

        return {
            'rule_id': self._generate_rule_id('fix_broken_symlink', incident),
            'rule_type': 'validation',
            'action': 'fix_symlink',
            'confidence': analysis.get('confidence', 0.95),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'before_service_start',
                'condition': f'is_broken_symlink({artifact_name})'
            },
            'execution': {
                'type': 'validation_with_fix',
                'validate': f'check_symlink_target_exists({artifact_name})',
                'fix_commands': [
                    f'# Broken symlink detected: {artifact_name} -> {target}',
                    f'rm {artifact_name}',
                    '# Trigger rebuild to recreate artifact properly'
                ],
                'on_fix_failure': 'block_with_error'
            },
            'test_case': {
                'setup': f'Create broken symlink: ln -s /nonexistent {artifact_name}',
                'verify': f'Artifact {artifact_name} validation fails',
                'cleanup': f'rm {artifact_name}'
            },
            'description': f'Detect and handle broken symlink: {artifact_name}'
        }

    def _generate_nested_dereference_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to dereference nested symlinks inside artifact directory."""

        artifact_name = analysis.get('details', {}).get('artifact_name', 'dist')
        symlink_count = analysis.get('details', {}).get('symlink_count', 0)

        return {
            'rule_id': self._generate_rule_id('dereference_nested', incident),
            'rule_type': 'post_build_hook',
            'action': 'dereference_nested_symlinks',
            'confidence': analysis.get('confidence', 0.88),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'after_build',
                'condition': f'directory_contains_symlinks({artifact_name})'
            },
            'execution': {
                'type': 'python_function',
                'function': 'dereference_directory_symlinks',
                'parameters': {
                    'directory': artifact_name,
                    'recursive': True
                },
                'implementation': '''
def dereference_directory_symlinks(directory, recursive=True):
    """Replace all symlinks in directory with real files/directories."""
    import shutil
    from pathlib import Path

    directory_path = Path(directory)
    if not directory_path.exists():
        return {'dereferenced': 0, 'error': 'directory_not_found'}

    dereferenced = 0
    pattern = directory_path.rglob('*') if recursive else directory_path.glob('*')

    for item in pattern:
        if item.is_symlink():
            resolved = item.resolve()
            if not resolved.exists():
                continue  # Skip broken symlinks

            item.unlink()
            if resolved.is_dir():
                shutil.copytree(resolved, item, symlinks=False)
            else:
                shutil.copy2(resolved, item, follow_symlinks=True)

            dereferenced += 1

    return {'dereferenced': dereferenced}
''',
                'timeout_seconds': 120
            },
            'test_case': {
                'setup': f'Create {artifact_name} with {symlink_count} symlinks',
                'verify': f'No symlinks found in {artifact_name} after dereferencing',
                'cleanup': f'rm -rf {artifact_name}'
            },
            'description': f'Dereference {symlink_count} nested symlinks inside {artifact_name}'
        }

    def _generate_context_addition_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to add context to agent instructions."""

        return {
            'rule_id': self._generate_rule_id('add_context', incident),
            'rule_type': 'context_addition',
            'action': 'add_agent_instruction',
            'confidence': analysis.get('confidence', 0.7),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'agent_initialization',
                'condition': 'always'
            },
            'execution': {
                'type': 'prompt_modification',
                'section': 'instructions',
                'content': self._extract_instruction_from_analysis(analysis),
                'position': 'append'
            },
            'test_case': {
                'setup': 'Create agent session',
                'verify': 'Agent context includes new instruction',
                'cleanup': 'None'
            },
            'description': 'Add learned behavior to agent context'
        }

    def _generate_workflow_change_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to change workflow execution order."""

        return {
            'rule_id': self._generate_rule_id('workflow_change', incident),
            'rule_type': 'workflow_modification',
            'action': 'change_execution_order',
            'confidence': analysis.get('confidence', 0.75),
            'applicable_to': {
                'tasks': ['*'],
                'when': 'workflow_planning',
                'condition': self._extract_condition_from_analysis(analysis)
            },
            'execution': {
                'type': 'workflow_reordering',
                'changes': self._extract_workflow_changes(analysis),
                'validation': 'verify_prerequisites_met'
            },
            'test_case': {
                'setup': 'Create workflow with original order',
                'verify': 'Workflow executes in new order',
                'cleanup': 'None'
            },
            'description': 'Modify workflow execution order based on learned dependencies'
        }

    def _generate_validation_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate rule to add validation check."""

        return {
            'rule_id': self._generate_rule_id('add_validation', incident),
            'rule_type': 'validation',
            'action': 'add_check',
            'confidence': analysis.get('confidence', 0.8),
            'applicable_to': {
                'tasks': ['*'],
                'when': self._extract_validation_timing(analysis),
                'condition': 'always'
            },
            'execution': {
                'type': 'validation_check',
                'check_name': self._extract_check_name(analysis),
                'validation_logic': self._extract_validation_logic(analysis),
                'on_failure': 'block_with_error'
            },
            'test_case': {
                'setup': 'Create condition that should fail validation',
                'verify': 'Validation catches the issue',
                'cleanup': 'None'
            },
            'description': f'Add validation: {self._extract_check_name(analysis)}'
        }

    def _generate_generic_rule(self, analysis: Dict, incident: Dict) -> Dict:
        """Generate generic rule when specific generator not available."""

        return {
            'rule_id': self._generate_rule_id('generic', incident),
            'rule_type': 'manual_review_required',
            'action': analysis.get('recommended_action', 'unknown'),
            'confidence': analysis.get('confidence', 0.5),
            'applicable_to': {
                'tasks': ['manual'],
                'when': 'manual_review',
                'condition': 'requires_human_analysis'
            },
            'execution': {
                'type': 'manual',
                'instructions': analysis.get('root_cause'),
                'details': analysis.get('details', {})
            },
            'test_case': {
                'setup': 'Manual',
                'verify': 'Manual',
                'cleanup': 'Manual'
            },
            'description': f'Manual rule for: {analysis.get("recommended_action")}'
        }

    def _generate_rule_id(self, action: str, incident: Dict) -> str:
        """Generate unique rule ID."""
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        task = incident.get('task', 'unknown')[:20]
        return f'rule_{action}_{task}_{timestamp}'

    def _extract_instruction_from_analysis(self, analysis: Dict) -> str:
        """Extract instruction text from analysis details."""
        details = analysis.get('details', {})
        fix = details.get('fix', '')
        root_cause = analysis.get('root_cause', '')

        return f"{root_cause}\n\nRecommended action: {fix}"

    def _extract_condition_from_analysis(self, analysis: Dict) -> str:
        """Extract condition from analysis."""
        pattern = analysis.get('pattern', '')
        if 'timing' in pattern:
            return 'has_build_step_and_service_request'
        return 'always'

    def _extract_workflow_changes(self, analysis: Dict) -> List[Dict]:
        """Extract workflow changes from analysis."""
        pattern = analysis.get('pattern', '')

        if 'timing' in pattern:
            return [
                {'move': 'build', 'before': 'service_request'},
                {'add_checkpoint': 'verify_artifacts_exist'}
            ]

        return []

    def _extract_validation_timing(self, analysis: Dict) -> str:
        """Extract when validation should run."""
        pattern = analysis.get('pattern', '')

        if 'symlink' in pattern:
            return 'before_service_start'
        if 'dependency' in pattern:
            return 'before_execution'

        return 'before_task_start'

    def _extract_check_name(self, analysis: Dict) -> str:
        """Extract validation check name."""
        pattern = analysis.get('pattern', 'unknown')
        return f'validate_{pattern}'

    def _extract_validation_logic(self, analysis: Dict) -> str:
        """Extract validation logic implementation."""
        pattern = analysis.get('pattern', '')

        if 'symlink' in pattern:
            return 'check_artifacts_not_symlinks'
        if 'dependency' in pattern:
            return 'check_dependencies_installed'

        return 'generic_validation'
