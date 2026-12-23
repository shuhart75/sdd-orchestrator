"""Isolated text proposals. Only the lead selects paths."""

import difflib
import hashlib
import os
import re
import stat
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from controller import read, save
from managed_reads import checked
from workspace import _forbidden

from . import rule_review
from .protocol import fingerprint, require


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def compare_hashes(before, current):
    return {
        'added': sorted(current.keys() - before.keys()),
        'removed': sorted(before.keys() - current.keys()),
        'changed': sorted(k for k in current.keys() & before.keys() if current[k] != before[k]),
    }


def basis(req, state):
    """Compare assumptions without importing another group's instructions or messages."""
    fields = {k: req.get(k) for k in ('goal', 'criteria', 'review', 'restrictions', 'facts', 'preflight')}
    fields['messages'] = req.get('prior_messages', []) + state['messages']
    fields['feedback'] = req.get('previous', {}).get('feedback', [])
    return {k: fingerprint(v) for k, v in fields.items()}


def _recheck(req, state, proposal):
    current = basis(req, state)
    changes = []
    for kind, old in req.get('evidence_basis', {}).items():
        changed = [k for k, value in current.items() if old.get(k) != value]
        if kind == 'analysis':
            delta = proposal['analysis']['source_changes']
            if delta is None or any(delta.values()):
                changed.append('sources' if delta is not None else 'unknown_sources')
        elif req[kind].get('changed_sources'):
            changed.append('sources')
        if changed:
            changes.append({'kind': kind, 'key': req[kind]['key'], 'fields': changed})
    if state['messages']:
        changes.append({'kind': 'clarifications', 'cursor': len(state['messages'])})
    if changes:
        # The graph of semantic dependencies is not known to Python.
        proposal['recheck'] = {'scope': 'all', 'reasons': changes}


def selection(targets, references):
    require(isinstance(targets, (list, tuple)) and targets, 'Укажите файлы для предложений.')
    return _selection(targets, references)


def read_selection(references):
    require(references, 'Укажите источники для чтения.')
    return _selection([], references)


def _selection(targets, references):
    require(isinstance(references, (list, tuple)), 'Проверьте список источников.')
    seen = set()
    for name in [*targets, *references]:
        require(isinstance(name, str) and name.strip() and name.isprintable())
        alias = unicodedata.normalize('NFC', name).casefold()
        parts = PurePosixPath(name).parts
        require(
            name == str(PurePosixPath(name))
            and parts
            and not any(p.startswith('.') or p != p.strip() for p in parts)
            and not _forbidden(alias)
            and not {'agents.md', 'gigacode.md'}.intersection(alias.split('/'))
            and ':' not in name
            and alias not in seen
            and '"' not in name,
            'Нужны разные обычные относительные пути без служебных файлов и ссылок.',
        )
        seen.add(alias)
    return {'targets': list(targets), 'references': list(references)}


def _read_text(root, name):
    path = root
    for part in PurePosixPath(name).parts:
        path /= part
        require(not path.is_symlink(), f'Ссылка недопустима: {name}')
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f'Нужен обычный файл: {name}')
    with path.open('rb') as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())))
        raw = stream.read()
    require(b'\0' not in raw, f'Нужен текст UTF-8: {name}')
    try:
        return raw.decode('utf-8')
    except UnicodeError:
        raise ValueError(f'Нужен текст UTF-8: {name}') from None


def _rule_paths(spec):
    for name in spec['targets'] + spec['references']:
        for parent in PurePosixPath(name).parents:
            for rule in ('AGENTS.md', 'GIGACODE.md'):
                yield str(parent / rule)


def collect(root, spec):
    """Read working files, even when untracked. Never copy settings or Git databases."""
    texts = {}
    for name in spec['targets'] + spec['references']:
        texts[name] = _read_text(root, name)
    for key in dict.fromkeys(_rule_paths(spec)):
        if os.path.lexists(root / key):
            texts[key] = _read_text(root, key)
    return texts


def freeze(root, path, spec, *, filename='inputs.json'):
    texts = collect(root, spec)
    require(texts == collect(root, spec), 'Исходные файлы изменились при копировании.')
    save(checked(path / filename), texts)
    return {'base': fingerprint(texts), 'versions': {}, 'pending': []}


def originals(path, state):
    return inputs(path, state['proposal']['base'])


def inputs(path, base, *, filename='inputs.json'):
    texts = read(checked(path / filename))
    require(fingerprint(texts) == base, 'Изменился исходный снимок.')
    return texts


def inherit(path, plan, snapshots):
    """Group edits by path before carrying any of them. Never prefer the last writer."""
    current = originals(path, {'proposal': plan})
    changes, variants = {}, {}
    for key, (spec, old, result) in snapshots.items():
        # Files specific to a different group are not changes to this group's sources.
        names = old.keys() | (current.keys() & set(_rule_paths(spec)))
        changes[key] = {
            name: difference(name, old.get(name, ''), current.get(name, ''))
            for name in sorted(names)
            if old.get(name) != current.get(name)
        }
        for name in spec['targets']:
            if result[name] != old[name]:
                variants.setdefault(name, {})[key] = result[name]
    carried, pending = {}, []
    conflicts = {key: {} for key in snapshots}
    for name, proposals in sorted(variants.items()):
        texts = set(proposals.values())
        if texts == {current[name]}:
            continue
        if len(texts) == 1 and all(name not in changes[key] for key in proposals):
            carried[name] = next(iter(texts))
            continue
        pending.append(name)
        for key, text in proposals.items():
            conflicts[key][name] = difference(name, snapshots[key][1][name], text)
    plan['pending'] = pending
    plan['carried'] = {k: sha(v) for k, v in carried.items()}
    save(checked(path / 'carried.json'), carried)
    return changes, conflicts


@contextmanager
def workspace(path, files):
    """No Git worktree, inherited project settings or shared output directory."""
    with tempfile.TemporaryDirectory(prefix='copy-', dir=path) as folder:
        root = Path(folder)
        for name, text in files.items():
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with dest.open('xb') as stream:
                stream.write(text.encode('utf-8'))
        yield root


def unchanged(root, files, *, native=False):
    # Some macOS file systems return decomposed names in directory listings.
    names = {unicodedata.normalize('NFC', name) for name in files}
    if native:
        # The CLI can rewrite its own project preferences even in plan mode.
        names.add('.gigacode/settings.json')
    try:
        return (
            not root.is_symlink()
            and all(_read_text(root, name) == text for name, text in files.items())
            and all(
                not p.is_symlink()
                and (
                    p.is_dir()
                    or unicodedata.normalize('NFC', p.relative_to(root).as_posix()) in names
                )
                for p in root.rglob('*')
            )
        )
    except (OSError, ValueError):
        return False


def _lines(text):
    # Preserve CRLF and a missing final newline, including in the patch.
    parts = text.split('\n')
    return [s + '\n' for s in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def difference(name, before, after):
    if before == after:
        return ''
    header = f'diff --git a/{name} b/{name}\n'
    delta = difflib.unified_diff(_lines(before), _lines(after), 'a/' + name, 'b/' + name)
    lines = []
    for index, line in enumerate(delta):
        if index < 2 and ' ' in name:
            line = line[:-1] + '\t\n'
        lines.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    return header + ''.join(lines)


def attachment(files, label, text):
    """Add a read-only reference to one copy, outside the source and target sets."""
    name = f'SDD-{label}-{fingerprint(text)}.txt'
    occupied = {n.split('/')[0].casefold() for n in files}
    while name.casefold() in occupied:
        name = '_' + name
    files[name] = text
    return name


def batch(path, item):
    texts = read(checked(path / f'edit-{item["id"]}.json'))
    require(
        isinstance(texts, dict)
        and all(isinstance(text, str) for text in texts.values())
        and {name: sha(text) for name, text in texts.items()} == item['outputs'],
        'Изменилась сохранённая редакция файлов.',
    )
    return texts


def _file_sets(req, state, versions, changes, original):
    """Separate a writer's last pass (including reverts) from the net patch."""
    spec = req['proposal']
    receipts = state['receipts']
    patch = {c['file'] for c in changes}
    carried = state['proposal'].get('carried', {})
    inherited = {c['file'] for c in changes if carried.get(c['file']) == c['after']}
    if 'native_edit' in req:
        # An empty batch still supersedes the preceding pass for this comparison.
        latest = next(
            (
                receipts[str(i)]
                for i in reversed(state['nodes'][0]['history'])
                if 'outputs' in receipts[str(i)]
            ),
            {},
        )
        current = {n for n in latest.get('outputs', {}) if versions.get(n) == latest['id']}
    else:
        edits = [receipts[str(i)] for i in versions.values()]
        planner = max((r['planner'] for r in edits), default=None)
        current = {
            r['file']
            for r in edits
            if r['planner'] == planner and r['input_sha256'] != r['output_sha256']
        }
    return {
        'patch': sorted(patch),
        'this_pass': sorted(current),
        'inherited': sorted(inherited - current),
        'earlier_passes': sorted(patch - current - inherited),
        'references': spec['references'],
        'rules': sorted(original.keys() - set(spec['targets']) - set(spec['references'])),
        'editable': req.get('native_edit', spec['targets']),
    }


def view(path, req, state, versions=None, *, editor=None):
    """Build one immutable revision for the planner, editors or independent reviewer."""
    original = originals(path, state)
    files = original.copy()
    changes = []
    diffs = {}
    plan = state['proposal']
    latest = versions is None
    if latest:
        versions = plan['versions']
    inherited = plan.get('carried', {})
    if inherited:
        carried = read(checked(path / 'carried.json'))
        require({k: sha(v) for k, v in carried.items()} == inherited)
        files.update(carried)
    batches = {}
    for name, number in sorted(versions.items()):
        item = state['receipts'][str(number)]
        require(item['role'] == 'edit' and item['complete'])
        if 'outputs' in item:
            require(name in req['native_edit'] and name in item['outputs'])
            if number not in batches:
                batches[number] = batch(path, item)
            files[name] = batches[number][name]
        else:
            require(item['file'] == name)
            text = read(checked(path / f'edit-{number}.json'))
            require(sha(text) == item['output_sha256'], 'Изменился результат исполнителя.')
            files[name] = text
    for name in sorted(versions.keys() | inherited.keys()):
        text = files[name]
        if text != original[name]:
            changes.append(
                {
                    'file': name,
                    'id': versions.get(name),
                    'before': sha(original[name]),
                    'after': sha(text),
                }
            )
            diffs[name] = difference(name, original[name], text)
    diff = ''.join(diffs.values())
    identity = [plan['base'], versions, sha(diff)]
    if 'previous' in req or 'native_edit' in req:
        identity.extend([state['binding'], inherited])
    revision = fingerprint(identity)
    proposal = {
        'revision': revision,
        'base': plan['base'],
        'targets': {str(i): name for i, name in enumerate(req['proposal']['targets'], 1)},
        'sources': sorted(files),
        'versions': dict(versions),
        'inherited': sorted(inherited.keys() - versions.keys()),
        'pending': list(plan['pending']),
        'changes': changes,
        'diff': diff,
        'patch_sha256': sha(diff) if diff else None,
    }
    if latest:
        proposal['file_sets'] = _file_sets(req, state, versions, changes, original)
        parent = req.get('revision_of') or req.get('seed_proposal')
        parents = [parent] if parent else req.get('combined_from', [])
        proposal['prior_approvals'] = [_approval(p) for p in parents]
        if 'analysis' in req:
            prior = req['analysis']
            # Compare only the actual documents and rules, before adding any attachments.
            proposal['analysis'] = {
                k: prior[k] for k in ('key', 'binding', 'revision', 'answer_id', 'review_id')
            }
            proposal['analysis']['source_changes'] = (
                compare_hashes(prior['hashes'], {k: sha(v) for k, v in files.items()})
                if prior['hashes'] is not None
                else None
            )
        if rule_review.tracks_findings(req):
            _recheck(req, state, proposal)
    if editor is not None:
        # The revision and patch digest always cover the entire series, including
        # edits carried from a previous group. Narrow only the inline text.
        proposal['file'] = editor
        proposal['diff'] = diffs.get(editor, '')
        if proposal['diff'] != diff:
            proposal['full_diff_file'] = attachment(files, 'changes', diff)
    return files, proposal


def since_review(path, req, state, history, files, proposal, *, report=False):
    """Compare exact snapshots. Never infer closure or transfer an approval."""
    previous = next(
        (r for r in reversed(history) if r['node'] == 0 and r['action'] == 'REVISE'),
        None,
    )
    if previous is not None:
        if 'review_versions' not in previous:  # A receipt from an older engine.
            return
        before, snapshot = view(path, req, state, previous['review_versions'])
        require(snapshot['revision'] == previous['revision'])
        origin = {
            'key': req['key'],
            'review_id': previous['id'],
            'revision': previous['revision'],
            'action': 'REVISE',
            'target': previous['target'],
        }
    elif req.get('revision_of', {}).get('changed_sources') == []:
        # With identical originals the initial carried files reconstruct exactly
        # what the previous group reviewed. Conflicts have separate evidence.
        before, _ = view(path, req, state, {})
        origin = _approval(req['revision_of'])
    elif 'seed_proposal' in req:
        before, _ = view(path, req, state, {})
        origin = _approval(req['seed_proposal'])
    elif 'combined_from' in req and 'revision_of' not in req:
        # This initial assembly has never been approved as a whole.
        before, _ = view(path, req, state, {})
        origin = {'basis': 'combined_start'}
    else:
        return
    names = [n for n in sorted(req['proposal']['targets']) if before[n] != files[n]]
    proposal['since_review'] = dict(origin, files=names)
    if names:
        delta = ''.join(difference(n, before[n], files[n]) for n in names)
        if not report:
            proposal['since_review']['diff_file'] = attachment(files, 'delta', delta)
        elif proposal['status'] in ('ready', 'no_changes'):
            proposal['since_review']['diff'] = delta
    return before


def _approval(origin):
    return {
        'key': origin['key'],
        'revision': origin['revision'],
        'action': 'APPROVE',
        'review_id': origin['review_id'],
        'target': origin['answer_id'],
    }


def assignments(spec, lines):
    shared = None
    if lines:
        header = re.fullmatch(r'ОБЩЕЕ:?\s+(.+)', lines[0], re.IGNORECASE)
        if header:
            shared = header[1]
            lines = lines[1:]
    result = {}
    for line in lines:
        match = re.fullmatch(r'([1-9][0-9]*)\s+(.+)', line)
        require(
            match and len(match[1]) <= 9,
            'Укажи номер файла, пробел и задание на каждой строке.',
        )
        slot = int(match[1])
        require(slot <= len(spec['targets']), 'Номер отсутствует в proposal.targets.')
        name = spec['targets'][slot - 1]
        require(name not in result, 'Объедини задания для одного файла.')
        result[name] = match[2]
    require(result, 'После общего условия нужны задания с номерами файлов.')
    return shared, result


def replace(text, body):
    """One or more exact, unambiguous whole-line replacements on the same input."""
    newline = '\r\n' if '\r\n' in text else '\n'
    source = text.replace('\r\n', '\n')
    require(
        '\r' not in source and (newline == '\n' or '\n' not in text.replace('\r\n', '')),
        'Смешанные окончания строк. Передай ограничение контролёру.',
    )
    blocks = body.replace('\r\n', '\n').split('<<<<<<< SEARCH\n')
    require(len(blocks) > 1, 'Не найден блок SEARCH.')
    regions = []
    for block in blocks[1:]:
        old, sep, rest = block.partition('\n=======\n')
        replacement, marker, tail = ('\n' + rest).partition('\n>>>>>>> REPLACE')
        require(
            sep
            and old
            and marker
            and not tail.strip()
            and '\0' not in replacement
            and '\r' not in replacement
            and '\n=======\n' not in replacement,
            'Проверь границы блоков SEARCH и REPLACE.',
        )
        replacement = replacement[1:]
        padded = '\n' + source + '\n'
        query = '\n' + old + '\n'
        start = padded.find(query)
        require(
            start >= 0 and start == padded.rfind(query),
            'Фрагмент не найден или неоднозначен. Скопируй уникальные полные строки.',
        )
        end = start + len(old)
        if not replacement and source[end : end + 1] == '\n':
            end += 1
        regions.append((start, end, replacement))
    limit = len(source)
    for start, end, new in sorted(regions, reverse=True):
        require(end <= limit, 'Блоки пересекаются. Объедини изменения.')
        source = source[:start] + new + source[end:]
        limit = start
    result = source.replace('\n', newline)
    require(result != text and result.strip(), 'Замена пуста или ничего не меняет.')
    return result


def record(path, req, state, item, action, body):
    """A failed turn cannot erase a sibling's work or silently resolve its own assignment."""
    plan = state['proposal']
    name = item['file']
    files, _ = view(path, req, state)
    text = files[name]
    require(sha(text) == item['input_sha256'], 'Исполнитель работал с другой версией.')
    if action == 'PATCH':
        text = replace(text, body)
    elif action == 'RESET':
        text = originals(path, state)[name]
    else:
        require(action == 'SKIP', 'Не получено решения исполнителя.')
    number = item['id']
    save(checked(path / f'edit-{number}.json'), text)
    item['output_sha256'] = sha(text)
    plan['versions'][name] = number
    plan['pending'].remove(name)


def describe(path, req, state, info, report):
    plan = state['proposal']
    info['pending_edits'] = plan['pending']
    if not report and info['status'] != 'reviewed':
        return
    files, summary = view(path, req, state)
    diff = summary.pop('diff')
    summary['status'] = 'unreviewed'
    if info['status'] == 'reviewed' or rule_review.tracks_findings(req):
        try:
            live = collect(Path(req['project']), req['proposal'])
        except (ValueError, OSError):
            live = None
        fresh = live is not None and fingerprint(live) == plan['base']
        summary['sources_current'] = fresh
        if not fresh and rule_review.tracks_findings(req):
            original = originals(path, state)
            changes = compare_hashes(original, live) if live is not None else None
            summary.setdefault('recheck', {'scope': 'all', 'reasons': []})['reasons'].append(
                {'kind': 'working_files', 'changes': changes}
            )
    if info['status'] == 'reviewed':
        node = state['nodes'][0]
        for number in (node['candidate'], node['final']):
            item = state['receipts'][str(number)]
            require(item['revision'] == summary['revision'] and not plan['pending'])
        if not fresh:
            info.update(status='stale', phase='attention', review_passed=False)
            summary['status'] = 'stale'
        else:
            summary['status'] = 'ready' if diff else 'no_changes'
            if report and diff:
                summary['diff'] = diff
    if report:
        history = [state['receipts'][str(i)] for i in state['nodes'][0]['history']]
        since_review(path, req, state, history, files, summary, report=True)
        info['proposal'] = summary
