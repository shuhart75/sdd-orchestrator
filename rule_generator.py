"""Generate scoped declarative actions, never Python or shell implementations."""
from datetime import datetime
import logging
import re
import uuid

logger = logging.getLogger(__name__)


class RuleGenerator:
    def __init__(self, runner):
        self.runner, self.root = runner, runner.root

    def generate(self, analysis, incident):
        requested = analysis.get('recommended_action')
        details = analysis.get('details') or {}
        rule = {
            'rule_id': self._generate_rule_id('learned', incident),
            'rule_type': 'manual_review_required', 'action': requested or 'unknown',
            'confidence': analysis.get('confidence', 0),
            'applicable_to': {'tasks': [incident.get('task', 'unknown')], 'when': 'manual_review'},
            'execution': {'type': 'manual', 'instructions': analysis.get('root_cause'), 'details': details},
            'generated_at': datetime.now().isoformat(), 'source_incident': incident.get('type', 'unknown'),
            'root_cause': analysis.get('root_cause'), 'pattern': analysis.get('pattern'),
        }
        if requested in ('dereference_artifacts_after_build', 'dereference_nested_symlinks_after_build'):
            artifact = details.get('artifact_name')
            if artifact:
                from controller import relative
                relative(artifact)
                rule.update(rule_type='post_build_hook', action='dereference_artifacts')
                rule['applicable_to']['when'] = 'after_build'
                rule['execution'] = {'type': 'builtin', 'artifact': artifact}
                rule['test_case'] = {'verify': 'Workspace-local artifact exists without links; full mandatory checks still required'}
        elif requested == 'ensure_build_before_service_request':
            rule.update(rule_type='workflow_validation', action='enforce_build_before_service')
            rule['applicable_to']['when'] = 'before_service_request'
            rule['execution'] = {'type': 'builtin', 'check': 'build_completed_before_service'}
        elif requested == 'kill_process_on_port':
            # Cleanup is owned by the web/process supervisor, not learned code.
            rule.update(rule_type='pre_service_hook', action='cleanup_port')
            rule['applicable_to']['when'] = 'before_service_start'
            rule['execution'] = {'type': 'builtin', 'policy': 'preserve_existing_listeners'}
            rule['test_case'] = {'verify': 'An external listener is never terminated'}
        elif requested in ('add_context_rule', 'install_dependency'):
            rule.update(rule_type='context_addition', action='add_agent_instruction')
            rule['applicable_to']['when'] = 'agent_initialization'
            content = self._extract_instruction_from_analysis(analysis)
            if requested == 'install_dependency':
                content += '\nPrepare only verified project dependencies through the normal guarded workflow; never guess package names.'
            rule['execution'] = {'type': 'prompt_modification', 'content': content, 'position': 'append'}
        elif requested in ('fix_symlink_target', 'add_validation') and details.get('artifact_name'):
            from controller import relative
            relative(details['artifact_name'])
            rule.update(rule_type='validation', action='validate_artifact')
            rule['applicable_to']['when'] = 'before_service_start'
            rule['execution'] = {'type': 'builtin', 'artifact': details['artifact_name']}
        return rule

    def _generate_rule_id(self, action, incident):
        task = re.sub(r'[^a-zA-Z0-9_-]', '_', incident.get('task', 'unknown')[:20])
        return f'rule_{action}_{task}_{uuid.uuid4().hex}'

    def _extract_instruction_from_analysis(self, analysis):
        return str(analysis.get('root_cause') or '') + '\n\nRecommended action: ' + str((analysis.get('details') or {}).get('fix', ''))
