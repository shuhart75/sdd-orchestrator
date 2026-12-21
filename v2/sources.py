"""Explicit, versioned inputs for native reading. No paths from model output."""

from . import proposals
from .protocol import require


def extend(spec, references):
    """Merge exact overlaps, but reject ambiguous spellings and reserved names."""
    names = spec['references']
    proposals.read_selection(references)
    return proposals.read_selection(names + [name for name in references if name not in names])


def context(req, state):
    """The request stays immutable, including after an answer with more sources."""
    updates = state.get('source_updates', [])
    if not updates:
        return req
    spec = req['native_inputs']
    for update in updates:
        if update.get('references'):
            spec = extend(spec, update['references'])
    return dict(req, native_inputs=spec, source_updates=updates)


def _filename(after):
    if after is None:
        return 'inputs.json'
    require(type(after) is int and after > 0)
    return f'inputs-after-{after}.json'


def inputs(path, state, *, verify_history=False):
    """A prior snapshot never acquires a new meaning when more files arrive."""
    base = state['native_base']
    updates = state.get('source_updates', [])
    if updates:
        require(updates[-1]['snapshot'] == base)
    if verify_history:
        previous = None
        for update in updates:
            if 'after' in update:
                proposals.inputs(path, update['previous'], filename=_filename(previous))
                previous = update['after']
    after = updates[-1].get('after') if updates else None
    return proposals.inputs(path, base, filename=_filename(after))


def hashes(files):
    return {name: proposals.sha(text) for name, text in files.items()}


def freeze(project, path, req, state, *, after=None, references=()):
    spec = context(req, state)['native_inputs']
    if after is None:
        before = req.get('previous', {}).get('source_hashes')
        previous = req.get('revision_of', {}).get('revision')
    else:
        before = hashes(inputs(path, state, verify_history=True))
        previous = state['native_base']
        expanded = extend(spec, references)
        require(expanded != spec, 'Источники уже есть в копии. Передайте обычный ответ.')
        spec = expanded
    filename = _filename(after)
    base = proposals.freeze(project, path, spec, filename=filename)['base']
    state['native_base'] = base
    if before is None:
        return
    current = hashes(proposals.inputs(path, base, filename=filename))
    change = {
        'previous': previous,
        'snapshot': base,
        'added': sorted(current.keys() - before.keys()),
        'removed': sorted(before.keys() - current.keys()),
        'changed': sorted(k for k in current.keys() & before.keys() if current[k] != before[k]),
    }
    if after is not None:
        change.update(after=after, references=list(references))
    state.setdefault('source_updates', []).append(change)
