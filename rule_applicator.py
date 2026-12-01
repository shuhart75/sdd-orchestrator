"""Interpret a bounded set of learned actions; saved executable code is data."""
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class RuleApplicator:
    def __init__(self, investigation_manager):
        self.investigation_manager = investigation_manager

    def apply_rules(self, when, task=None, context=None):
        context = context if context is not None else {}
        rules = self.investigation_manager.get_applicable_rules(task=task, when=when)
        summary = {'applied_count': 0, 'success_count': 0, 'failure_count': 0,
                   'skipped_count': 0, 'results': [], 'blocked': False, 'block_reason': None}
        for rule in rules:
            try:
                result = self._execute_rule(rule, context)
            except Exception as exc:
                logger.exception('Rule execution failed: %s', rule.get('rule_id'))
                result = {'rule_id': rule.get('rule_id'), 'success': False,
                          'blocked': True, 'reason': str(exc), 'error': str(exc)}
            summary['results'].append(result)
            if result.get('skipped'):
                summary['skipped_count'] += 1
                continue
            summary['applied_count'] += 1
            success = result.get('success') is True
            summary['success_count' if success else 'failure_count'] += 1
            # A successful action is not proof of incident prevention.
            self.investigation_manager.record_rule_application(rule['rule_id'], success, False)
            if result.get('blocked'):
                summary.update(blocked=True, block_reason=result.get('reason'))
                break
        return summary

    def _execute_rule(self, rule, context):
        rule_id, action, kind = rule.get('rule_id'), rule.get('action'), rule.get('rule_type')
        if action == 'cleanup_port':
            from managed_services import port_open
            ports = (context.get('service_spec') or {}).get('ports', [])
            occupied = [port for port in ports if port_open(port)]
            return {'rule_id': rule_id, 'success': not occupied, 'blocked': bool(occupied),
                    'reason': 'Existing listeners preserved: ' + str(occupied) if occupied else None,
                    'prevented_incident': False}
        if action in ('dereference_artifacts', 'dereference_nested_symlinks'):
            return self._materialize_artifact(rule, context)
        if action == 'install_dependency':
            return {'rule_id': rule_id, 'success': False, 'skipped': True,
                    'reason': 'Prepare verified dependencies through the guarded agent workflow'}
        if kind in ('post_build_hook', 'pre_service_hook', 'setup_step'):
            return {'rule_id': rule_id, 'success': False, 'blocked': True,
                    'reason': 'Unsupported learned executable code; operator review required'}
        if kind == 'workflow_validation':
            return self._execute_validation(rule, context)
        if kind == 'validation':
            return self._execute_validation_check(rule, context)
        if kind == 'context_addition':
            content = rule.get('execution', {}).get('content', '')
            if not content:
                return {'rule_id': rule_id, 'success': False, 'skipped': True, 'reason': 'Empty instruction'}
            context.setdefault('added_instructions', []).append(content)
            return {'rule_id': rule_id, 'success': True, 'content_added': len(content),
                    'prevented_incident': False}
        if kind in ('workflow_modification', 'manual_review_required'):
            return {'rule_id': rule_id, 'success': False, 'skipped': True,
                    'reason': 'Requires an explicit reviewed plan; no workflow change was applied'}
        return {'rule_id': rule_id, 'success': False, 'blocked': True,
                'reason': 'Unsupported learned rule type: ' + str(kind)}

    def _execute_validation(self, rule, context):
        execution = rule.get('execution', {})
        if execution.get('check') != 'build_completed_before_service':
            return {'rule_id': rule['rule_id'], 'success': False, 'blocked': True,
                    'reason': 'Unsupported validation: ' + str(execution.get('check'))}
        if context.get('stage') != 'service_request':
            return {'rule_id': rule['rule_id'], 'success': False, 'skipped': True,
                    'reason': 'Not at service_request stage'}
        # Existence of one guessed build directory does not prove a build.
        return self._execute_validation_check(rule, context)

    def _execute_validation_check(self, rule, context):
        from managed_services import manifest
        workspace = context.get('workspace')
        artifacts = (context.get('service_spec') or {}).get('artifacts', [])
        name = rule.get('execution', {}).get('artifact')
        if name:
            artifacts = [name]
        if workspace and artifacts:
            try:
                manifest(Path(workspace), artifacts)
                return {'rule_id': rule['rule_id'], 'success': True, 'verified': True,
                        'prevented_incident': False}
            except (OSError, ValueError, RuntimeError) as exc:
                return {'rule_id': rule['rule_id'], 'success': False, 'blocked': True, 'reason': str(exc)}
        return {'rule_id': rule['rule_id'], 'success': False, 'blocked': True,
                'reason': 'Validation needs explicit artifacts and workspace; rebuild or review required'}

    def _materialize_artifact(self, rule, context):
        from controller import relative
        from artifact_snapshot import materialize, check_tree
        workspace = Path(context['workspace']).resolve()
        name = rule.get('execution', {}).get('artifact')
        if not name:
            name = rule.get('execution', {}).get('parameters', {}).get('directory')
        if not name:
            return {'rule_id': rule['rule_id'], 'success': False, 'skipped': True,
                    'reason': 'Legacy artifact rule lacks an explicit path; a new rule is required'}
        relative(name)
        path = workspace / name
        if name == '.' or not path.parent.resolve().is_relative_to(workspace):
            raise ValueError('Artifact path escapes workspace')
        if context.get('stage') == 'before_service_start':
            raise ValueError('Cannot change approved frozen artifacts')
        if not path.exists() and not path.is_symlink():
            return {'rule_id': rule['rule_id'], 'success': False, 'skipped': True, 'reason': 'Artifact absent'}
        check_tree(path, workspace)
        changed = path.is_symlink() or (path.is_dir() and any(p.is_symlink() for p in path.rglob('*')))
        if changed:
            materialize(path, path, workspace)
        if path.is_symlink() or any(p.is_symlink() for p in path.rglob('*')):
            raise ValueError('Artifact materialization did not remove links')
        return {'rule_id': rule['rule_id'], 'success': True, 'verified': True,
                'changed': changed, 'prevented_incident': False}
