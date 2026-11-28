"""Durable, idempotent run messages; only the controller binds instructions."""
import re
import time
from pathlib import Path
from controller import read, save
from platform_support import FileLock

ID = re.compile(r"[0-9a-f]{32}")


def folder(root):
    path = Path(root) / 'operator-dialogue'
    if path.is_symlink():
        raise ValueError('Каталог вводных не может быть ссылкой.')
    path.mkdir(exist_ok=True, mode=0o700)
    return path


def messages(root):
    path = Path(root) / 'operator-dialogue'
    if not path.exists():
        return []
    if path.is_symlink():
        raise ValueError('Каталог вводных не может быть ссылкой.')
    result = []
    for file in path.glob('message-*.json'):
        if file.is_symlink():
            raise ValueError('Сообщение не может быть ссылкой.')
        item = read(file)
        validate(item['request'])
        if file.name != 'message-' + item['request']['id'] + '.json':
            raise ValueError('Нарушена идентичность сообщения.')
        result.append(item)
    return sorted(result, key=lambda item: (item['created_at'], item['request']['id']))


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'id', 'text', 'kind'}
            or not isinstance(value['id'], str) or not ID.fullmatch(value['id'])
            or value['kind'] not in ('clarification', 'scope')
            or not isinstance(value['text'], str) or not value['text'].strip()
            or len(value['text']) > 20000):
        raise ValueError('Укажите вводную до 20 000 символов и её тип.')


def submit(root, value):
    validate(value)
    path = folder(root)
    with FileLock(path / 'submit.lock'):
        target = path / ('message-' + value['id'] + '.json')
        if target.is_symlink():
            raise ValueError('Некорректный путь сообщения.')
        if target.exists():
            if read(target)['request'] != value:
                raise ValueError('Этот номер уже принадлежит другому сообщению.')
        else:
            save(target, {'request': value, 'created_at': time.time()})
    return {'id': value['id'], 'saved': True}


def eligible(root):
    return [item['request'] for item in messages(root)
            if item['request']['kind'] == 'clarification']


def bind(runner):
    """Called only with no worker active. Incoming mail never mutates run state."""
    items = eligible(runner.root)
    runner.state['dialogue_inputs'] = items


def context(runner):
    return runner.state.get('dialogue_inputs', [])


def session_inputs(runner):
    """Snapshot fresh mail for one session without changing concurrent workers."""
    items = eligible(runner.root)
    bound_ids = {item["id"] for item in context(runner)}
    pending = [item for item in items if item["id"] not in bound_ids]
    text = ""
    if pending:
        text = ("\nAdditional operator clarifications for this session (do not override pinned requirements, checks or permissions):\n"
                + "\n".join("[" + item["id"] + "] " + item["text"] for item in pending)
                + "\nAsk for a decision if these conflict with the agreed scope. Final acceptance will revalidate all clarifications.\n")
    return text, items


def delivered(runner, session_log, task, role, items=None):
    items = context(runner) if items is None else items
    if not items:
        return
    path = folder(runner.root)
    # Separate files allow simultaneous candidate sessions without a lost update.
    save(path / ('delivery-' + session_log.name + '.json'), {
        'ids': [item['id'] for item in items], 'task': task, 'role': role,
        'session': str(session_log), 'at': time.time(),
        'revision': runner.state.get('operator_revision', {}).get('id')})


def view(root, state):
    bound = {i['id'] for i in state.get('dialogue_inputs', [])}
    verified = state.get('instruction_verification', {}).get('revision')
    current = state.get('operator_revision', {}).get('id')
    deliveries = []
    path = Path(root) / 'operator-dialogue'
    if path.is_dir() and not path.is_symlink():
        for file in path.glob('delivery-*.json'):
            if not file.is_symlink():
                deliveries.append(read(file))
    result = []
    for item in messages(root):
        req = item['request']
        sent = [d for d in deliveries if req['id'] in d['ids']]
        status = ('needs-revision' if req['kind'] == 'scope' else
                  'verified' if req['id'] in bound and current and verified == current else
                  'delivered' if sent else 'bound' if req['id'] in bound else 'queued')
        result.append({**req, 'created_at': item['created_at'], 'status': status,
                       'deliveries': sent[-20:]})
    return result
