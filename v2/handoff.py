"""Small, project-local handoffs for a new interactive lead. No model or worker starts."""

import os
from itertools import islice

from controller import read, save
from managed_reads import checked

from .native import archive_path
from .protocol import fingerprint, require
from .store import attempts, describe, folder, load, lock, verify


def _note(path, state):
    file = checked(path / 'handoff.json')
    if not file.exists():
        return {'revision': 0}
    packet = read(file)
    note = packet['data']
    require(
        packet['checksum'] == fingerprint(note)
        and note['binding'] == state['binding']
        and note['after'] <= len(state['events']),
        'Проверьте целостность заметки ведущего.',
    )
    return note


def note(project, key, *, revision, after, text):
    """A lead note is deliberately outside the event log and workers' mailbox."""
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Недоступно из дочерней сессии.')
    require(type(revision) is int and revision >= 0 and type(after) is int and after > 0)
    require(isinstance(text, str) and text.strip() and len(text) <= 3000)
    path = folder(project, key)
    with lock(path):
        _, state = load(path)
        old = _note(path, state)
        data = {
            'binding': state['binding'],
            'revision': revision + 1,
            'after': after,
            'text': text,
        }
        if data == old:
            return {'key': key, 'revision': old['revision'], 'duplicate': True}
        require(
            old['revision'] == revision and old.get('after', 0) <= after <= len(state['events']),
            'Обновите handoff перед записью заметки.',
        )
        save(checked(path / 'handoff.json'), {'data': data, 'checksum': fingerprint(data)})
        return {'key': key, 'revision': data['revision'], 'duplicate': False}


def page(project, key, *, id, offset=0, limit=4000, child=None):
    """Return a bounded window into one immutable receipt, in Unicode characters."""
    require(all(type(n) is int for n in (id, offset, limit)) and id >= 0 and 1 <= limit <= 8000)
    path = folder(project, key)
    _, state = load(path)
    require(str(id) in state['receipts'], 'Нет ответа с таким номером.')
    item = verify(path, state['receipts'][str(id)])
    text = item['text']
    if child is not None:
        require(not os.environ.get('SDD_LEAD_CHILD'), 'Доступно только ведущему.')
        rows = item.get('native', {}).get('children', [])
        require(
            type(child) is int and 1 <= child <= len(rows) and rows[child - 1].get('archive'),
            'Нет сохранённого журнала с таким номером.',
        )
        text = read(archive_path(attempts(path, id), child))['answer']
    require(0 <= offset <= len(text), 'Смещение за пределами ответа.')
    end = offset + limit
    if child is not None:
        return {
            'key': key,
            'id': id,
            'child': child,
            'offset': offset,
            'length': len(text),
            'text': text[offset:end],
            'next_offset': end if end < len(text) else None,
        }
    return {
        'key': key,
        'id': id,
        'role': item['role'],
        'action': item.get('action'),
        'complete': item['complete'],
        'superseded': item.get('superseded', False),
        'incident': bool(item.get('errors') or item.get('denials') or item.get('pending')),
        'offset': offset,
        'length': len(text),
        'text': text[offset:end],
        'next_offset': end if end < len(text) else None,
    }


def brief(info):
    """Keep routine observations small without hiding the presence of incidents."""
    info['warning_count'] = len(info.pop('warnings'))
    return info


def handoff(project, key):
    path = folder(project, key)
    with lock(path):
        req, state = load(path)
        saved = _note(path, state)
    info = brief(describe(path, req, state, report=True))
    info['execution'].pop('attempts')
    for field in ('plan', 'checks', 'decisions', 'links', 'finding_history'):
        info.get('batch_review', {}).pop(field, None)
    info.pop('late_results', None)
    info.pop('preflight_result', None)
    if 'proposal' in info:
        info['proposal'].pop('diff', None)
        info['proposal'].get('since_review', {}).pop('diff', None)
    receipts = state['receipts']
    root = state['nodes'][0]
    info['revision'] = saved['revision']
    if saved['revision']:
        info['lead_note'] = {'text': saved['text'], 'after': saved['after']}
    # Never present a truncated answer as a complete review or a decision.
    info['criteria_count'] = len(info.pop('criteria'))
    info.pop('messages')
    info.pop('prior_messages', None)
    info['finding_count'] = len(info.pop('findings'))
    info['feedback_count'] = len(info.pop('feedback', []))
    for field in ('answer', 'review', 'last_response'):
        info.pop(field, None)
    info['goal_truncated'] = len(info['goal']) > 800
    info['goal'] = info['goal'][:800]
    info['pending_nodes'] = sum(node['final'] is None for node in state['nodes'][1:])
    if root['role'] in ('inspect', 'review') and not info['review_passed']:
        info['candidate_id'] = root['candidate']
    reads = (r for r in reversed(receipts.values()) if r['role'] == 'read')
    info['recent_reads'] = [
        {'id': r['id'], 'task': r['task'][:120], 'complete': r['complete']}
        for r in islice(reads, 10)
    ]
    if info['review_passed']:
        info.update(answer_id=root['candidate'], review_id=root['final'])
    if receipts:
        last = next(reversed(receipts.values()))
        info['last_result'] = {
            'id': last['id'],
            'action': last.get('action'),
            'role': last['role'],
            'complete': last['complete'],
            'length': len(last['text']),
        }
        if 'question' in info:
            info['question_truncated'] = len(info['question']) > 1600
            info['question'] = info['question'][:1600]
    for number in reversed(root['history']):
        item = receipts[str(number)]
        if item.get('action') == 'CHECKPOINT':
            info['checkpoint'] = {
                'id': number,
                'text': item['text'][:1200],
                'truncated': len(item['text']) > 1200,
            }
            break
    return info
