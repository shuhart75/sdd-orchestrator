"""Observed lifecycle and session detail, shared by terminal and web projections."""
from datetime import datetime
import math
import time


def timestamp(stamp, *, now=None, scheduled=False):
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or not math.isfinite(stamp):
        return 'время неизвестно'
    now = time.time() if now is None else now
    try:
        text = datetime.fromtimestamp(stamp).astimezone().strftime('%d.%m.%Y %H:%M:%S %z')
    except (ValueError, OverflowError, OSError):
        return 'время неизвестно'
    if scheduled:
        return text
    seconds = now-stamp
    if seconds < -60:
        return text + ' (в будущем относительно часов сервера; проверьте часы)'
    minutes = int(max(0, seconds)//60)
    age = 'меньше минуты назад' if minutes == 0 else f'{minutes} мин. назад' if minutes < 60 else f'{minutes//60} ч {minutes%60} мин. назад'
    return text + ' (' + age + ')'


def stages(value):
    tasks = value.get('tasks', [])
    done = bool(tasks) and all(t.get('status') == 'done' for t in tasks)
    ops = [o for o in value.get('operations', []) if o.get('purpose') != 'observation']
    active = value.get('status') not in ('blocked', 'interrupted', 'complete') and not value.get('telemetry_stale') and not value.get('telemetry_incomplete')
    def phase(key, title, status, description):
        return {'id': key, 'title': title, 'status': status, 'description': description}
    preflight = value.get('preflight_passed')
    plan = value.get('plan_pinned')
    result = [phase('preflight', 'Проверка возможностей и окружения',
                    'done' if preflight else 'running' if active and any(o.get('task_id') == 'preflight' for o in ops) else 'unknown',
                    'Проверка CLI, моделей, разрешений и доступных инструментов.'),
              phase('plan', 'Планирование и проверка плана',
                    'done' if plan else 'running' if active and any('plan' in str(o.get('task_id')) for o in ops) else 'pending',
                    'Состав задач, зависимости, области изменений и обязательные проверки.'),
              phase('tasks', 'Выполнение задач', 'done' if done else 'blocked' if any(t.get('status') == 'blocked' for t in tasks) else 'interrupted' if tasks and value.get('status') == 'interrupted' else 'running' if active and tasks else 'pending',
                    f"Принято {sum(t.get('status') == 'done' for t in tasks)} из {len(tasks)} задач. Разработка, проверки и независимое ревью каждой задачи.")]
    integration = value.get('integration') or 'pending'
    if (integration == 'blocked' and active and value.get('status') == 'running'
            and any(o.get('task_id') == 'integration' and o.get('purpose') != 'observation' for o in ops)):
        integration = 'running'
    if value.get('status') == 'interrupted' and integration == 'running':
        integration = 'interrupted'
    result.append(phase('integration', 'Итоговая приёмка всего решения', integration,
                        'Проверка всех требований на общем результате, исправление межкомпонентных дефектов и независимое ревью.'))
    checks = value.get('integration_checks') or []
    if checks:
        passed = sum(c.get('returncode') == 0 and not c.get('timed_out') for c in checks)
        result[-1]['description'] += f' Сохранённый результат проверок: {passed} из {len(checks)} успешны.'
    if value.get('integration_attempts') is not None:
        result[-1]['description'] += ' Попыток исполнения: ' + str(value['integration_attempts']) + '.'
    if value.get('integration_error') and integration != 'running':
        result[-1]['error'] = value['integration_error']
    for candidate in value.get('integration_candidates', []):
        steps = candidate.get('check_progress', {}).get('steps') or []
        if steps:
            passed = sum(s.get('status') == 'completed' and s.get('report', {}).get('ok') is True for s in steps)
            reused = sum(bool(s.get('reused')) for s in steps)
            result[-1]['description'] += (f" {candidate.get('model')}: сохранено успешных проверок {passed}; "
                                         f'переиспользовано {reused}. Это не итоговая приёмка.')
    waits = value.get('integration_waits', []) if integration != 'done' else []
    if waits:
        pending = list(dict.fromkeys(', '.join(item['requirements']) + ': ' + item['next_step']
                       for wait in waits for item in wait.get('items', [])))
        result[-1]['description'] += ' Незакрытые обязательства: ' + '; '.join(pending)
    result[-1]['operations'] = []
    for op in ops:
        if op.get('task_id') != 'integration':
            continue
        raw = op.get('phase') or op.get('stage')
        activity = {
            'execute': 'Разработка и исправления итогового решения',
            'разработка': 'Разработка и исправления итогового решения',
            'repair': 'Исправление замечаний итоговой приёмки',
            'review': 'Независимое ревью итогового решения',
            'независимое ревью': 'Независимое ревью итогового решения',
            'checks': 'Обязательные проверки итогового решения',
            'обязательные проверки': 'Обязательные проверки итогового решения',
            'adjudicate': 'Разбор замечаний итоговой приёмки',
            'разбор спорного замечания': 'Разбор замечаний итоговой приёмки',
        }.get(raw, 'Обязательные проверки итогового решения' if op.get('kind') == 'check'
              else raw or 'Подготовка итоговой приёмки')
        result[-1]['operations'].append({
            'activity': activity, 'model': op.get('model'),
            'elapsed_seconds': op.get('elapsed_seconds'),
            'current': active and integration == 'running',
        })
    result.append(phase('readiness', 'Завершение и выдача результата', 'done' if value.get('ready') else 'pending',
                        'Закрепление проверенного результата и разрешение экспорта. Принятие задач само по себе не означает готовность.'))
    return result
