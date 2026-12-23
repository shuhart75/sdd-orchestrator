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


def _settings(root, expected, original):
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


def capture(root, files, names, settings, facts):
    """Read each postimage once, inside the lifetime of this session only."""
    prefs = _settings(root, *settings)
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
            require(
                name in observed,
                'Для изменённого файла нет подтверждённого вызова edit.',
            )
            updates[name] = after
        # Private in-memory transfer to the owner. Never put raw documents into a receipt.
        facts['_updates'] = updates
    except (ValueError, OSError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else 'Ошибка чтения копии редактора.'
        facts['errors'].append(reason)
        facts.update(complete=False, rejected_copy=True, recovery=reason)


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
