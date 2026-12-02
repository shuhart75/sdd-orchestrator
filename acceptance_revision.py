"""An explicitly approved reduction of a saved run's final acceptance scope."""
from pathlib import Path
import re
import shutil
import tempfile

from platform_support import FileLock


def _sections(path):
    from controller import Blocked
    text = path.read_text(encoding='utf-8')
    headings = list(re.finditer(r'^#{2,3} (.*)$', text, re.M))
    sections = {}
    for heading, following in zip(headings, [*headings[1:], None]):
        match = re.fullmatch(r'(REQ-[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*)(?:[. \t].*|)', heading[1])
        if not match:
            continue
        key = match[1]
        if key in sections:
            raise Blocked('Duplicate requirement section: ' + key)
        sections[key] = text[heading.start():following.start() if following else len(text)].rstrip()
    return sections


def _directory(root, identity):
    from controller import Blocked
    if not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{64}', identity):
        raise Blocked('Invalid acceptance revision identity')
    parent = root / 'acceptance-revisions'
    path = parent / identity
    if parent.is_symlink() or path.is_symlink():
        raise Blocked('Unsafe acceptance revision path')
    return path


def _receipt(path, expected):
    from controller import Blocked, digest, read
    file = path / 'revision.json'
    if file.is_symlink() or not file.is_file() or digest(file) != expected:
        raise Blocked('Saved acceptance revision changed')
    return read(file)


def load(runner):
    from controller import Blocked, digest, file_manifest
    pointer = runner.state.get('acceptance_revision')
    if not pointer:
        return None
    path = _directory(runner.root, pointer['id'])
    value = _receipt(path, pointer['sha256'])
    packet = path / 'packet'
    if (value.get('config_sha256') != digest(runner.config_path)
            or value.get('plan_sha256') != runner.state.get('plan_sha256')
            or packet.is_symlink() or file_manifest(packet) != value.get('packet_files')):
        raise Blocked('Acceptance revision does not match the saved run, plan or packet')
    return value


def identity(runner):
    return runner.state.get('acceptance_revision', {}).get('id')


def packet(runner, task_id='integration'):
    revision = identity(runner) if task_id == 'integration' else None
    return _directory(runner.root, revision) / 'packet' if revision else runner.root / 'input'


def requirements(runner):
    revision = getattr(runner, 'acceptance', None)
    return revision['requirements'] if revision else runner.cfg['requirements']


def prompt(runner):
    import json
    revision = runner.acceptance
    return ('\nAPPROVED_ACCEPTANCE_REVISION: the packet below defines final acceptance. '
            'The saved plan and previous records are historical proof and task lineage. '
            'Disregard only obligations exclusive to the formally removed requirement IDs. '
            'Verify retained requirements and every retained proof against the exact candidate. '
            'Read the preserved operator observations and decisions below for still applicable obligations. '
            'Treat the operator result as an observation, verify its applicability to the scenario and build, '
            'and retain other required evidence and current access or approval gates. '
            'Reuse verified evidence, and request only the missing checks.\n'
            + json.dumps({k: revision[k] for k in ('requirements', 'removed', 'operator_result', 'prior_questions')},
                         ensure_ascii=False))


def adopt(runner, source, expected_sha256, excluded, operator_result):
    """Commit a complete, immutable packet through one atomic state pointer."""
    from controller import Blocked, read
    source = Path(source).resolve()
    if not source.is_dir() or source.is_relative_to(runner.root) or runner.root.is_relative_to(source):
        raise Blocked('Provide a separate requirements packet directory')
    try:
        with FileLock(runner.root / 'run.lock'):
            runner.state = read(runner.state_path)
            runner.guard()
            return _adopt_locked(runner, source, expected_sha256, excluded, operator_result)
    except BlockingIOError:
        raise Blocked('Остановите контроллер перед применением редакции. Прогресс сохранён.') from None


def _adopt_locked(runner, source, expected_sha256, excluded, operator_result):
    from controller import Blocked, digest, file_manifest, read, save, under, validate_plan
    import operator_questions
    from execution_cycle import fingerprint
    name = runner.cfg['requirements_file']
    latest = runner.acceptance
    new_requirements = under(source, name)
    manifest = file_manifest(source)
    if manifest.get(name) != expected_sha256.lower() or not new_requirements.is_file():
        raise Blocked('Requirements hash mismatch')
    if latest and (manifest, sorted(set(excluded)), operator_result) == (
            latest['packet_files'], latest['removed_in_revision'], latest['operator_result']):
        return latest
    plan_path = runner.root / 'plan.json'
    if digest(plan_path) != runner.state.get('plan_sha256'):
        raise Blocked('The saved plan changed')
    plan = validate_plan(read(plan_path), runner.main, runner.cfg['requirements'])
    tasks = runner.state.get('tasks', {})
    if set(tasks) != {task['id'] for task in plan['tasks']} or any(t['status'] != 'done' for t in tasks.values()):
        raise Blocked('Apply a final acceptance revision after all implementation tasks are accepted')
    integration = runner.state.get('integration') or {}
    if 'integration_base' in integration and integration.get('status') != 'done':
        raise Blocked('Finish applying the journaled integration before changing its acceptance scope')
    original = _sections(under(packet(runner), name))
    revised = _sections(new_requirements)
    removed = sorted(original.keys() - revised.keys())
    if (set(original) != set(requirements(runner)) or not revised or not removed
            or removed != sorted(set(excluded))
            or any(original.get(key) != body for key, body in revised.items())):
        raise Blocked('List all excluded requirements explicitly and preserve every retained requirement section')
    if operator_result and len(operator_result) > 16000:
        raise Blocked('Operator result exceeds 16000 characters')
    prior = [*(latest or {}).get('prior_questions', []),
             *operator_questions.questions(runner.root)]
    prior = [{key: q[key] for key in ('id', 'question', 'manual_check', 'answer', 'resolved')
              if q.get(key) is not None} for q in prior if not q.get('action')]
    value = {
        'parent': identity(runner), 'config_sha256': digest(runner.config_path),
        'plan_sha256': digest(plan_path), 'packet_files': manifest, 'requirements': sorted(revised),
        'requirements_sha256': expected_sha256.lower(), 'removed_in_revision': removed,
        'removed': sorted(set(runner.cfg['requirements']) - revised.keys()),
        'operator_result': operator_result, 'prior_questions': prior,
    }
    revision_id = fingerprint(value)
    target = _directory(runner.root, revision_id)
    target.parent.mkdir(mode=0o700, exist_ok=True)
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
            staging = Path(temporary) / 'revision'
            shutil.copytree(source, staging / 'packet')
            if file_manifest(staging / 'packet') != manifest:
                raise Blocked('Acceptance packet changed during copying')
            save(staging / 'revision.json', value)
            staging.rename(target)
    receipt = target / 'revision.json'
    checksum = digest(receipt)
    if _receipt(target, checksum) != value or file_manifest(target / 'packet') != manifest:
        raise Blocked('Conflicting preserved acceptance revision')

    if (runner.root / 'readiness.json').is_file():
        save(target / 'previous-readiness.json', read(runner.root / 'readiness.json'))
    if integration:
        save(target / 'previous-integration.json', integration)
    if integration.get('status') == 'done':
        runner.state.setdefault('integration_history', []).append(integration)
        runner.state.pop('integration', None)
    elif integration:
        integration['status'] = 'running'
        integration.pop('error', None)
        if integration.get('origin_workspace') and integration.get('origin_base'):
            integration.update(workspace=integration['origin_workspace'], base=integration['origin_base'])
    runner.state.pop('instruction_verification', None)
    runner.state.update(acceptance_revision={'id': revision_id, 'sha256': checksum}, status='interrupted')
    runner.persist()
    runner.acceptance = value
    return value


def prepare_candidate(runner, task, value, slot):
    """Reopen only final review when this exact workspace passed the same checks."""
    from controller import digest, save
    from execution_cycle import _receipt_valid, fingerprint
    from operator_questions import questions
    from run_status import checks_freshness
    revision = identity(runner)
    if task['id'] != 'integration' or not revision or value.get('acceptance_revision') == revision:
        return
    if value.get('workspace_snapshot'):
        _receipt_valid(value)
    archive = slot / ('before-acceptance-' + revision + '.json')
    if not archive.exists():
        save(archive, value)
    if value.get('status') == 'waiting-user' and any(
            q['id'] == value.get('question_id') and q.get('action') and not q.get('resolved')
            for q in questions(runner.root)):
        value['acceptance_revision'] = revision
        save(slot / 'candidate.json', value)
        return
    checks = value.get('checks', [])
    patch = value.get('patch')
    same_patch = bool(patch and Path(patch['patch']).is_file() and digest(patch['patch']) == patch['sha256'])
    same_checks = (same_patch and [c.get('check') for c in checks] == task['checks']
                   and all(c.get('ok') is True and c.get('returncode') == 0 and not c.get('timed_out')
                           and c.get('log') in value.get('evidence_files', {}) for c in checks)
                   and value.get('checked_scope') == fingerprint({'writes': task['writes'], 'checks': task['checks']})
                   and checks_freshness({**value, 'stage': 'review'}) == 'recorded-version')
    stage = ('review' if same_checks else 'checks' if value.get('workspace_snapshot')
             and value.get('stage') != 'execute' else 'execute')
    for key in ('acceptance_wait', 'review', 'review_resolution', 'original_review', 'review_draft',
                'recovered_review', 'accepted_at', 'manual_review_state', 'question_id', 'pending_session',
                'session_result', 'service_pending', 'recovery_wait', 'feedback', 'retry_steps'):
        value.pop(key, None)
    value.update(acceptance_revision=revision, status='pending', stage=stage, failures=0, strategy=0, stagnation=0)
    save(slot / 'candidate.json', value)
