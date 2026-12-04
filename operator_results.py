"""Read the selected assignment's brief and acceptance evidence on demand."""
from pathlib import Path
import hashlib
import re

from controller import digest, read, under
from operator_input import _accepted_review, _passed_checks
import operator_dialogue
import operator_questions
import task_route


def packet_text(folder, config, scope):
    name = config.get('requirements_file', 'requirements.md')
    if folder.is_symlink():
        raise ValueError('Недоступна папка требований.')
    path = under(folder, name)
    if not path.is_file():
        if 'requirements_file' in config:
            raise ValueError('Файл действующих требований недоступен.')
        return ''
    raw = path.read_bytes()
    expected = scope.get('requirements_sha256')
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('Текст требований отличается от закреплённой редакции.')
    return raw.decode('utf-8-sig')


def goal_labels(source, ids):
    labels = {}
    for line in source.splitlines():
        match = re.match(r'^\s*(?:#{1,6}\s+|[-*]\s+)?(REQ-[\w.-]+?)(?:[.:\s]+)(.+)$', line)
        if match and match[1] in ids:
            labels.setdefault(match[1], match[2].strip())
    return labels


def review_note(review, key):
    text = review.get('coverage', {}).get(key)
    if not isinstance(text, str) or not text.strip():
        return None
    check = review.get('coverage_checks', {}).get(key, {})
    return dict(text=text, evidence=check.get('evidence', []), reason=check.get('reason'),
                source=review.get('events_path'))


def checks(record):
    return [dict(command=item.get('check', {}), ok=item.get('ok'), log=item.get('log'),
                 returncode=item.get('returncode'), timed_out=item.get('timed_out', False))
            for item in record.get('integration_checks', record.get('checks', []))]


def assignment(root, brief, section):
    if section not in ('brief', 'results'):
        raise ValueError('Неизвестный раздел поручения.')
    if not root:
        return {'brief': brief, 'requirements': '', 'goals': [], 'tasks': [], 'scenarios': []}
    config = read(root/'config.json')
    state = read(root/'state.json')
    packet = root/'input'
    pointer = state.get('acceptance_revision') or {}
    scope = config
    if pointer:
        import acceptance_revision
        directory = acceptance_revision._directory(root, pointer['id'])
        scope = acceptance_revision._receipt(directory, pointer['sha256'])
        packet = directory/'packet'
    source = packet_text(packet, config, scope)
    ids = scope.get('requirements', [])
    labels = goal_labels(source, ids)
    if section == 'brief':
        saved = root/'input'/'task-brief.json'
        if saved.is_file() and not saved.is_symlink() and not saved.parent.is_symlink():
            brief = read(saved)
        return dict(brief=brief, requirements=source, removed=scope.get('removed', []),
                    revision=pointer.get('id'), clarifications=operator_dialogue.view(root, state))

    plan_file = root/'plan.json'
    plan = read(plan_file) if plan_file.is_file() else {}
    ready_file = root/'readiness.json'
    receipt = read(ready_file) if ready_file.is_file() else {}
    binding = receipt.get('binding', {})
    final = state.get('integration') or {}
    evidence = receipt.get('evidence') or {}
    head = binding.get('head')
    operator_revision = (state.get('operator_revision') or {}).get('id')
    accepted = bool(ids and head and operator_revision and state.get('status') == 'complete' and receipt.get('required_complete') is True
                    and final.get('status') == 'done' and head == final.get('integrated_head') == state.get('main_head')
                    and head == evidence.get('head') and binding.get('requirements_sha256') == scope.get('requirements_sha256')
                    and plan_file.is_file() and binding.get('plan_sha256') == state.get('plan_sha256') == digest(plan_file)
                    and binding.get('acceptance_revision') == evidence.get('acceptance_revision') == pointer.get('id')
                    and final.get('acceptance_revision') == pointer.get('id')
                    and binding.get('operator_revision') == evidence.get('revision') == operator_revision
                    and _accepted_review(evidence.get('review'), ids) and _passed_checks(evidence.get('checks'))
                    and final.get('review') == evidence['review'] and final.get('checks') == evidence['checks']
                    and not state.get('needs_instruction_review')
                    and not any(note['status'] == 'queued' for note in operator_dialogue.view(root, state)))
    final_review = evidence.get('review', {}) if accepted else {}
    tasks = []
    goals = []
    for task in plan.get('tasks', []):
        key = task['id']
        record = state.get('tasks', {}).get(key, {})
        if record.get('status') == 'done':
            tasks.append(dict(id=key, title=task_route.title(task), head=record.get('integrated_head'),
                              paths=(record.get('patch') or {}).get('paths', []), checks=checks(record)))
    for key in ids:
        contributions = []
        deferred = []
        for task in tasks:
            review = state['tasks'][task['id']].get('review') or {}
            deferred.extend(item for item in review.get('deferred_evidence', []) if item.get('requirement') == key)
            note = review_note(review, key)
            if note and review.get('verdict') == 'pass':
                contributions.append(dict(task=task['title'], id=task['id'], **note))
        proof = review_note(final_review, key) if final_review.get('verdict') == 'pass' else None
        goals.append(dict(id=key, title=labels.get(key, key), final=proof, contributions=contributions, deferred=deferred if not proof else []))
    scenarios = []
    questions = {q['id']: q for q in scope.get('prior_questions', [])}
    questions.update((q['id'], q) for q in operator_questions.questions(root))
    for question in questions.values():
        manual = question.get('manual_check')
        if manual and set(manual.get('requirements', [])) & set(ids):
            scenarios.append(dict(check=manual, answer=(question.get('answer') or {}).get('text')))
    delivery = final_review.get('delivery')
    delivery = delivery if isinstance(delivery, dict) else {}
    steps = delivery.get('steps')
    return dict(summary=delivery.get('summary') if isinstance(delivery.get('summary'), str) else None,
                steps=[s for s in steps if isinstance(s, str) and s.strip()] if isinstance(steps, list) else [],
                accepted=accepted, head=head if accepted else None, goals=goals, tasks=tasks,
                final_paths=(final.get('patch') or {}).get('paths', []) if accepted else [],
                workdir=str(root/'work'/'main'), scenarios=scenarios, removed=scope.get('removed', []),
                checks=checks(final) if final.get('acceptance_revision') == pointer.get('id') else [],
                findings=receipt.get('optional_findings', []) if accepted else [])


def material(root, key, path):
    """Open only files named by the selected recorded checks or accepted patch."""
    import subprocess
    from controller import relative
    if not root or not isinstance(path, str) or not path:
        raise ValueError('Файл не выбран.')
    state = read(root/'state.json')
    record = state.get('integration', {}) if key == 'integration' else state.get('tasks', {}).get(key, {})
    if path in [item.get('log') for item in checks(record)]:
        folder = root/'logs'
        target = Path(path).resolve(strict=True)
        if folder.is_symlink() or not target.is_relative_to(folder.resolve()) or not target.is_file():
            raise ValueError('Журнал недоступен.')
        with target.open('rb') as stream:
            size = target.stat().st_size
            stream.seek(max(0, size - 96000))
            return dict(text=stream.read(96000).decode('utf-8', 'replace'), truncated=size > 96000)
    head = record.get('integrated_head', '')
    if (record.get('status') != 'done' or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', head)
            or path not in (record.get('patch') or {}).get('paths', [])):
        raise ValueError('Файл отсутствует в принятом изменении.')
    spec = head + ':' + relative(path)
    git = ['git', '-C', str(root/'work'/'main'), 'cat-file']
    try:
        image_file = path.lower().endswith(('.png', '.jpg', '.jpeg'))
        limit = 8_000_000 if image_file else 1_000_000
        if int(subprocess.check_output([*git, '-s', spec], stderr=subprocess.DEVNULL, timeout=5)) > limit:
            raise ValueError('Файл слишком велик для предпросмотра. Откройте его в рабочей копии результата.')
        data = subprocess.check_output([*git, 'blob', spec], stderr=subprocess.DEVNULL, timeout=5)
    except (subprocess.SubprocessError, OSError) as exc:
        raise ValueError('Файл отсутствует в сохранённом коммите.') from exc
    if image_file and (data.startswith(b'\x89PNG\r\n\x1a\n') or data.startswith(b'\xff\xd8\xff')):
        from base64 import b64encode
        mime = 'image/png' if data.startswith(b'\x89PNG') else 'image/jpeg'
        return dict(image=b64encode(data).decode('ascii'), mime=mime)
    if b'\0' in data:
        raise ValueError('Двоичный файл можно просмотреть в рабочей копии результата.')
    return dict(text=data.decode('utf-8'), truncated=False)
