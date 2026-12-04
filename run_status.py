"""Small user-facing projection; activity never substitutes for acceptance."""
import json
import hashlib
from collections import Counter
import task_route
from pathlib import Path
import time
import operator_questions as oq
from progress_io import read_projection, write_projection

STAGES = {'execute': 'разработка', 'checks': 'обязательные проверки', 'review': 'независимое ревью',
          'adjudicate': 'разбор спорного замечания', 'accepted': 'вариант проверен'}
STATUSES = {'unknown': 'нет подтверждения', 'pending': 'ожидает запуска', 'done': 'принято', 'running': 'в работе',
            'blocked': 'заблокировано', 'waiting-user': 'нужен ответ', 'interrupted': 'остановлено',
            'waiting-scope': 'ждёт пересекающуюся задачу', 'waiting-retry': 'пауза перед повтором', 'complete': 'завершено'}

SERVICE_STATUSES = {'awaiting-approval': 'нужно разрешение на запуск', 'starting': 'запускается',
                    'ready': 'готов', 'failed': 'ошибка запуска', 'stopped': 'остановлен',
                    'released': 'остановлен и освобождён'}

def solution_variants(count):
    if count % 10 == 1 and count % 100 != 11:
        return 'вариант решения'
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return 'варианта решения'
    return 'вариантов решения'


def candidate_label(value):
    phase = STAGES.get(value['stage'], value['stage'])
    if value['status'] == 'not-observed':
        return value['model'] + ': состояние ещё не получено'
    if value['status'] in ('stalled', 'quarantined', 'external-blocker'):
        return value['model'] + ': ' + {'stalled': 'приостановлен', 'quarantined': 'требует проверки',
                                      'external-blocker': 'ждёт внешних данных'}[value['status']]
    wait = value.get('resource_wait') or {}
    if value['status'] in ('pending', 'running') and wait.get('state') == 'waiting':
        return value['model'] + ': ждёт ресурс' + ('; занят вариантом ' + wait['holder'] if wait.get('holder') else '')
    if value['status'] in ('waiting-user', 'waiting-scope', 'waiting-retry', 'interrupted'):
        phase = STATUSES[value['status']] + ' (' + phase + ')'
    if value['status'] == 'pending':
        phase = 'ожидает запуска (' + phase + ')'
    return value['model'] + ': ' + phase


def checks_freshness(value):
    binding = value.get('checks_binding')
    if value.get('stage') == 'execute':
        return 'historical'
    if not binding:
        return 'unknown'
    snapshot = hashlib.sha256(json.dumps(value.get('workspace_snapshot'), sort_keys=True,
                                       ensure_ascii=False).encode()).hexdigest()
    if (binding.get('workspace_snapshot_sha256') != snapshot
            or binding.get('attempt') != value.get('attempts')
            or binding.get('checked_scope') != value.get('checked_scope')):
        return 'historical'
    return 'recorded-version'


def candidate(runner, task, value):
    name = oq.fingerprint([task['id'], value['model']])[:24]
    history = []
    for item in value.get('history', [])[-3:]:
        if not isinstance(item, dict):
            continue
        detail = item.get('detail', '')
        detail = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        history.append({'kind': item.get('kind'), 'detail': detail[:1500], 'detail_truncated': len(detail) > 1500})
    write_projection(runner.root / 'progress' / (name + '.json'), {
        'task': task['id'], 'model': value['model'], 'stage': value['stage'],
        'status': value['status'], 'resource_wait': value.get('resource_wait'), 'history': history,
        'acceptance_wait': value.get('acceptance_wait'),
        'acceptance_revision': value.get('acceptance_revision'),
        'check_progress': {k: value.get('check_progress', {}).get(k) for k in
                           ('name', 'steps', 'updated_at')},
        'workspace': value.get('workspace'), 'attempt': value.get('attempts'),
        'scope': value.get('scope'),
        'metrics_events': value.get('metrics_events', []),
        'checks_binding': value.get('checks_binding'),
        # This projection describes recorded evidence, never live acceptance.
        'checks_freshness': checks_freshness(value),
        'checks': [{k: c.get(k) for k in ('check', 'ok', 'returncode', 'timed_out', 'log', 'category')}
                   for c in value.get('checks', []) if isinstance(c, dict)],
        'updated_at': time.time()})


def task_outcome(record):
    resolved = list(record.get('resolved_errors', []))
    error = record.get('error')
    if record.get('status') == 'done' and error:
        # Old completed runs kept the prior failure in the active error field.
        resolved.append({'message': error, 'resolved_at': record.get('integrated_at')})
        error = None
    return {'error': error, 'resolved_errors': resolved, 'integrated_at': record.get('integrated_at')}


def snapshot(root, state=None):
    from controller import read
    root = Path(root)
    state = state if state is not None else read(root / 'state.json')
    config = read(root / 'config.json') if (root / 'config.json').is_file() else {}
    models = config.get('execution_models') or config.get('plan_review_models')
    if not isinstance(models, list) or not models or not all(isinstance(m, str) and m for m in models):
        models = ['DeepSeek-V4.1-Flash-1017', 'GLM-5.3-Flash']
    plan = read(root / 'plan.json') if (root / 'plan.json').is_file() else {'tasks': []}
    problems = []
    progress = [read_projection(p, problems) for p in sorted((root / 'progress').glob('*.json'))] if (root / 'progress').exists() else []
    revision = state.get('acceptance_revision', {}).get('id')
    progress = [p for p in progress if all(k in p for k in ('task', 'model', 'stage', 'status'))
                and (p['task'] != 'integration' or p.get('acceptance_revision') == revision)]
    rows = []
    for task in plan['tasks']:
        rec = state.get('tasks', {}).get(task['id'], {})
        rows.append({'id': task['id'], 'title': task_route.title(task), 'depends_on': task['depends_on'], 'status': rec.get('status', 'pending'),
            'goal': task.get('acceptance', {}).get('deliverables') or [],
            'waiting_for': [d for d in task['depends_on'] if state.get('tasks', {}).get(d, {}).get('status') != 'done'],
            **task_outcome(rec), 'result': rec.get('workspace'),
            'deferred_evidence': rec.get('review', {}).get('deferred_evidence', []),
            'candidates': [next((p for p in progress if p['task'] == task['id'] and p['model'] == model),
                 {'model': model, 'status': 'not-observed', 'stage': 'unknown'}) for model in models]})
    pending = oq.questions(root, pending_only=True)
    service_retries = [q for q in pending if oq.service_retry_scheduled(q, state)]
    questions = [q for q in pending if oq.needs_operator(q, state)]
    from browser_workflow import obligations
    browser_checks = obligations(root)
    services = []
    for path in sorted((root / 'managed-services').glob('*/service.json')):
        value = read(path)
        services.append({'id': value['spec']['id'], 'status': value['status'],
                         'health': value['spec']['health'], 'log': value.get('log')})
    readiness = read(root / 'readiness.json') if (root / 'readiness.json').is_file() else {}
    runtime = read_projection(root / 'console-status.json', problems) if (root / 'console-status.json').is_file() else {}
    if state.get('status') == 'running' and not runtime:
        problems.append('runtime-status-unavailable')
    stale = bool(runtime) and state.get('status') not in ('blocked', 'interrupted', 'complete') and time.time()-runtime.get('observed_at', 0) > 90
    try:
        # A prompt plus a stream file is an invocation attempt, including failed
        # CLI launches. Do not count build checks, read prompts, or scan event logs.
        attempts = sum(1 for p in (root/'logs').glob('*/prompt.txt')
                       if not p.is_symlink() and not p.parent.is_symlink() and (p.parent/'stdout.jsonl').is_file())
    except OSError:
        attempts = None
        problems.append('session-attempt-count-unavailable')
    service_stop = read_projection(root/'service-stop.json', problems) if (root/'service-stop.json').is_file() else {}
    # Observer output is advisory. Its absence/failure cannot degrade execution telemetry.
    observation_path = root/'observer/latest.json'
    try:
        observation = read_projection(observation_path, []) if observation_path.is_file() else {}
    except OSError:
        observation = {}
    if not isinstance(observation, dict):
        observation = {}
    from observer_findings import context as finding_context
    from recovery_incidents import context as recovery_context
    if (root/'observer/findings.json').is_file():
        observation['findings'] = finding_context(root)['items']
    captured = observation.get('snapshot_at')
    if isinstance(captured, (int, float)):
        observation['stale'] = time.time()-captured > 900
    return {'service_stop': service_stop, 'session_attempts': attempts, 'jobs': config.get('jobs'),
            'observation': observation, 'recovery': recovery_context(root),
            'observer_health': read_projection(root/'observer/health.json', []) if (root/'observer/health.json').is_file() else {},
            'controller_events': runtime.get('controller_events', []),
            'operations': runtime.get('operations', []), 'telemetry_stale': stale,
            'telemetry_incomplete': bool(problems),
            'status': state.get('status'), 'tasks': rows,
            'done': sum(r['status'] == 'done' for r in rows), 'total': len(rows),
            'service_retries': service_retries, 'questions': questions, 'browser_checks': browser_checks, 'answer_command': oq.command(root), 'services': services,
            'preflight_passed': (state.get('preflight') or {}).get('passed') is True,
            'plan_pinned': bool(state.get('plan_sha256')),
            'integration_error': state.get('integration', {}).get('error'),
            'integration_waits': [p['acceptance_wait'] for p in progress if p['task'] == 'integration'
                                   and p.get('acceptance_wait')],
            'integration_candidates': [p for p in progress if p['task'] == 'integration'],
            'integration_attempts': state.get('integration', {}).get('attempts'),
            'integration_checks': [{'returncode': c.get('returncode'), 'timed_out': c.get('timed_out', False)}
                                   for c in state.get('integration', {}).get('checks', []) if isinstance(c, dict)],
            'integration': state.get('integration', {}).get('status'),
            'ready': readiness.get('required_complete') is True and state.get('status') == 'complete'}


def metrics_snapshot(root, state=None, force_refresh=False):
    """Aggregate metrics from recovery incidents, progress, and observer data.

    Returns time-windowed metrics (1h, 24h, lifetime) with health calculation.
    Results are cached in metrics.json with 60-second TTL.

    Args:
        root: Run directory path
        state: Optional pre-loaded state dict
        force_refresh: Skip cache, recompute from source files

    Returns:
        Dictionary with 'lifetime', 'last_24h', 'last_hour' metric windows,
        plus 'health', 'updated_at', 'previous_health_score'
    """
    from controller import read
    root = Path(root)

    metrics_cache = root / 'metrics.json'
    current_time = time.time()

    if not force_refresh and metrics_cache.is_file():
        try:
            cached = read(metrics_cache)
            cache_age = current_time - cached.get('updated_at', 0)
            if cache_age < 60:
                return cached
        except (OSError, ValueError, KeyError):
            pass

    state = state if state is not None else read(root / 'state.json')

    one_hour_ago = current_time - 3600
    one_day_ago = current_time - 86400

    lifetime = _aggregate_metrics(root, state, 0, current_time)
    last_24h = _aggregate_metrics(root, state, one_day_ago, current_time)
    last_hour = _aggregate_metrics(root, state, one_hour_ago, current_time)

    from health_score import calculate_health
    previous_score = None
    if metrics_cache.is_file():
        try:
            previous = read(metrics_cache)
            previous_score = previous.get('health', {}).get('score')
        except (OSError, ValueError, KeyError):
            pass

    lifetime['previous_health_score'] = previous_score
    health = calculate_health(lifetime)

    result = {
        'lifetime': lifetime,
        'last_24h': last_24h,
        'last_hour': last_hour,
        'health': health,
        'updated_at': current_time
    }

    try:
        write_projection(metrics_cache, result)
    except OSError:
        pass

    return result


def _aggregate_metrics(root, state, start_time, end_time):
    """Aggregate metrics from various sources within time window.

    Args:
        root: Run directory
        state: Controller state dict
        start_time: Window start (unix timestamp)
        end_time: Window end (unix timestamp)

    Returns:
        Dictionary with aggregated metrics
    """
    from controller import read

    metrics = {
        'execution_attempts': 0,
        'execution_success': 0,
        'review_attempts': 0,
        'review_success': 0,
        'check_attempts': 0,
        'check_success': 0,
        'recovery_started': 0,
        'recovery_verified': 0,
        'recovery_failed': 0,
        'recovery_exhausted': 0,
        'active_incidents': 0,
        'exhausted_incidents': 0,
        'tasks_accepted': 0,
        'tasks_total': 0,
        'observer_findings_open': 0,
        'observer_confidence_avg': 0.5,
        'elapsed_seconds': 0,
        'last_failure_at': None,
        'repeated_failures': 0,
        'failure_causes': {},
        'failure_by_model': {},
        'avg_task_duration_seconds': 0
    }

    tasks = state.get('tasks', {})
    metrics['tasks_total'] = len(tasks)
    metrics['tasks_accepted'] = sum(1 for t in tasks.values() if t.get('status') == 'done')

    recovery_dir = root / 'recovery' / 'incidents'
    if recovery_dir.exists():
        for incident_file in recovery_dir.glob('*.json'):
            try:
                incident = read(incident_file)
                created_at = _timestamp(incident.get('created_at'))
                updated_at = _timestamp(incident.get('updated_at'))

                if created_at < start_time or created_at > end_time:
                    continue

                metrics['recovery_started'] += 1

                status = incident.get('status')
                if status == 'verified':
                    metrics['recovery_verified'] += 1
                elif status == 'failed':
                    metrics['recovery_failed'] += 1
                elif status == 'exhausted':
                    metrics['recovery_exhausted'] += 1
                    metrics['exhausted_incidents'] += 1
                elif status in ('pending', 'running'):
                    metrics['active_incidents'] += 1

                cause = incident.get('cause', 'unknown')
                metrics['failure_causes'][cause] = metrics['failure_causes'].get(cause, 0) + 1

                model = incident.get('model', 'unknown')
                if model not in metrics['failure_by_model']:
                    metrics['failure_by_model'][model] = {'attempts': 0, 'failures': 0}
                metrics['failure_by_model'][model]['failures'] += 1

                if status in ('failed', 'exhausted') and updated_at and (not metrics['last_failure_at'] or updated_at > metrics['last_failure_at']):
                    metrics['last_failure_at'] = updated_at

            except (OSError, ValueError, KeyError):
                continue

    # Candidate checkpoints retain previous portfolio scopes, whereas the UI
    # projection for a task/model is overwritten by the next scope. Count each
    # scope once and keep legacy projections as a fallback.
    sources = {}
    for progress_file in sorted((root / 'progress').glob('*.json')):
        try:
            prog = read(progress_file)
            sources[(prog.get('task'), prog.get('model'), prog.get('scope'))] = prog
        except (OSError, ValueError):
            continue
    for checkpoint in sorted((root / 'execution-cycles').glob('*/*/candidate.json')):
        try:
            prog = read(checkpoint)
            if prog.get('task') and prog.get('scope'):
                sources[(prog['task'], prog.get('model'), prog['scope'])] = prog
        except (OSError, ValueError):
            continue
    for prog in sources.values():
        try:
            model = prog.get('model', 'unknown')

            if model not in metrics['failure_by_model']:
                metrics['failure_by_model'][model] = {'attempts': 0, 'failures': 0}

            # Durable events survive stage changes and resume. Legacy
            # projections lack history: do not invent lifetime successes.
            for event in prog.get('metrics_events', []):
                if not start_time <= event['at'] <= end_time:
                    continue
                prefix = {'execute': 'execution', 'checks': 'check', 'review': 'review'}.get(event['stage'])
                if prefix:
                    metrics[prefix + '_attempts'] += 1
                    if event.get('ok') is True:
                        metrics[prefix + '_success'] += 1
                    if prefix == 'execution':
                        metrics['failure_by_model'][model]['attempts'] += 1

        except (OSError, ValueError, KeyError):
            continue

    observer_latest = root / 'observer' / 'latest.json'
    if observer_latest.is_file():
        try:
            obs = read(observer_latest)
            findings = obs.get('findings', [])
            metrics['observer_findings_open'] = sum(1 for f in findings if f.get('state') == 'open')

            confidences = [f.get('confidence') for f in findings if f.get('confidence')]
            confidence_map = {'low': 0.3, 'medium': 0.6, 'high': 0.9}
            confidence_values = [confidence_map.get(c, 0.5) for c in confidences]
            if confidence_values:
                metrics['observer_confidence_avg'] = sum(confidence_values) / len(confidence_values)
        except (OSError, ValueError, KeyError):
            pass

    console_status = root / 'console-status.json'
    if console_status.is_file():
        try:
            runtime = read(console_status)
            operations = runtime.get('operations', [])
            if operations:
                elapsed_times = [op.get('elapsed_seconds', 0) for op in operations]
                metrics['elapsed_seconds'] = max(elapsed_times) if elapsed_times else 0
        except (OSError, ValueError, KeyError):
            pass

    if start_time == 0:
        plan = read(root / 'plan.json') if (root / 'plan.json').is_file() else {}
        created_at = plan.get('created_at')
        if created_at:
            try:
                plan_start = _timestamp(created_at)
                metrics['elapsed_seconds'] = max(metrics['elapsed_seconds'], end_time - plan_start)
            except (ValueError, OSError):
                pass

        # Add stall detection for lifetime metrics
        from stall_detection import detect_stall, check_runtime_exceeded
        stall = detect_stall(root, max_idle_hours=2.0)
        if stall:
            metrics['stalled'] = True
            metrics['stall_idle_seconds'] = stall.get('idle_seconds', 0)
            metrics['stall_reason'] = stall.get('reason', 'unknown')
            metrics['stall_operation'] = stall.get('operation')
        else:
            metrics['stalled'] = False

        runtime_check = check_runtime_exceeded(root, max_runtime_hours=48.0)
        if runtime_check:
            metrics['runtime_exceeded'] = True
            metrics['runtime_hours'] = runtime_check.get('runtime_hours', 0)
        else:
            metrics['runtime_exceeded'] = False

    metrics['repeated_failures'] = sum(count for count in metrics['failure_causes'].values() if count >= 3)

    if metrics['tasks_accepted'] > 0 and metrics['elapsed_seconds'] > 0:
        metrics['avg_task_duration_seconds'] = metrics['elapsed_seconds'] / metrics['tasks_accepted']

    return metrics


def _timestamp(value):
    from datetime import datetime, timezone
    if isinstance(value, (int, float)):
        return value
    if not value:
        return 0
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _sections(value):
    """Only visible facts participate in updates, never timestamps or prompts."""
    sections = {}
    for row in value['tasks']:
        line = row['id'] + ': ' + STATUSES.get(row['status'], row['status'])
        if row['status'] == 'pending':
            line += ('; после ' + ', '.join(row['waiting_for'])) if row['waiting_for'] else '; готова к запуску'
        lines = [line]
        if row['status'] in ('running', 'waiting-user'):
            for p in row['candidates']:
                label = candidate_label(p)
                wait = p.get('resource_wait') or {}
                if wait.get('state') == 'waiting':
                    label += '; ждёт освобождения ресурса'
                lines.append('  Вариант ' + label)
        if row['status'] in ('blocked', 'waiting-user') and row['error']:
            lines.append('  Причина: ' + str(row['error']).replace('\n', ' ')[:500])
        for item in row['deferred_evidence']:
            lines.append('  Проверка впереди: ' + item['requirement'] + ' → ' + item['owner'] + ': ' + item['evidence'])
        sections['task:' + row['id']] = '\n'.join(lines)
    for service in value['services']:
        sections['service:' + service['id']] = 'Стенд ' + service['id'] + ': ' + SERVICE_STATUSES.get(service['status'], service['status'])
    if value.get('integration'):
        sections['integration'] = 'Итоговая проверка всех требований: ' + STATUSES.get(value['integration'], value['integration'])
    questions = ['Нужны ответы: ' + str(len(value['questions']))]
    for q in value['questions']:
        questions.append(q['task'] + ': ' + q['question'])
    if value['questions']:
        questions.append('Откройте отдельное окно терминала и выполните:\n' + value['answer_command'])
    sections['questions'] = '\n'.join(questions) if value['questions'] else ''
    return sections


def _heading(value):
    return ('Прогресс: принято ' + str(value['done']) + '/' + str(value['total']) +
            '; состояние: ' + STATUSES.get(value['status'], str(value['status'])) +
            '; итоговая приёмка: ' + ('пройдена' if value['ready'] else 'ещё не пройдена'))


def render(value, previous=None):
    """Full map on request/start; subsequent output contains only changes."""
    sections = _sections(value)
    before = _sections(previous) if previous is not None else {}
    changed = [text for key, text in sections.items() if text and before.get(key) != text]
    if previous is not None and before.get('questions') and not sections['questions']:
        changed.append('Открытых вопросов пользователю больше нет.')
    if previous is not None and not changed and _heading(previous) == _heading(value):
        return ''
    return '\n'.join([_heading(value)] + changed)


def publish(runner, force=False):
    try:
        value = snapshot(runner.root, runner.state)
    except (OSError, ValueError) as exc:
        # Display I/O is not an execution gate. Authoritative checks stay strict.
        value = dict(getattr(runner, '_last_progress_snapshot', None) or {
            'tasks': [], 'done': 0, 'total': 0, 'questions': [], 'services': [], 'integration': None})
        value.update(status=runner.state.get('status'), ready=False, telemetry_incomplete=True)
        runner.progress('Сводка временно недоступна: ' + str(exc))
    previous = None if force else getattr(runner, '_last_progress_snapshot', None)
    rendered = render(value, previous)
    if not write_projection(runner.root / 'progress.json', value):
        value['telemetry_incomplete'] = True
    if rendered:
        runner.progress(rendered)
    display = getattr(runner, '_display', None)
    if display is not None and hasattr(display, 'summary'):
        display.summary(value)
    runner._last_progress_snapshot = value
    return value

def model_label(model):
    return {'DeepSeek-V4.1-Flash-1017': 'DeepSeek', 'GLM-5.3-Flash': 'GLM'}.get(model, model or 'модель не указана')


def operation_label(op, tasks):
    """The actor and candidate author are distinct, explicit identities."""
    if op.get('purpose') == 'observation':
        return op.get('title', 'Аудитор') + ' · ' + model_label(op.get('model'))
    service_title = {'integration': 'Итоговая приёмка всего решения', 'preflight': 'Проверка возможностей и окружения',
                     'plan': 'Планирование и проверка плана'}.get(op.get('task_id'))
    if service_title:
        phase = op.get('phase') or 'подготовка'
        return service_title + ' · ' + model_label(op.get('model')) + ' · ' + STAGES.get(phase, phase)
    name = next((task_route.title(t) for t in tasks if t['id'] == op.get('task_id')), None)
    if not name or op.get('kind') != 'llm':
        return op.get('title', 'операция')
    actor, author = op.get('model'), op.get('candidate_model')
    phase = STAGES.get(op.get('phase'), op.get('phase', ''))
    subject = model_label(actor)
    if phase == 'разработка':
        action = ('разрабатывает свой вариант' if author and author == actor else
                  'разрабатывает вариант ' + model_label(author) if author else 'выполняет разработку')
    elif phase in ('независимое ревью', 'разбор спорного замечания', 'разбор замечаний'):
        action = ('проверяет вариант ' if phase == 'независимое ревью' else 'разбирает возражение по варианту ')
        action += model_label(author) if author else '(автор не указан)'
    else:
        action = phase
    return name + ' · ' + subject + ' ' + action


def _candidate_is_active(task, candidate, operations):
    if (candidate.get('resource_wait') or {}).get('state') == 'waiting':
        return False
    return candidate.get('status') == 'running' and any(
        op.get('task_id') == task['id'] and op.get('candidate_model') == candidate['model']
        for op in operations)


def observation_lines(value):
    """Advisory assessment stays separate from factual controller health."""
    observation = value.get('observation') or {}
    if not isinstance(observation, dict) or not observation:
        return []
    labels = {'progress': 'продвижение есть', 'waiting': 'ожидание результата',
              'concern': 'нужна проверка', 'unknown': 'данных недостаточно',
              'disagreement': 'оценки расходятся', 'unavailable': 'недоступны'}
    stamp = observation.get('snapshot_at')
    from operator_stages import timestamp
    captured = timestamp(stamp) if isinstance(stamp, (int, float)) else None
    stopped = value.get('status') in ('interrupted', 'complete', 'blocked') or bool(value.get('console_error') or value.get('service_stop'))
    stale = observation.get('stale') or (captured is not None and (time.time()-stamp > 900 or stamp-time.time() > 60))
    prefix = 'Предыдущее наблюдение аудиторов' if stale or stopped else 'Аудиторы'
    heading = prefix + (', снимок ' + captured if captured else ', время снимка неизвестно')
    if stopped:
        heading += ' (не описывает текущее исполнение)'
    elif stale:
        heading += ' (устарело)'
    heading += ': ' + labels.get(observation.get('status'), 'данных недостаточно') + '.'
    if observation.get('partial'):
        heading += ' Наблюдение частичное.'
    lines = [heading]
    def sentence(raw):
        if not isinstance(raw, str) or not raw.strip():
            return ''
        import unicodedata
        text = ' '.join(''.join(c if not unicodedata.category(c).startswith('C') else ' '
                               for c in raw).split())
        # Never expose a cut-off instruction or half a model conclusion.
        return text if len(text) <= 400 else 'Подробности в отчёте.'
    results = observation.get('results') or {}
    results = {k: v for k, v in results.items() if isinstance(v, dict)} if isinstance(results, dict) else {}
    if results and isinstance(results, dict):
        for role, title in (('progress', 'Прогресс'), ('scope', 'Соответствие задаче')):
            result = results.get(role) or {}
            summary = sentence(result.get('summary')) if isinstance(result, dict) else ''
            if summary:
                lines.append(title + ': ' + summary)
            if result.get('finding_errors'):
                lines.append(title + ': часть рекомендаций не прошла проверку оснований или формата; подробности в отчёте.')
    else:
        result = next((r for r in results.values() if r.get('status') != 'unavailable'), {}) if isinstance(results, dict) else {}
        if observation.get('status') == 'unavailable':
            result = {}
        summary = sentence(result.get('summary')) if isinstance(result, dict) else ''
        summary = summary or sentence(observation.get('summary'))
        if summary:
            lines.append('Основание: ' + summary)
    findings = observation.get('findings') or []
    for finding in (findings if isinstance(findings, list) else [])[:6]:
        if not isinstance(finding, dict) or finding.get('state') != 'open':
            continue
        recommendation = sentence(finding.get('recommendation'))
        if recommendation:
            lines.append('Рекомендация (' + finding.get('task_id', '?') + '): ' + recommendation)
        expected = sentence(finding.get('expected_result'))
        if expected:
            lines.append('Проверить результат: ' + expected)
        lines.append('Реакция системы: ' + ('сессия не завершилась успешно; рекомендация доступна для повтора.'
            if (finding.get('delivery') or {}).get('state') == 'session_failed' else
            'включено в запрос исполнителю; эффект ещё не подтверждён.'
            if finding.get('delivery') else 'сохранено; перед передачей нужно свежее наблюдение.'
            if time.time()-finding.get('last_seen', 0) > 900 else 'сохранено для следующего шага исполнителя.'
            if finding.get('confidence') in ('medium', 'high') else 'недостаточная уверенность; требуется новое наблюдение.'))
    if observation.get('memory_error'):
        lines.append('Память замечаний недоступна; текущие оценки сохранены, рекомендации не потеряны в отчёте.')
    errors = observation.get('audit_errors') or {}
    if errors:
        failed = ', '.join(model_label(r.get('model')) + ': ' + (sentence(r.get('summary')) or 'ошибка аудита')
                           for r in errors.values())
        lines.append('Ошибка аудита: ' + failed + '.')
        if observation.get('retry_pending') and not stopped:
            lines.append('Следующее задание аудиторам запустится автоматически.')
    health = value.get('observer_health') or {}
    for role in ('progress', 'scope'):
        item = health.get(role, {})
        if not isinstance(item, dict) or not item:
            continue
        def clock(stamp):
            return timestamp(stamp) if stamp is not None else 'ещё не было'
        phase = {'starting': 'запускается', 'probe': 'проверка режима',
                 'assessment': 'оценивает снимок', 'waiting': 'ожидание следующего снимка'}.get(item.get('phase'), 'состояние неизвестно')
        line = ('Аудитор ' + model_label(item.get('model')) + ': попытка ' + str(item.get('attempt', '?'))
                + '; ' + ('исполнение остановлено' if stopped else phase)
                + '; последний успех ' + clock(item.get('last_success_at')))
        if item.get('last_success_at') and item.get('controller_started_at') and item['last_success_at'] < item['controller_started_at']:
            line += '; успех предыдущего запуска контроллера'
        if item.get('failure'):
            line += '; ' + (sentence(item['failure']) or 'ошибка аудита')
        if item.get('next_attempt_at') and not stopped:
            line += '; повтор не раньше ' + timestamp(item['next_attempt_at'], scheduled=True)
        lines.append(line + '.')
    return lines


RECOVERY_ACTIONS = {
    'retry-later': 'повторить сессию после паузы',
    'wait-resource': 'дождаться освобождения ресурса',
    'repair-response': 'исправить ответ по протоколу',
    'repair-implementation': 'исправить результат и повторить проверки',
    'repair-model': 'перепроверить выбранную модель',
    'repair-environment': 'проверить и восстановить окружение',
    'repair-tool-use': 'исправить способ обращения к инструменту',
    'pause': 'сохранить работу до продолжения', 'block': 'сохранить блокировку',
    'revalidate-saved-gate': 'перепроверить сохранённую блокировку и условия продолжения',
    'recapture-checkpoint': 'повторно снять согласованный снимок рабочей копии',
}
RECOVERY_STATUSES = {
    'pending': 'ожидает выполнения', 'running': 'проверяется',
    'verified': 'восстановление подтверждено', 'failed': 'проверка восстановления не пройдена',
    'exhausted': 'лимит попыток исчерпан', 'interrupted': 'попытка прервана',
}


RECOVERY_CAUSES = {
    'saved-gate': 'Сохранённая блокировка требует повторной проверки',
    'snapshot-capture': 'Не удалось снять согласованный снимок рабочей копии',
    'snapshot': 'Снимок рабочей копии изменился',
    'checks': 'Обязательные проверки не пройдены',
    'finding': 'Ревью выявило замечания', 'protocol': 'Ответ не прошёл проверку протокола',
    'request-protocol': 'Запрос исполнителя не прошёл проверку протокола',
    'transport': 'Ошибка запуска или связи с моделью', 'timeout': 'Истекло время ожидания модели',
    'context-limit': 'Превышен доступный контекст модели', 'model': 'Модель не подтвердила ожидаемый режим',
    'resource-busy': 'Необходимый ресурс занят',
}


def recovery_reason(incident):
    from progress import clipped
    cause = RECOVERY_CAUSES.get(incident.get('cause'), 'Сбой требует проверки')
    evidence = incident.get('evidence') or {}
    detail = evidence.get('failure', evidence.get('reason')) if isinstance(evidence, dict) else None
    if isinstance(detail, dict):
        detail = detail.get('error') or detail.get('reason')
    if isinstance(detail, str) and detail.strip() and not detail.lstrip().startswith(('{', '[')):
        cause += ': ' + detail
    return clipped(cause, 600)


def recovery_rows(value):
    """Describe controller decisions without upgrading a pending action to success."""
    recovery = value.get('recovery') or {}
    rows = []
    stopped = value.get('status') in ('blocked', 'interrupted', 'complete') or bool(value.get('console_error'))
    uncertain = value.get('telemetry_stale') or value.get('telemetry_incomplete')
    for incident in recovery.get('incidents', [])[:24]:
        if not isinstance(incident, dict):
            continue
        state = incident.get('status')
        label = RECOVERY_STATUSES.get(state, 'состояние неизвестно')
        if state in ('pending', 'running'):
            if stopped:
                label = 'незавершённая попытка; контроллер остановлен'
            elif uncertain:
                label = 'текущее выполнение не подтверждено'
        rows.append({**incident,
            'status_label': label,
            'action_label': RECOVERY_ACTIONS.get(incident.get('action'), incident.get('action') or 'действие не выбрано'),
            'reason': recovery_reason(incident),
        })
    return rows


def recovery_lines(value):
    recovery = value.get('recovery') or {}
    lines = []
    if recovery.get('unavailable') or recovery.get('truncated'):
        lines.append('История восстановления неполна. Доступные записи показаны ниже; отсутствие других записей не подтверждает успех.')
    for item in recovery_rows(value)[:2]:
        lines.append('Восстановление (' + str(item.get('task_id', '?')) + '): ' + item['status_label']
                     + '; попытка ' + str(item.get('attempt', '?')) + '.')
        lines.append('Причина: ' + item['reason'])
        lines.append('Действие: ' + item['action_label'] + '.')
        if item.get('status') in ('pending', 'running'):
            lines.append('Результат восстановления ещё не подтверждён.')
    return lines


def health_summary(value):
    tasks = value.get('tasks', [])
    operations = value.get('operations', [])
    questions = value.get('questions', [])
    blocked = [t['id'] for t in tasks if t['status'] == 'blocked']
    execution_operations = [op for op in operations if op.get('purpose') != 'observation']
    near_limit = any(op.get('timeout_seconds') and op['elapsed_seconds'] >= .8*op['timeout_seconds'] for op in execution_operations)
    quiet = any(op.get('idle_seconds') is not None and op['idle_seconds'] >= 300 for op in execution_operations)
    if value.get('status') == 'waiting-user' and questions:
        health = 'Нужно решение по работающим сервисам. Процессы сохранены.' if any(
            q.get('task') == 'service-handoff' for q in questions) else 'Нужен ваш ответ: вопросов ' + str(len(questions)) + '.'
    elif value.get('service_stop'):
        health = value['service_stop']['reason']
    elif value.get('integration_waits') and value.get('status') == 'blocked' and not questions:
        health = 'Итоговая приёмка ожидает внешних данных или проверки. Повторная разработка не запущена.'
    elif value.get('console_error'):
        health = 'Запуск остановлен с ошибкой. Нужна проверка журнала.'
    elif value.get('ready'):
        health = 'Завершено. Итоговая проверка пройдена.'
    elif value.get('status') == 'interrupted':
        health = 'Работа остановлена. Для продолжения запустите мастер.'
    elif questions:
        health = 'Нужен ваш ответ: вопросов ' + str(len(questions)) + '.'
        if execution_operations:
            health += ' Независимая работа продолжается.'
    elif (value.get('status') == 'running' and value.get('integration') == 'blocked' and not blocked
          and not value.get('telemetry_stale') and not value.get('telemetry_incomplete')
          and any(op.get('task_id') == 'integration' for op in execution_operations)):
        health = 'Итоговая проверка продолжается; сохранённая блокировка относится к предыдущей попытке.'
    elif blocked or value.get('integration') == 'blocked' or value.get('status') == 'blocked':
        health = 'Есть блокировка. Требуется вмешательство; подробности в журнале.'
    elif value.get('telemetry_incomplete'):
        health = 'Сводка временно неполна. Обновление повторится автоматически.'
    elif value.get('telemetry_stale'):
        health = 'Сводка устарела. Текущее состояние процесса неизвестно.'
    elif near_limit:
        health = 'Долгий этап: близок лимит времени. Автоматический контроль продолжается.'
    elif quiet:
        health = 'Давно нет новых событий. Автоматический контроль продолжается.'
    else:
        health = 'В работе. Запросов на вмешательство нет.'
    return health


def dashboard(value, include_time=True, include_command=True, include_overview=True, compact=False):
    """Answer operator questions without equating activity with correctness."""
    from progress import elapsed
    tasks = value.get('tasks', [])
    operations = value.get('operations', [])
    questions = value.get('questions', [])
    blocked = [t['id'] for t in tasks if t['status'] == 'blocked']
    execution_operations = [op for op in operations if op.get('purpose') != 'observation']
    health = health_summary(value)
    done, total = value.get('done', 0), value.get('total', 0)
    lines = [health] + recovery_lines(value) + observation_lines(value)
    if value.get('browser_checks'):
        lines.append('Браузерные проверки: ' + str(len(value['browser_checks'])) + '. Выполняет система; итоговое ревью ещё впереди.')
    lines.append(f'Принято: {done} из {total} задач.' if total else 'План задач ещё не закреплён.')
    if value.get('ready'):
        current = ['Сейчас: работа завершена.']
    elif value.get('status') == 'interrupted' or value.get('console_error'):
        current = ['Сейчас: исполнение остановлено.']
    elif value.get('telemetry_stale'):
        current = ['Сейчас: нет свежих данных об исполнении.']
    elif operations:
        current = []
        displayed = execution_operations + [op for op in operations if op.get('purpose') == 'observation']
        for op in displayed[:3]:
            line = 'Сейчас: '
            if include_time:
                line += elapsed(op['elapsed_seconds']) + ' · '
            line += operation_label(op, tasks)
            if op.get('timeout_seconds') and op['elapsed_seconds'] >= .8*op['timeout_seconds']:
                line += ' (лимит ' + elapsed(op['timeout_seconds']) + ')'
            current.append(line)
        if len(operations) > 3:
            current.append('Других активных операций: ' + str(len(operations)-3))
    elif blocked:
        current = ['Заблокировано: ' + ', '.join(blocked[:3])]
    elif questions:
        current = ['Сейчас: ожидание ответа.']
    else:
        active = [t['id'] for t in tasks if t['status'] == 'running']
        current = ['Сейчас: ' + (', '.join(active[:3]) + '; подготовка следующего шага.' if active else 'подготовка следующего шага.')]
    lines.extend(current)
    if value.get('integration') in ('blocked', 'waiting-user'):
        obligations = list(dict.fromkeys(', '.join(item['requirements']) + ': ' + item['next_step']
            for wait in value.get('integration_waits', []) for item in wait.get('items', [])))
        lines.extend('Ожидается: ' + item for item in obligations[:2] if compact or include_overview)
    if not compact and value.get('service_stop', {}).get('report'):
        lines.append('Отчёт об остановке: ' + value['service_stop']['report'])
    stopped = value.get('status') == 'interrupted' or bool(value.get('console_error'))
    if include_overview:
        from operator_stages import stages
        lines.append('Этапы: ' + ' → '.join(p['title'] + ' [' + STATUSES.get(p['status'], p['status']) + ']' for p in stages(value)))
        completed = [task_route.title(t) for t in tasks if t['status'] == 'done']
        if completed:
            lines.append('✓ ' + ' · '.join(completed))
        lines.extend(task_route.route(tasks, stopped=stopped))
    active_rows = [t for t in tasks if t['status'] in ('running', 'waiting-user', 'waiting-scope', 'blocked')]
    for task in ([] if compact else active_rows):
        for candidate in task.get('candidates', []):
            if not stopped and not value.get('telemetry_stale') and _candidate_is_active(task, candidate, operations):
                continue
            if candidate.get('status') == 'not-observed':
                continue
            label = candidate_label(candidate)
            prefix = '  Вариант ' if len(active_rows) == 1 else '  ' + task_route.title(task) + ' / '
            lines.append(prefix + ('сохранён: ' if stopped or value.get('telemetry_stale') else '') + label)
    if value.get('telemetry_stale') or value.get('telemetry_incomplete') or any('kind' not in op for op in operations):
        lines.append('LLM-сессии сейчас: число неизвестно, нет полного свежего статуса.')
    else:
        active_sessions = [] if stopped else [op for op in operations if op.get('kind') == 'llm']
        counts = Counter(op.get('model') or 'модель не указана' for op in active_sessions)
        line = 'LLM-сессии сейчас: ' + str(len(active_sessions))
        if counts:
            line += ' (' + ', '.join(model + ': ' + str(n) for model, n in sorted(counts.items())) + ')'
        lines.append(line + '.')
    if not stopped and not value.get('telemetry_stale'):
        candidates = [c for t in active_rows for c in t.get('candidates', [])]
        waiting_resource = sum(c.get('status') in ('running', 'pending') and
            (c.get('resource_wait') or {}).get('state') == 'waiting' for c in candidates)
        question_tasks = {q.get('task') for q in value.get('questions', [])}
        waiting_answer = sum(c.get('status') == 'waiting-user' for t in active_rows
                             if t['id'] in question_tasks
                             for c in t.get('candidates', []))
        if waiting_resource or waiting_answer:
            if waiting_resource:
                noun = solution_variants(waiting_resource)
                verb = 'ждёт' if noun == 'вариант решения' else 'ждут'
                lines.append(f'В очереди: {waiting_resource} {noun} {verb} ресурс.')
            if waiting_answer:
                lines.append(f'Ответ пользователя ожидают: {waiting_answer} {solution_variants(waiting_answer)}.')
            else:
                lines.append('Ответ пользователя не требуется.')
        waiting_scope = sum(c.get('status') == 'waiting-scope' for c in candidates)
        if waiting_scope:
            lines.append(f'Ожидают завершения пересекающихся задач: {waiting_scope} {solution_variants(waiting_scope)}.')
    if not compact and include_overview and value.get('session_attempts') is not None:
        lines.append('Попыток запуска LLM по журналам прогона: ' + str(value['session_attempts']) + ' (включая повторы).')
    observation = value.get('observation') or {}
    if not compact and include_overview and observation.get('report'):
        lines.append('Отчёт аудиторов: ' + str(observation['report']))
    remaining = max(0, total-done)
    if value.get('ready'):
        lines.append('Осталось: 0 задач. Обязательные проверки завершены.')
    elif total:
        lines.append(('Осталось: ' + str(remaining) + ' задач и итоговая проверка.' if remaining else
                      'Осталась итоговая проверка.') + ' Оценки времени пока нет.')
    else:
        lines.append('Остаток будет известен после проверки плана.')
    if questions and include_command:
        lines.append('Откройте отдельное окно терминала и выполните:\n' + value['answer_command'])
    return '\n'.join(lines)
