"""Project-local operator commands. Serialize submission with dispatch and final acceptance."""

import os
import time
from contextlib import contextmanager

from controller import read, save
from lead_store import load, location, log_event, require, result, snapshot
from managed_reads import checked
from platform_support import FileLock

ACTIONS = ('message', 'pause', 'resume', 'answer', 'cancel', 'incident')


@contextmanager
def gate(folder):
    lock = FileLock(checked(folder / 'dialog.lock'))
    end = time.monotonic() + 5
    while True:
        try:
            lock.__enter__()
            break
        except BlockingIOError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.03)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def mailbox(folder, state):
    path = checked(folder / 'dialog.json')
    data = read(path) if path.exists() else {'binding': state['binding'], 'entries': []}
    require(data['binding'] == state['binding'] and isinstance(data['entries'], list))
    return data


def send(project, key, action, after, relaunch, text=None, priority=False):
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Управление из дочерней сессии запрещено.')
    require(action in ACTIONS and type(after) is int and after > 0, 'Укажите последний last_seq.')
    require(type(priority) is bool and (not priority or action == 'message'))
    if action in ('message', 'answer', 'incident'):
        require(
            isinstance(text, str) and text.strip() and len(text) <= 8000, 'Проверьте текст сообщения.'
        )
    else:
        require(text is None)
    entry = {'action': action, 'after': after, 'text': text, 'priority': priority}
    folder = location(project, key)
    with gate(folder):
        _, req, state = load(project, key)
        require(req.get('dialogue') == 1, 'Эта группа не поддерживает диалог.')
        box = mailbox(folder, state)
        entries = box['entries']
        if entry in entries:
            return {
                'key': key,
                'duplicate': True,
                'command': entries.index(entry) + 1,
                'status': state['status'],
            }
        if action == 'incident':
            require(after <= len(state['events']), 'Проверьте номер события.')
            entries.append(entry)
            save(checked(folder / 'dialog.json'), box)
            return {'key': key, 'command': len(entries), 'recorded': True}
        minimum = max(e['seq'] for e in state['events'] if e['status'] == 'queued')
        require(
            after == len(state['events'])
            or (action in ('message', 'pause') and minimum <= after <= len(state['events'])),
            'Состояние изменилось. Получите lead_status.',
        )
        status = state['status']
        live = status in ('queued', 'running')
        waiting = status in ('paused', 'question')
        require(not (folder / 'cancel').exists(), 'Группа отменяется.')
        if action == 'cancel':
            require(live or waiting, 'Группа уже завершена.')
            if waiting:
                log_event(folder, state, 'cancelled')
            else:
                checked(folder / 'cancel').touch()
        else:
            require(time.time() - state['events'][0]['at'] < req['budget'], 'Срок группы истёк.')
            if action in ('resume', 'answer'):
                require(
                    status == ('question' if action == 'answer' else 'paused'),
                    'Возобновите паузу через resume или ответьте на открытый вопрос через answer.',
                )
            elif action == 'message':
                require(
                    live or status == 'paused', 'Сообщение не доставлено. Проверьте состояние группы.'
                )
            else:
                require(live, 'Приостановить можно только активную группу.')
        entries.append(entry)
        save(checked(folder / 'dialog.json'), box)
        if action in ('resume', 'answer'):
            log_event(folder, state, 'queued', resumed_after=after)
            relaunch(project, key, folder, state)
        return {'key': key, 'command': len(entries), 'status': state['status'], 'duplicate': False}


def progress(project, key, preview=False):
    info = snapshot(project, key)
    info.pop('events')
    folder, req, state = load(project, key)
    if req.get('dialogue'):
        if info.get('question_task'):
            info['question'] = (
                result(project, key, info['question_task'])['text'].strip().rsplit('\n', 1)[0].strip()
            )
        if preview:
            candidate = next(
                (
                    e
                    for e in reversed(state['events'])
                    if e.get('decision') in ('DRAFT', 'EDIT') and e['status'] == 'delivered'
                ),
                None,
            )
            if candidate:
                text = result(project, key, candidate['task'])['text']
                info['preview'] = {'task': candidate['task'], 'text': text.strip().rsplit('\n', 1)[0]}
        info['goal'] = req['goal']
        info['criteria'] = req['criteria']
        info['messages'] = mailbox(folder, state)['entries']
    return info
