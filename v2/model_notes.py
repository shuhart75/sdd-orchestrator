"""Project-local evidence for the lead. Notes are never included in worker prompts."""

import os
import time
from datetime import datetime, timezone

from controller import read, save
from managed_reads import checked

from . import rule_review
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


def _utc(value):
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds')
    except (ValueError, OSError, OverflowError):
        return None


def _reviews(receipts):
    """Link an assessment to the later verdict without treating agreement as quality."""
    reviews = {}
    for review in receipts.values():
        if review['role'] != 'review' or review.get('action') not in ('APPROVE', 'REVISE'):
            continue
        verdict = {'id': review['id'], 'action': review['action']}
        reviews.setdefault(review['target'], []).append(verdict)
        if review.get('resolutions'):
            decisions = {k: row['decision'] for row in review['resolutions'] for k in row['checks']}
            for number in review['inspections']:
                ids = [r['id'] for r in receipts[str(number)]['rule_checks']]
                reviews.setdefault(number, []).append(
                    dict(verdict, decisions={k: decisions[k] for k in ids})
                )
    return reviews


def history(project, *, role, models, limit=5, client_version=None):
    """Display recent observations for an explicit candidate list, without ranking."""
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Недоступно из дочерней сессии.')
    require(role in ('control', 'review', 'inspect', 'edit', 'read', 'preflight'))
    require(client_version is None or isinstance(client_version, str) and MODEL.fullmatch(client_version),
            'Проверьте версию клиента для сравнения.')
    require(
        isinstance(models, list) and 1 <= len(models) <= 50
        and all(isinstance(m, str) and MODEL.fullmatch(m) for m in models)
        and type(limit) is int and 1 <= limit <= 50,
        'Укажите модели и число наблюдений от 1 до 50.',
    )
    output = {m: [] for m in models}
    result = {
        'role': role, 'candidates': output, 'unreadable_groups': 0, 'unreadable_notes': 0,
        'catalog': {'source': 'explicit', 'availability_checked': False},
        'compare_client_version': client_version,
        'observations': {m: {'status': 'no_observations'} for m in output},
    }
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
            reviews = _reviews(state['receipts'])
            for r in state['receipts'].values():
                model = r.get('model')
                if (
                    model not in output or r['role'] != role or r.get('reused')
                    or not r.get('session') or r.get('model_identity') not in ('observed', 'exact')
                ):
                    continue
                verify(path, r)
                row = {k: r.get(k) for k in (
                    'id', 'started_at', 'client_version', 'permission_mode', 'model_requested',
                    'prompt_bytes', 'usage', 'elapsed_s', 'complete', 'stop_reason', 'action',
                    'superseded', 'revision',
                )}
                row.update(
                    key=req['key'],
                    observed_utc=_utc(r.get('started_at')),
                    client_matches=(client_version == r['client_version']
                                    if client_version and r.get('client_version') else None),
                    guarded_tools=bool(req.get('guarded_tools')),
                    review_mode=('rules' if rule_review.enabled(req) else
                                 'batches' if req.get('review_batches') else 'standard'),
                    joint=bool(r.get('links')),
                    mode='native-edit' if 'native_edit' in req else 'native' if req.get('native')
                    else 'proposal' if 'proposal' in req else 'read',
                    incidents=bool(r.get('denials') or r.get('errors') or r.get('pending')),
                    reviews=reviews.get(r['id'], []),
                    notes=[dict(n, at_utc=_utc(n['at'])) for n in notes if n['id'] == r['id']],
                )
                output[model].append(row)
        except (OSError, ValueError, TypeError, KeyError):
            result['unreadable_groups'] += 1
    for model, rows in output.items():
        rows.sort(key=lambda r: r['started_at'] or 0, reverse=True)
        del rows[limit:]
        if rows:
            result['observations'][model] = {
                'status': 'observed', 'last_observed_utc': rows[0]['observed_utc'],
                'client_versions': sorted({r['client_version'] for r in rows if r['client_version']}),
            }
    return result
