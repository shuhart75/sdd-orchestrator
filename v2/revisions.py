"""Continue verified groups without reopening them or trusting exported patches."""

from pathlib import Path

from controller import read, save
from managed_reads import checked

from . import proposals, sources
from .protocol import fingerprint, require
from .store import approved, findings, folder, load, verify


def archive(path, req):
    if 'previous' not in req:
        return []
    data = read(checked(path / 'archive.json'))
    require(fingerprint(data) == req['previous']['checksum'], 'Изменился архив ответов.')
    return data


def _records(parent, old, state):
    # Only include responses already visible to the root, never the private lead note.
    yield from archive(parent, old)
    for number in state['nodes'][0]['history']:
        item = state['receipts'][str(number)]
        yield {
            'key': old['key'],
            'id': number,
            'role': item['role'],
            'text': item['text'],
            'complete': item['complete'],
            'action': item['action'],
            'superseded': item.get('superseded', False),
            'errors': item.get('errors', []),
            'denials': item.get('denials', []),
            'pending': item.get('pending', []),
        }


def _save_archive(path, previous, records):
    save(checked(path / 'archive.json'), records)
    previous['checksum'] = fingerprint(records)
    previous['index'] = [
        {
            'index': i,
            'key': r['key'],
            'id': r['id'],
            'role': r['role'],
            'length': len(r['text']),
            'complete': r['complete'],
            'superseded': r['superseded'],
        }
        for i, r in enumerate(records, 1)
    ]


def _combined_spec(req, parents, origins):
    """Only the union of explicit targets is editable. Views can share references."""
    require(all('proposal' in p for p in parents), 'Для объединения нужны группы с предложениями.')
    targets = list(dict.fromkeys(name for p in parents for name in p['proposal']['targets']))
    refs = dict.fromkeys(name for p in parents for name in p['proposal']['references'])
    req['proposal'] = proposals.selection(targets, [name for name in refs if name not in targets])
    for old, origin in zip(parents, origins):
        origin['targets'] = old['proposal']['targets']
        origin['dependent_references'] = sorted(set(old['proposal']['references']) & set(targets))
    req['combined_from'] = origins
    req['goal'] = (
        'Согласуй предложения по замечаниям ведущего и целям исходных групп.\n'
        + '\n'.join(f'[{p["key"]}] {p["goal"]}' for p in parents)
    )
    req['criteria'] = [f'[{p["key"]}] {c}' for p in parents for c in p['criteria']]
    req['criteria'].append('Сверь совместимость изменений и их влияние на связанные документы.')
    for field in ('review', 'preflight'):
        parts = [f'[{p["key"]}] {p[field]}' for p in parents if p.get(field)]
        if parts:
            req[field] = '\n'.join(parts)
    for field in ('facts', 'restrictions', 'topics'):
        req[field] = list(dict.fromkeys(s for p in parents for s in p.get(field, [])))
    # Profile selects local advice only. Never choose one parent's private hints for another.
    profiles = {p['profile'] for p in parents}
    req['profile'] = parents[0]['profile'] if len(profiles) == 1 else 'default'


def _verified(parent, project, key, combined):
    """Check the saved draft, review, receipts and files before they enter the union."""
    old, state = load(parent)
    candidate, review = approved(state, path=parent, req=old)
    require(old['key'] == key and old['project'] == str(project))
    for item in state['receipts'].values():
        verify(parent, item)
    origin = {
        'key': key,
        'binding': state['binding'],
        'answer_id': candidate['id'],
        'review_id': review['id'],
        'last_seq': len(state['events']),
    }
    snapshot = None
    if 'proposal' in old:
        result, summary = proposals.view(parent, old, state)
        require(
            not summary['pending']
            and candidate['revision'] == review['revision'] == summary['revision']
        )
        origin['revision'] = summary['revision']
        if combined:
            origin['proposed'] = {c['file']: c['after'] for c in summary['changes']}
        snapshot = (old['proposal'], proposals.originals(parent, state), result)
    elif 'native_inputs' in old:
        sources.inputs(parent, state, verify_history=True)
        old = sources.context(old, state)
        origin['revision'] = state['native_base']
    return old, state, origin, snapshot


def reference_list(project, key, references, references_from):
    """Import only explicit source names, never proposed text, prompts or permissions."""
    selection = proposals.read_selection(references) if references else {'references': []}
    if references_from is None:
        return selection['references'], None
    require(references_from != key, 'Укажите другую группу для списка источников.')
    parent = folder(project, references_from)
    old, _, origin, _ = _verified(parent, project, references_from, False)
    donor = old.get('proposal') or old.get('native_inputs')
    require(donor, 'У группы нет зафиксированного списка источников.')
    selection = sources.extend(selection, donor['targets'] + donor['references'])
    return selection['references'], {'key': references_from, 'revision': origin['revision']}


def _sessions(old, state):
    return (
        {r['session'] for r in state['receipts'].values() if r.get('session')}
        | set(old.get('previous', {}).get('sessions', []))
        | set(old.get('seed_sessions', []))
    )


def select_analysis(req, project, key, donor):
    """Freeze two verified public replies as evidence, with no executable request fields."""
    require('native_edit' in req, 'Для --analysis-from укажите --native-edit.')
    require(donor != key, 'Для разбора укажите другую группу.')
    parent = folder(project, donor)
    old, state, origin, snapshot = _verified(parent, project, donor, False)
    req.setdefault('evidence_basis', {})['analysis'] = proposals.basis(old, state)
    hashes = None
    if snapshot is not None:
        hashes = sources.hashes(snapshot[2])
    elif 'native_inputs' in old:
        hashes = sources.hashes(sources.inputs(parent, state))
    req['analysis'] = {
        'key': donor,
        'revision': origin.get('revision'),
        'binding': origin['binding'],
        'answer_id': origin['answer_id'],
        'review_id': origin['review_id'],
        'hashes': hashes,
        'answer': state['receipts'][str(origin['answer_id'])]['text'],
        'review': state['receipts'][str(origin['review_id'])]['text'],
    }
    req['seed_sessions'] = sorted(set(req.get('seed_sessions', [])) | _sessions(old, state))


def select_editor(req, project, key, targets, references, donor):
    """Select editable files explicitly. An optional proposal supplies text, never authority."""
    req['native_edit'] = targets
    paths = targets
    saved = None
    if donor is not None:
        require(donor != key, 'Для доработки предложения нужен новый ключ.')
        old, state, origin, saved = _verified(folder(project, donor), project, donor, False)
        req.setdefault('evidence_basis', {})['seed_proposal'] = proposals.basis(old, state)
        require(saved is not None, 'У группы нет проверенного предложения.')
        spec = old['proposal']
        paths = spec['targets']
        require(set(targets) <= set(paths), 'Файл не входит в цели исходного предложения.')
        references = list(dict.fromkeys(spec['references'] + list(references)))
        origin['base'] = state['proposal']['base']
        req['seed_proposal'] = origin
        req['seed_sessions'] = sorted(_sessions(old, state))
    req['proposal'] = proposals.selection(paths, [n for n in references if n not in paths])
    return saved


def seed(path, req, plan, saved):
    """Use the already verified texts, never read a second revision of the parent."""
    key = req['seed_proposal']['key']
    spec, old, _ = saved
    current = proposals.originals(path, {'proposal': plan})
    names = set(spec['targets'] + spec['references']) | set(proposals._rule_paths(spec))
    require(
        {name: current[name] for name in names if name in current} == old,
        'Исходники предложения изменились. Сначала сверьте изменения через revise.',
    )
    proposals.inherit(path, plan, {key: saved})
    require(not plan['pending'])


def prepare(path, req, source, feedback):
    """A single source keeps the original revise protocol and saved-report shape."""
    project = Path(req['project'])
    combined = isinstance(source, list)
    parents, origins, snapshots = [], [], {}
    records, sessions = {}, set()
    previous = req['previous'] = {'feedback': [], 'findings': []}
    req['prior_messages'] = []
    for key in source if combined else [source]:
        parent = folder(project, key)
        old, state, origin, snapshot = _verified(parent, project, key, combined)
        if req.get('review_batches'):
            req.setdefault('evidence_basis', {})['revision_of'] = proposals.basis(old, state)
        if not combined and ('native_inputs' in old or 'native_edit' in req):
            if 'native_inputs' in old:
                previous['source_hashes'] = sources.hashes(sources.inputs(parent, state))
            previous['review'] = state['receipts'][str(origin['review_id'])]['text']
        if snapshot is not None:
            snapshots[key] = snapshot
        sessions.update(_sessions(old, state))
        parents.append(old)
        origins.append(origin)
        prior = old.get('previous', {})
        for record in _records(parent, old, state):
            # Two branches may share an ancestor. Local receipt numbers alone are ambiguous.
            identity = record['key'], record['id']
            require(records.setdefault(identity, record) == record)
        for field, items in (
            ('feedback', prior.get('feedback', [])),
            ('findings', findings(old, state)),
        ):
            for item in items:
                if item not in previous[field]:
                    previous[field].append(item)
        for message in old.get('prior_messages', []) + state['messages']:
            req['prior_messages'].append({'key': key, **message} if combined else message)
        if not combined:
            previous['answer'] = state['receipts'][str(origin['answer_id'])]['text']

    if combined:
        _combined_spec(req, parents, origins)
    else:
        req['revision_of'] = origins[0]
        for field in (
            'goal',
            'criteria',
            'review',
            'facts',
            'restrictions',
            'preflight',
            'profile',
            'topics',
            'materials',
            'proposal',
            'combined_from',
            'native',
            'native_inputs',
        ):
            if field in parents[0]:
                req[field] = parents[0][field]
    if 'native_edit' in req:
        require(
            'proposal' in req and set(req['native_edit']) <= set(req['proposal']['targets']),
            'Укажите только файлы исходного предложения.',
        )
        req['native'] = True
        spec = req['proposal']
        extra = req.get('extra_references', [])
        refs = list(dict.fromkeys(spec['references'] + extra))
        req['proposal'] = proposals.selection(
            spec['targets'], [name for name in refs if name not in spec['targets']]
        )
    elif not combined and 'native_edit' in parents[0]:
        raise ValueError('Для новой редакции повторно укажите файлы через --native-edit.')
    elif req.get('extra_references'):
        require(
            'native_inputs' in req,
            'Дополнить можно только чтение --native с копией источников.',
        )
        req['native_inputs'] = sources.extend(req['native_inputs'], req['extra_references'])
    require(
        not req.get('allow_agent') or req.get('native_inputs') or req.get('native_edit'),
        'Временное разрешение Agent доступно только для копии источников --native.',
    )
    previous['feedback'].append(
        {
            'key': req['key'],
            'text': feedback,
            'source': 'lead',
            'about': [
                {'key': o['key'], 'target': o['answer_id'], 'revision': o.get('revision')}
                for o in origins
            ],
        }
    )
    previous['sessions'] = sorted(sessions)
    _save_archive(path, previous, list(records.values()))
    if 'proposal' not in req:
        return None
    plan = proposals.freeze(project, path, req['proposal'])
    changes, conflicts = proposals.inherit(path, plan, snapshots)
    if 'native_edit' in req:
        require(
            set(plan['pending']) <= set(req['native_edit']),
            'Конфликтующие файлы требуют явного разрешения --native-edit.',
        )
    for origin in origins:
        key = origin['key']
        origin.update(
            changed_sources=sorted(changes[key]), conflicting_targets=sorted(conflicts[key])
        )
    if combined:
        previous['source_changes'] = {k: v for k, v in changes.items() if v}
        previous['conflicting_edits'] = {k: v for k, v in conflicts.items() if v}
    else:
        previous.update(source_changes=changes[source], conflicting_edits=conflicts[source])
    return plan
