"""Resume a portfolio under its pinned inputs after browser assignments change."""
from pathlib import Path


def _stable_task(task):
    value = {key: field for key, field in task.items() if key != 'browser_checks'}
    # task_context adds this runtime reservation. The active candidate
    # still uses the current reservations when it acquires its resources.
    resources = [name for name in value.pop('resources', []) if name != 'sdd-browser']
    if resources:
        value['resources'] = resources
    return value


def _progress(root, scope, inputs, fingerprint):
    from controller import Blocked, read
    records = []
    for model in inputs['models']:
        path = root / scope / fingerprint(model)[:16] / 'candidate.json'
        if path.is_symlink() or path.parent.is_symlink():
            raise Blocked('Unsafe saved execution candidate path')
        if path.is_file():
            value = read(path)
            if (value.get('scope'), value.get('model'), value.get('task', inputs['task']['id']),
                    value.get('origin_workspace', inputs['workspace'])) != (
                    scope, model, inputs['task']['id'], inputs['workspace']):
                raise Blocked('Saved execution portfolio belongs to different inputs')
            records.append(value)
    # Rank intact portfolios by the work recorded by their controller. Actual
    # workspace, check and review receipts are audited by normal resume.
    return (
        sum(value.get('status') == 'accepted' for value in records),
        sum(value.get('stage') in ('review', 'adjudicate', 'accepted') and bool(value.get('checks'))
            for value in records),
        sum(step.get('status') == 'completed' and bool((step.get('report') or {}).get('ok'))
            for value in records for step in value.get('check_progress', {}).get('steps', [])),
        sum(value.get('attempts', 0) for value in records),
    )


def select_scope(runner, inputs, fingerprint):
    from browser_workflow import historical_task_contexts
    from controller import Blocked, read, save

    task = inputs['task']
    pinned = _stable_task(task)
    stable = fingerprint({**inputs, 'task': pinned})
    cycles = Path(runner.root) / 'execution-cycles'
    bindings = Path(runner.root) / 'execution-portfolios'
    receipt = bindings / (stable + '.json')
    if cycles.is_symlink() or bindings.is_symlink() or receipt.is_symlink():
        raise Blocked('Unsafe execution portfolio path')

    def legacy_scope(saved_task):
        return fingerprint({**inputs, 'task': saved_task})

    if receipt.is_file():
        value = read(receipt)
        saved_task = value.get('task')
        if (not isinstance(saved_task, dict) or _stable_task(saved_task) != pinned
                or value.get('scope') != legacy_scope(saved_task)):
            raise Blocked('Saved execution portfolio binding changed')
        scope = value['scope']
        if (cycles / scope).is_symlink() or not (cycles / scope).is_dir():
            raise Blocked('Bound execution portfolio is unavailable')
        return scope

    choices = {legacy_scope(task): task, stable: pinned}
    for old_task in historical_task_contexts(runner.root, task):
        if _stable_task(old_task) == pinned:
            choices.setdefault(legacy_scope(old_task), old_task)
    existing = [scope for scope in choices if (cycles / scope).is_dir()]
    if any((cycles / scope).is_symlink() for scope in choices):
        raise Blocked('Unsafe saved execution portfolio')
    # Equivalent folders must not bypass a preserved safety gate.
    gated = [scope for scope in existing
             if (cycles / scope / 'fatal.json').is_file() or (cycles / scope / 'fatal.json').is_symlink()]
    if len(gated) > 1:
        raise Blocked('Conflicting safety gates in equivalent execution portfolios')
    if gated:
        scope = gated[0]
    elif len(existing) > 1:
        scope = max(existing, key=lambda name: _progress(cycles, name, inputs, fingerprint))
    else:
        scope = existing[0] if existing else stable
    (cycles / scope).mkdir(parents=True, exist_ok=True)
    save(receipt, {'scope': scope, 'task': choices[scope]})
    if existing and scope != legacy_scope(task):
        runner.progress(task['id'] + ': найден прежний цикл. Проверяю сохранённые результаты')
    return scope
