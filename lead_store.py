"""Project-scoped, single-writer journal for the interactive lead."""

import hashlib
import os
import re
import time

from bootstrap import app_root
from controller import digest, read, save
from managed_reads import checked
from platform_support import FileLock
from read_advice import NAME
from transport import parse_events


def require(condition, message='Повреждены материалы поручения.'):
    if not condition:
        raise ValueError(message)


def token(data):
    return hashlib.sha256(data).hexdigest()


def scope(project):
    return checked(checked(app_root() / 'leads') / token(os.fsencode(os.path.normcase(str(project)))))


def location(project, key):
    require(NAME.fullmatch(key), 'Недопустимый ключ поручения.')
    return checked(scope(project) / token(key.encode()))


def attempt(folder, label):
    require(NAME.fullmatch(label))
    return checked(folder / ('session-' + label))


def log_event(folder, state, status, label=None, **fields):
    event = dict(seq=len(state['events']) + 1, status=status, at=time.time(), **fields)
    if label is None:
        state['status'] = status
    else:
        event['task'] = label
        state['tasks'][label] = status
    state['events'].append(event)
    save(checked(folder / 'state.json'), state)


def load(project, key):
    folder = location(project, key)
    path = checked(folder / 'request.json')
    req = read(path)
    state = read(checked(folder / 'state.json'))
    require(
        req['version'] in (1, 2)
        and req['key'] == key
        and req['project'] == str(project)
        and state['binding'] == digest(path)
    )
    tasks = dict.fromkeys(req['tasks'], 'pending')
    if req['version'] == 1 and req['review']:
        tasks['review'] = 'pending'
    status = None
    for seq, item in enumerate(state['events'], 1):
        require(seq == item['seq'])
        if 'task' in item:
            if req['version'] == 2 and item['status'] == 'running':
                require(
                    re.fullmatch(r'(control|review|read)-[1-9][0-9]*', item['task'])
                    and item['task'] not in tasks
                )
                tasks[item['task']] = 'running'
            require(item['task'] in tasks)
            tasks[item['task']] = item['status']
        else:
            status = item['status']
    require(state['events'] and status == state['status'] and tasks == state['tasks'])
    if status == 'reviewed':
        require(req['version'] == 2 and not any(v == 'running' for v in tasks.values()))
        delivered = [e for e in state['events'] if e['status'] == 'delivered']
        require(
            len(delivered) >= 2
            and delivered[-1]['task'].startswith('review-')
            and (
                delivered[-2]['task'].startswith('control-')
                or (req.get('dialogue') == 1 and delivered[-2].get('decision') == 'EDIT')
            )
            and state['events'][-2] == delivered[-1]
            and len({e['session'] for e in delivered}) == len(delivered)
        )
    if status == 'returned':
        require(set(tasks.values()) == {'delivered'})
    return folder, req, state


def transport_complete(data):
    # A tool may fail before the model finds another source. Surface these
    # errors to the next reader without turning them into a verdict.
    return (
        data['terminal_result']
        and data['session_id']
        and data['text'].strip()
        and data['errors'] == data['tool_errors']
        and not data['permission_denials']
    )


def result(project, key, label, *, partial=False):
    folder, _, state = load(project, key)
    matches = [e for e in state['events'] if e.get('task') == label and 'stream' in e]
    require(len(matches) == 1, 'Нет сохранённого потока этой сессии.')
    (event,) = matches
    log = attempt(folder, label)
    stream, prompt = checked(log / 'stdout.jsonl'), checked(log / 'prompt.txt')
    require(
        state['tasks'][label] == event['status']
        and digest(stream) == event['stream']
        and digest(prompt) == event['prompt_hash']
    )
    data = parse_events(stream)
    delivered = event['status'] == 'delivered'
    if delivered:
        require(transport_complete(data) and token(data['session_id'].encode()) == event['session'])
    else:
        require(partial, 'Нет полного ответа. Для диагностики укажите --partial.')
    return {
        'key': key,
        'task': label,
        'status': event['status'],
        'partial': not delivered,
        'stream': event['stream'],
        'tool_errors': len(data['tool_errors']),
        'pending_calls': event['pending_calls'],
        'errors': data['errors'],
        'denials': data['permission_denials'],
        'text': data['text'],
    }


PHASES = {
    'preparing': 'Подготовка к запуску',
    'autonomous': 'Автономная работа начата',
    'attention': 'Требуется решение',
    'finished': 'Работа завершена',
}


def wait_ready(project, key, seconds):
    end = time.monotonic() + seconds
    while True:
        info = snapshot(project, key)
        if info['phase'] != 'preparing' or time.monotonic() >= end:
            return info
        time.sleep(0.2)


def snapshot(project, key, after=0):
    folder, req, state = load(project, key)
    now = time.time()
    events = state['events']
    require(0 <= after <= len(events), 'Проверьте номер события.')
    status = state['status']
    if status == 'running':
        try:
            with FileLock(checked(folder / 'owner.lock')):
                _, _, state = load(project, key)
                status = 'interrupted' if state['status'] == 'running' else state['status']
                events = state['events']
        except BlockingIOError:
            pass
    epoch = max(e['seq'] for e in events if e['status'] == 'queued')
    if status == 'queued' and now - events[epoch - 1]['at'] > 60:
        status = 'launch_unconfirmed'
    # A reserved slot or a running Python owner alone is insufficient.
    ready = [(e['seq'], e['ready_at']) for e in events if e.get('ready_at')]
    active = {}
    for label, phase in state['tasks'].items():
        if phase != 'running':
            continue
        path = checked(attempt(folder, label) / 'activity.json')
        try:
            stats = read(path)
            age = max(0, now - path.stat().st_mtime)
        except (OSError, ValueError):
            stats = {}
            age = now - next(
                e['at'] for e in events if e.get('task') == label and e['status'] == 'running'
            )
        if stats.get('root_started_at'):
            ready.append((len(events), stats['root_started_at']))
        idle = max(0, round(age + stats.get('idle_seconds', 0)))
        active[label] = {
            'idle_s': idle,
            'quiet': idle >= req['quiet_after'],
            'calls': stats.get('tool_calls', 0),
            'results': stats.get('tool_results', 0),
            'pending_calls': stats.get('pending_calls', 0),
        }
    waiting = status in ('paused', 'question') and req.get('dialogue') == 1
    if waiting and now - events[0]['at'] >= req['budget']:
        status = 'budget_exhausted'
        waiting = False
    live = status in ('queued', 'running')
    public = [
        {k: v for k, v in e.items() if k not in ('prompt_hash', 'stream', 'session')}
        for e in events[after:]
    ]
    elapsed = max(0, round((now if live or waiting else events[-1]['at']) - events[0]['at']))
    current = min((at for seq, at in ready if seq >= epoch), default=None)
    first = min((at for _, at in ready), default=None)
    incidents = [
        {
            'task': e['task'],
            'seq': e['seq'],
            'source': 'denial',
            'after_start': bool(first and e['at'] >= first),
        }
        for e in events
        if e['status'] == 'denied'
    ]
    cancel = (folder / 'cancel').exists()
    if status in ('reviewed', 'returned', 'cancelled'):
        phase = 'finished'
    elif not live or cancel or elapsed >= req['budget']:
        phase = 'attention'
    elif status == 'running' and current:
        phase = 'autonomous'
    else:
        phase = 'preparing'
    dialog = {}
    if req.get('dialogue'):
        from lead_dialog import mailbox

        entries = mailbox(folder, state)['entries']
        incidents.extend(
            {'seq': m['after'], 'source': 'operator', 'after_start': True}
            for m in entries
            if m['action'] == 'incident'
        )
        cursor = max((e.get('mail_cursor', 0) for e in events), default=0)
        pausing = live and any(m['action'] == 'pause' for m in entries[cursor:])
        if pausing:
            phase = 'attention'
        dialog = {
            'dialogue': True,
            'command_count': len(entries),
            'pause_requested': pausing,
            'dispatched_through': cursor,
        }
        if status == 'question':
            dialog['question_task'] = next(e['task'] for e in reversed(events) if e.get('task'))
    acknowledged = not live and checked(folder / 'ack').exists()
    return {
        **dialog,
        'key': key,
        'status': status,
        'last_seq': len(events),
        'elapsed_s': elapsed,
        'remaining_s': max(0, req['budget'] - elapsed) if live or waiting else 0,
        'tasks': state['tasks'],
        'active': active if live else {},
        'events': public,
        'cancel_requested': cancel,
        'phase': phase,
        'phase_label': PHASES[phase],
        'autonomous_at': current,
        'permission_incidents': incidents,
        'acknowledged': acknowledged,
        'needs_lead': not live and not acknowledged,
    }


def inbox(project):
    root = scope(project)
    if not root.exists():
        return []
    items = []
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir() or not (folder / 'state.json').exists():
            continue
        try:
            key = read(checked(folder / 'request.json'))['key']
            require(location(project, key) == folder)
            item = snapshot(project, key)
            if not item['acknowledged']:
                item.pop('events')
                items.append(item)
        except (KeyError, ValueError, OSError, TypeError):
            items.append({'status': 'unreadable', 'needs_lead': True})
    return items
