"""Project step journals from saved controller and worker observations."""
from controller import read
from operator_results import checks
from prior_context import redact
from run_status import snapshot


def safe_text(value):
    return redact(str(value or ''))[0][:1500]


def development(root, key, active):
    state = read(root/'state.json')
    data = snapshot(root, state=state)
    from operator_stages import stages
    phase = key.startswith('stage:') if isinstance(key, str) else False
    if phase:
        key = key.removeprefix('stage:')
    task = next((row for row in data['tasks'] if row['id'] == key), None) if not phase else None
    stage = next((row for row in stages(data) if row['id'] == key), None) if phase else None
    final = phase and key == 'integration'
    if task:
        record = state.get('tasks', {}).get(key, {})
        candidates = task['candidates']
        stage = task
    elif stage:
        record = state.get('integration', {}) if final else {}
        candidates = data['integration_candidates'] if final else []
    else:
        raise ValueError('Шаг не найден в поручении.')
    ids = set()
    if phase and key == 'tasks':
        ids.update(row['id'] for row in data['tasks'])
    elif phase and key == 'plan':
        ids.update(op['task_id'] for op in data['operations'] if 'plan' in str(op.get('task_id')))
    else:
        ids.add(key)
    operations = []
    current = active and not data['telemetry_stale'] and not data['telemetry_incomplete']
    for op in data['operations']:
        if op.get('task_id') not in ids or not current:
            continue
        activity = op.get('activity') or {}
        operations.append(dict(title=safe_text(op.get('title')), model=op.get('model'),
                               elapsed=op.get('elapsed_seconds'), role=op.get('role'),
                               actions=[safe_text(action) for action in activity.get('pending_actions', [])],
                               events=[safe_text(event.get('action')) for event in activity.get('recent_events', [])]))
    variants = []
    for candidate in candidates:
        if candidate['status'] == 'not-observed':
            continue
        variants.append(dict(model=candidate['model'], status=candidate['status'], phase=candidate['stage'],
                             updated_at=candidate.get('updated_at'), attempt=candidate.get('attempt'),
                             events=[{k: event.get(k) for k in ('stage', 'at', 'ok', 'attempt')}
                                     for event in candidate.get('metrics_events', [])[-40:]],
                             corrections=[dict(kind=item.get('kind'), detail=safe_text(item.get('detail')))
                                          for item in candidate.get('history', [])],
                             check_steps=[dict(status=step.get('status'), reused=step.get('reused'),
                                               ok=(step.get('report') or {}).get('ok'),
                                               command=(step.get('report') or {}).get('check'))
                                          for step in (candidate.get('check_progress') or {}).get('steps') or []]))
    review = record.get('review') or {}
    return dict(title=stage['title'], status=stage['status'], description=safe_text(stage.get('description')),
                error=safe_text(stage.get('error')), head=record.get('integrated_head'), checks=checks(record),
                changes=record.get('status') == 'done' and bool(record.get('integration_base')),
                operations=operations, variants=variants, review=review.get('verdict'),
                waiting_for=stage.get('waiting_for', []), depends_on=stage.get('depends_on', []),
                questions=[dict(id=q['id'], title=safe_text(q['question']))
                           for q in data['questions'] if q.get('task') in ids],
                resolved_errors=[dict(at=item.get('resolved_at'), detail=safe_text(item.get('message')))
                                 for item in stage.get('resolved_errors', [])])


def general(folder, key, active):
    path = folder/'general-plan.json'
    plan = read(path) if path.is_file() else {}
    step = next((item for item in plan.get('steps', []) if item['id'] == key), None)
    if not step:
        raise ValueError('Шаг не найден в поручении.')
    done = {item['id'] for item in plan['steps'] if item['status'] == 'done'}
    status = 'interrupted' if not active and step['status'] == 'running' else step['status']
    return dict(title=step['title'], status=status, description=safe_text(step['check']),
                updated_at=step.get('updated_at'), result=safe_text(step.get('result') or step.get('candidate')),
                timeline=plan.get('step_journal', {}).get(key, []),
                recoveries=[{'at':event['at'], 'detail':safe_text(event['detail'])}
                            for event in step.get('recovery_history', [])],
                error=safe_text(step.get('recovery_note') or step.get('wait') or step.get('correction')),
                questions=[dict(title=safe_text(step['question']))] if step.get('question') else [],
                depends_on=step['depends_on'], waiting_for=[name for name in step['depends_on'] if name not in done])
