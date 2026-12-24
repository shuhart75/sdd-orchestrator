"""Capture edits on an expiring copy. No model prose is an editing instruction to Python."""

import json
import os
import unicodedata
from pathlib import Path, PurePosixPath

from controller import save
from managed_reads import checked

from . import proposals, tool_guard
from .protocol import require

PREFS = '.gigacode/settings.json'


def targets(names):
    """A permission pattern must be a literal path, even on a case-insensitive volume."""
    selected = proposals.selection(names, ())['targets']
    for name in selected:
        require(
            all(
                c.isalnum() or c in ' _-./' or unicodedata.category(c) in ('Mn', 'Mc') for c in name
            ),
            'Для Edit нужен буквальный путь без шаблонов и специальных знаков.',
        )
    return selected


def configure(root, names, *, guarded=False):
    """Set client permissions in the copy. Only tool_guard.prepare applies OS restrictions."""
    rules = ['Edit(./' + name + ')' for name in targets(names)] if names else []
    (root / '.gigacode').mkdir(mode=0o700)
    settings = tool_guard.settings(rules) if guarded else {'permissions': {'allow': rules}}
    save(root / PREFS, settings)
    return settings, (root / PREFS).read_bytes()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate setting')
    return result


def settings_status(root, expected, original):
    # Never expose the contents of CLI preferences in a receipt.
    try:
        actual = proposals._read_text(root, PREFS)
    except (OSError, ValueError):
        return 'unreadable'
    if actual.encode() == original:
        return 'unchanged'
    try:
        data = json.loads(actual, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return 'invalid'
    if data == expected:
        return 'reformatted'
    if 'deny' in expected['permissions']:
        return 'permissions_changed'
    # Reordering exact allow rules or adding a schema version changes no grant.
    permissions = data.get('permissions') if isinstance(data, dict) else None
    if not isinstance(permissions, dict) or permissions.keys() != {'allow'}:
        return 'permissions_changed'
    rules = permissions['allow']
    if (
        isinstance(rules, list)
        and all(isinstance(rule, str) for rule in rules)
        and sorted(rules) == sorted(expected['permissions']['allow'])
    ):
        return 'permissions_unchanged'
    return 'permissions_changed'


def _nfc(name):
    return unicodedata.normalize('NFC', name)


def _raise(error):
    raise error


def _inventory(root, files):
    """Reject missing or extra entries, links and duplicate canonical names."""
    require(root.is_dir() and not root.is_symlink(), 'Подмена каталога копии.')
    names = {_nfc(name) for name in files} | {PREFS}
    folders = {str(parent) for name in names for parent in PurePosixPath(name).parents}
    for directory, children, entries in os.walk(root, onerror=_raise):
        for group, expected in ((children, folders), (entries, names)):
            for name in group:
                child = Path(directory) / name
                relative = _nfc(child.relative_to(root).as_posix())
                require(
                    not child.is_symlink() and relative in expected,
                    'В копии обнаружена ссылка или посторонний путь.',
                )
                expected.remove(relative)
    require(not names, 'В копии отсутствует исходный файл.')


def capture(root, files, names, settings, facts, *, reconcile=False):
    """Read each postimage once, inside the lifetime of this session only."""
    prefs = settings_status(root, *settings)
    facts['editor_settings'] = prefs
    try:
        require(
            prefs in ('unchanged', 'reformatted', 'permissions_unchanged'),
            'Не подтверждены временные разрешения редактора.',
        )
        _inventory(root, files)
        require(
            not facts.get('outside_editor_scope'),
            'Выполнен посторонний инструмент редактора.',
        )
        observed = {call['file'] for call in facts['edit_calls'] if call['result'] == 'returned'}
        require(
            observed.issubset(names),
            'Редактор применил edit за пределами разрешённых путей.',
        )
        updates = {}
        for name, before in files.items():
            after = proposals._read_text(root, name)
            if after == before:
                continue
            require(name in names, 'Редактор изменил источник или служебный файл.')
            updates[name] = after
        if reconcile:
            facts['file_check'] = {
                'changed': sorted(updates),
                'unchanged': sorted(set(names) - updates.keys()),
                'unconfirmed': sorted(updates.keys() - observed),
            }
            require(all(c['result'] not in ('ambiguous', 'pending') for c in facts['edit_calls']),
                    'Не подтверждён результат вызова edit. Копия проверена и отклонена.')
        require(updates.keys() <= observed, 'Для изменённого файла нет подтверждённого вызова edit.')
        # Private in-memory transfer to the owner. Never put raw documents into a receipt.
        facts['_updates'] = updates
    except (ValueError, OSError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else 'Ошибка чтения копии редактора.'
        facts['errors'].append(reason)
        facts.update(complete=False, rejected_copy=True, recovery=reason)


def reconcile(path, req, state, entry):
    """An interrupted editor owned only an expiring copy. Never replay its command."""
    _, proposal = proposals.view(path, req, state)
    require(proposal['revision'] == entry['revision']
            and proposals.originals(path, state) == proposals.collect(Path(req['project']), req['proposal']),
            'После прерывания изменились исходники или сохранённая редакция. Нужна сверка.')
    require(not checked(path / f'edit-{entry["id"]}.json').exists(),
            'Есть результат записи без квитанции. Повтор остановлен до сверки.')
    root = state['nodes'][0]
    state['receipts'][str(entry['id'])] = dict(
        entry, complete=False, action=None, task=root['task'], text='',
        stop_reason='interrupted_edit', file_check={'saved_revision': entry['revision']},
        recovery='Сохранённая редакция сверена. Изменения временной копии не подтверждены.',
    )
    root['history'].append(entry['id'])
    root['role'] = 'control'


def verified_effect(item, names, updates):
    """A claimed edit needs both an observed tool result and the reread of the copy."""
    observed = {c['file'] for c in item.get('edit_calls', ()) if c['result'] == 'returned'}
    return (isinstance(updates, dict) and updates.keys() <= observed <= set(names)
            and not item.get('rejected_copy') and item.get('file_check') == {
                'changed': sorted(updates), 'unchanged': sorted(set(names) - updates.keys()),
                'unconfirmed': [],
            })


def verify_history(path, req, state):
    """Reconcile saved postimages before allowing a verdict to travel with the patch."""
    versions = {}
    initial, _ = proposals.view(path, req, state, versions)
    hashes = {name: proposals.sha(initial[name]) for name in req['proposal']['targets']}
    for number in state['nodes'][0]['history']:
        item = state['receipts'][str(number)]
        if item['action'] == 'REVISE':
            require(item.get('review_versions') == versions)
        if item['action'] != 'DRAFT':
            continue
        outputs = item.get('outputs')
        require(verified_effect(item, req['native_edit'], outputs)
                and item.get('input_hashes') == {n: hashes[n] for n in outputs}
                and all(hashes[n] != value for n, value in outputs.items()),
                'Не подтверждено изменение сохранённых файлов.')
        if outputs:
            proposals.batch(path, item)
        versions.update(dict.fromkeys(outputs, number))
        hashes.update(outputs)
        require(hashes == item['review_plan']['target_hashes'])
    require(versions == state['proposal']['versions'])


def record(path, req, state, item, updates):
    """Commit a single writer's entire batch against the exact revision it saw."""
    files, before = proposals.view(path, req, state)
    planner = state['receipts'][str(item['planner'])]
    require(
        planner['action'] == 'BRIEF'
        and planner['revision'] == item['revision'] == before['revision']
        and planner['cursor'] == item['cursor']
        and set(updates).issubset(req['native_edit'])
    )
    item['input_revision'] = item['revision']
    item['outputs'] = {name: proposals.sha(text) for name, text in updates.items()}
    item['input_hashes'] = {name: proposals.sha(files[name]) for name in updates}
    if updates:
        save(checked(path / f'edit-{item["id"]}.json'), updates)
    plan = state['proposal']
    plan['versions'].update(dict.fromkeys(updates, item['id']))
    # Conflicts remain visible to the reviewer even when the editor kept the current text.
    if plan['pending']:
        item['conflicting_targets'] = plan['pending']
        plan['pending'] = []
    _, after = proposals.view(path, req, state)
    item['revision'] = after['revision']
