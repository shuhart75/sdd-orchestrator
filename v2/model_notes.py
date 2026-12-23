"""Project-local evidence for the lead. Notes are never included in worker prompts."""

import os
import time

from controller import read, save
from managed_reads import checked

from .observations import MODEL
from .protocol import fingerprint, require
from .store import folder, load, lock, scope, verify


def _notes(path, binding):
    file = checked(path / 'model-notes.json')
    if not file.exists():
        return []
    data = read(file)
    notes = data['notes']
    require(
        data['binding'] == binding and fingerprint(notes) == data['checksum']
        and isinstance(notes, list)
        and all(isinstance(n, dict) and set(n) == {'at', 'text', 'id'}
                and type(n['id']) is int and isinstance(n['text'], str)
                and isinstance(n['at'], (int, float)) for n in notes),
        'Проверьте файл заметок о моделях.',
    )
    return notes


def add(project, key, *, id, text):
    """Attach a dated expert observation to one identified attempt without changing it."""
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Недоступно из дочерней сессии.')
    require(type(id) is int and id > 0)
    require(isinstance(text, str) and text.strip() and len(text) <= 1500)
    path = folder(project, key)
    with lock(path):
        _, state = load(path)
        receipt = state['receipts'].get(str(id))
        require(
            receipt and receipt.get('model_identity') in ('observed', 'exact')
            and receipt.get('session') and not receipt.get('reused'),
            'Нет попытки с подтверждённой моделью.',
        )
        verify(path, receipt)
        notes = _notes(path, state['binding'])
        if not any(n['id'] == id and n['text'] == text for n in notes):
            notes.append({'id': id, 'at': time.time(), 'text': text})
            save(checked(path / 'model-notes.json'), {
                'binding': state['binding'], 'notes': notes, 'checksum': fingerprint(notes),
            })
        return {'key': key, 'id': id, 'model': receipt['model'], 'notes': len(notes)}


def history(project, *, role, models, limit=5):
    """Display recent observations for an explicit candidate list, without ranking."""
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Недоступно из дочерней сессии.')
    require(role in ('control', 'review', 'inspect', 'edit', 'read', 'preflight'))
    require(
        isinstance(models, list) and 1 <= len(models) <= 50
        and all(isinstance(m, str) and MODEL.fullmatch(m) for m in models)
        and type(limit) is int and 1 <= limit <= 50,
        'Укажите модели и число наблюдений от 1 до 50.',
    )
    output = {m: [] for m in models}
    result = {'role': role, 'candidates': output, 'unreadable_groups': 0, 'unreadable_notes': 0}
    root = scope(project)
    if not root.is_dir():
        return result
    for path in root.iterdir():
        if path.is_symlink() or not path.is_dir() or not (path / 'state.json').is_file():
            continue
        try:
            req, state = load(path)
            if req['project'] != str(project):
                continue
            try:
                notes = _notes(path, state['binding'])
            except (OSError, ValueError, TypeError, KeyError):
                result['unreadable_notes'] += 1
                notes = []
            reviews = {}
            for review in state['receipts'].values():
                if review.get('role') == 'review' and review.get('action') in ('APPROVE', 'REVISE'):
                    reviews.setdefault(review['target'], []).append({
                        'id': review['id'], 'action': review['action'],
                    })
            for r in state['receipts'].values():
                model = r.get('model')
                if (
                    model not in output or r['role'] != role or r.get('reused')
                    or not r.get('session') or r.get('model_identity') not in ('observed', 'exact')
                ):
                    continue
                row = {k: r.get(k) for k in (
                    'id', 'started_at', 'client_version', 'permission_mode', 'model_requested',
                    'prompt_bytes', 'usage', 'elapsed_s', 'complete', 'stop_reason', 'action',
                    'superseded', 'revision',
                )}
                row.update(
                    key=req['key'],
                    mode='native-edit' if 'native_edit' in req else 'native' if req.get('native')
                    else 'proposal' if 'proposal' in req else 'read',
                    incidents=bool(r.get('denials') or r.get('errors') or r.get('pending')),
                    reviews=reviews.get(r['id'], []),
                    notes=[n for n in notes if n['id'] == r['id']],
                )
                output[model].append(row)
        except (OSError, ValueError, TypeError, KeyError):
            result['unreadable_groups'] += 1
    for rows in output.values():
        rows.sort(key=lambda r: r['started_at'] or 0, reverse=True)
        del rows[limit:]
    return result
