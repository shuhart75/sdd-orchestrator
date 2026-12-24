"""Run only what a model requests, with a shared deadline and independent review."""

import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from pathlib import Path

from bootstrap import app_root, find_cli
from controller import read, save
from managed_reads import checked, reserve
from platform_support import launch_process
from read_advice import NAME, hints, profile_key
from transport import run_session

from . import native_edit as editor
from . import findings, proposals, revisions, rule_review, sources, tool_guard
from . import review_batches as batches
from .execution import execution
from .native import archive_path
from .observations import MODEL
from .protocol import (
    author_requested,
    decision,
    fingerprint,
    legacy,
    make_prompt,
    observe,
    render_prompt,
    require,
)
from .store import (
    attempts,
    checkpoint,
    folder,
    load,
    lock,
    phase,
    remaining,
    snapshot,
    verify,
)


def node(parent, task, role='control'):
    return {
        'parent': parent,
        'task': task,
        'role': role,
        'history': [],
        'waiting': [],
        'final': None,
        'candidate': None,
    }


def enqueue(nodes, index, tasks, role):
    for task in tasks:
        nodes[index]['waiting'].append(len(nodes))
        nodes.append(node(index, task, role))


def queue(project, path, req, state):
    state['generation'] += 1
    generation = state['generation']
    state.update(status='queued', started=False)
    checkpoint(path, state, 'queued', generation=generation)
    argv = [
        sys.executable,
        str(Path(__file__).resolve().parents[1] / 'sdd'),
        'v2',
        '_worker',
        req['key'],
        state['binding'],
        str(generation),
    ]
    try:
        with checked(path / f'owner-{generation}.log').open('xb') as log:
            launch_process(argv, cwd=project, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    except OSError:
        state['status'] = 'interrupted'
        checkpoint(path, state, 'launch_failed')
        raise


def _limits(jobs, budget, turns, wait_ready):
    require(
        all(type(v) is int for v in (jobs, budget, turns, wait_ready))
        and 1 <= jobs <= 3
        and 1 <= budget <= 86400
        and 1 <= turns <= 1000
        and 0 <= wait_ready <= 60,
        'Проверьте jobs, budget, turns и wait_ready.',
    )


def _edit_options(spec, choices, guarded, review_batches):
    require(type(guarded) is bool and type(review_batches) is bool)
    if review_batches:
        spec.update(review_batches=True, batch_bytes=batches.INLINE_BYTES)
    if guarded or review_batches:
        require(
            'native_edit' in spec and not spec.get('allow_agent'),
            'Для --review-batches или --guarded-tools укажите --native-edit без --allow-agent.',
        )
        spec['guarded_tools'] = guarded
    if choices is None:
        return
    require('native_edit' in spec, 'Выбор моделей доступен для --native-edit.')
    require(isinstance(choices, (list, tuple)) and choices, 'Укажите модель для роли.')
    selected = {}
    for pair in choices:
        require(isinstance(pair, str))
        role, _, model = pair.partition('=')
        require(
            (role in ('control', 'edit', 'review', 'preflight') or role == 'inspect' and review_batches)
            and role not in selected and MODEL.fullmatch(model),
            'Укажите по одной модели для каждой выбранной роли в формате РОЛЬ=МОДЕЛЬ.',
        )
        selected[role] = model
    spec['role_models'] = selected


def start(
    project,
    key,
    *,
    goal=None,
    criteria=None,
    read_tasks=None,
    native=False,
    native_edit=None,
    role_model=None,
    guarded_tools=False,
    review_batches=False,
    from_proposal=None,
    analysis_from=None,
    allow_agent=False,
    propose=None,
    references=(),
    references_from=None,
    preflight=None,
    restrictions=None,
    facts=None,
    source=None,
    label=None,
    jobs=3,
    budget=5400,
    turns=64,
    review=None,
    profile='default',
    advice=(),
    wait_ready=0,
):
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Вложенный запуск запрещён.')
    _limits(jobs, budget, turns, wait_ready)
    require(
        isinstance(profile, str)
        and isinstance(advice, (list, tuple))
        and all(isinstance(t, str) and NAME.fullmatch(t) for t in advice)
    )
    profile_key(profile)
    require(type(native) is bool and type(allow_agent) is bool)
    seed = None
    require(
        from_proposal is None or native_edit is not None,
        'Укажите --native-edit для копии.',
    )
    if native_edit is not None:
        require(
            not native,
            'Укажите один режим, --native для чтения или --native-edit для правок.',
        )
        native_edit = editor.targets(native_edit)
        native = True
    require(
        references_from is None or native,
        'Для списка источников выберите --native или --native-edit.',
    )
    if native:
        require(
            source is None and propose is None and read_tasks is None and turns >= 2,
            'Штатный режим требует нового поручения без --read и --propose и ходов на ревью.',
        )
        references, origin = revisions.reference_list(project, key, references, references_from)
    require(
        not references or propose is not None or native,
        'Для источников укажите файлы предложений.',
    )
    require(
        not allow_agent or (native and (references or native_edit)),
        'Временное разрешение Agent требует копии в режиме --native или --native-edit.',
    )
    require(
        propose is None or source is None,
        'Перенос старой группы не меняет её полномочий.',
    )
    path = folder(project, key)
    if source is not None:
        require(
            goal is criteria is review is read_tasks is preflight is restrictions is facts is None
            and isinstance(source, str)
            and isinstance(label, str)
        )
        spec = legacy(project, source, label)
    else:
        require(
            label is None
            and isinstance(criteria, (tuple, list))
            and criteria
            and all(
                isinstance(t, str) and t.strip() for t in [goal, *criteria, review or 'default']
            )
            and (review is None or isinstance(review, str) and review.strip()),
            'Нужны цель и критерии.',
        )
        spec = {'goal': goal, 'criteria': list(criteria), 'review': review}
        if native:
            spec['native'] = True
            if origin:
                spec['references_from'] = origin
            if native_edit:
                seed = revisions.select_editor(spec, project, key, native_edit, references, from_proposal)
                require(
                    turns >= 3 + int(preflight is not None),
                    'Оставьте ходы для ведущего, редактора и независимой проверки.',
                )
            elif references:
                spec['native_inputs'] = proposals.read_selection(references)
            if allow_agent:
                spec['allow_agent'] = True
        for name, entries in (('restrictions', restrictions), ('facts', facts)):
            if entries is not None:
                require(
                    isinstance(entries, (list, tuple))
                    and entries
                    and all(isinstance(t, str) and t.strip() for t in entries)
                    and sum(map(len, entries)) <= 4000,
                    'Укажите непустые строки общим объёмом до 4000 символов на список.',
                )
                spec[name] = list(entries)
        if preflight is not None:
            require(
                isinstance(preflight, str) and preflight.strip() and turns >= 3,
                'Нужно условие предварительной проверки и ходы для сводки и ревью.',
            )
            spec['preflight'] = preflight
        if read_tasks is not None:
            require(
                isinstance(read_tasks, (tuple, list))
                and 0 < len(read_tasks) <= turns - 2 - int(preflight is not None)
                and all(isinstance(task, str) and task.strip() for task in read_tasks),
                'Проверьте задания на чтение и оставьте ходы на сводку и ревью.',
            )
            spec['read_tasks'] = list(read_tasks)
        if propose is not None:
            spec['proposal'] = proposals.selection(propose, references)
            require(
                turns >= 4 + int(preflight is not None) + len(read_tasks or ()),
                'Оставьте ходы на план, исполнителя, сводку и ревью.',
            )
    req = dict(
        schema=1,
        key=key,
        project=str(project),
        jobs=jobs,
        budget=budget,
        turns=turns,
        profile=profile,
        topics=list(advice),
        **spec,
    )
    if analysis_from is not None:
        revisions.select_analysis(req, project, key, analysis_from)
    _edit_options(req, role_model, guarded_tools, review_batches)
    return _launch(project, path, req, wait_ready, seed=seed)


def revise(
    project,
    key,
    *,
    source,
    feedback,
    jobs=3,
    budget=5400,
    turns=64,
    wait_ready=0,
    allow_agent=False,
    references=(),
    references_from=None,
    native_edit=None,
    analysis_from=None,
    role_model=None,
    guarded_tools=False,
    review_batches=False,
):
    require(isinstance(source, str), 'Укажите ключ исходной группы.')
    return _follow_up(
        project,
        key,
        source,
        feedback,
        jobs,
        budget,
        turns,
        wait_ready,
        allow_agent,
        references,
        references_from,
        native_edit,
        analysis_from,
        role_model,
        guarded_tools,
        review_batches,
    )


def combine(project, key, *, sources, feedback, jobs=3, budget=5400, turns=64, wait_ready=0):
    require(
        isinstance(sources, (list, tuple)) and len(sources) >= 2,
        'Нужны как минимум две проверенные группы с предложениями.',
    )
    return _follow_up(project, key, list(sources), feedback, jobs, budget, turns, wait_ready)


def _follow_up(
    project,
    key,
    source,
    feedback,
    jobs,
    budget,
    turns,
    wait_ready,
    allow_agent=False,
    references=(),
    references_from=None,
    native_edit=None,
    analysis_from=None,
    role_model=None,
    guarded_tools=False,
    review_batches=False,
):
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Вложенный запуск запрещён.')
    keys = source if isinstance(source, list) else [source]
    for name in keys:
        folder(project, name)
    require(len(set(keys)) == len(keys), 'Укажите разные исходные группы.')
    require(key not in keys, 'Укажите новый ключ.')
    require(
        isinstance(feedback, str) and feedback.strip() and len(feedback) <= 16000,
        'Нужны замечания к результату объёмом до 16000 символов.',
    )
    _limits(jobs, budget, turns, wait_ready)
    require(turns >= 2, 'Оставьте ходы для ответа и ревью.')
    req = {
        'schema': 1,
        'key': key,
        'project': str(project),
        'jobs': jobs,
        'budget': budget,
        'turns': turns,
    }
    require(type(allow_agent) is bool)
    if native_edit is not None:
        req['native_edit'] = editor.targets(native_edit)
    if analysis_from is not None:
        revisions.select_analysis(req, project, key, analysis_from)
    if allow_agent:
        req['allow_agent'] = True
    _edit_options(req, role_model, guarded_tools, review_batches)
    if references or references_from is not None:
        extra, origin = revisions.reference_list(project, key, references, references_from)
        req['extra_references'] = extra
        if origin:
            req['references_from'] = origin
    return _launch(project, folder(project, key), req, wait_ready, source, feedback)


def _launch(project, path, req, wait_ready, source=None, feedback=None, *, seed=None):
    key = req['key']
    # Derived context never changes the external identity of a saved command.
    basis = req.pop('evidence_basis', {})
    spec = dict(req)
    if source is not None:
        spec.update(source=source, feedback=feedback)
    identity = fingerprint(spec)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock(path):
        request = checked(path / 'request.json')
        if request.exists():
            saved, _ = load(path)
            # Replaying the original CLI command must still identify an old
            # batch group whose guard used to be implicit. Do not rewrite it.
            if saved['schema'] < 4 and saved.get('review_batches') and req.get('review_batches'):
                req['guarded_tools'] = True
                identity = fingerprint(dict(spec, guarded_tools=True))
            if 'revision_request' in saved:
                same = source is not None and saved['revision_request'] == identity
            else:
                same = (
                    source is None
                    and {k: v for k, v in saved.items() if k not in ('started', 'advice', 'evidence_basis')}
                    == dict(req, schema=saved['schema'])
                )
            require(same, 'Ключ занят другим поручением.')
        else:
            require(find_cli(), 'GigaCode CLI не найден.')
            plan = None
            if source is not None:
                plan = revisions.prepare(path, req, source, feedback)
                req['revision_request'] = identity
                minimum = (3 if 'native_edit' in req else 4 if plan else 2) + int(
                    'preflight' in req
                )
                require(req['turns'] >= minimum, 'Оставьте ходы на доработку и ревью.')
            if req.get('review_batches'):
                # Pin the protocol on first creation only. Older owners must fail closed.
                req['schema'] = rule_review.SCHEMA
                if basis:
                    req.setdefault('evidence_basis', {}).update(basis)
                minimum = 4 + int('preflight' in req)
                require(
                    min(req['turns'], req['budget']) >= minimum,
                    f'Для проверки по частям нужно хотя бы {minimum} ходов и столько же секунд.',
                )
            require(
                'preflight' not in req.get('role_models', {}) or 'preflight' in req,
                'Модель preflight требует предварительной проверки.',
            )
            req.update(
                started=time.time(),
                advice=hints(app_root(), req['profile'], ['session', 'shell', *req['topics']]),
            )
            root = node(None, req['goal'])
            state = {
                'binding': fingerprint(req),
                'generation': 0,
                'count': 0,
                'events': [],
                'receipts': {},
                'nodes': [root],
                'active': [],
                'messages': [],
                'commands': [],
                'sent': 0,
                'pause': False,
            }
            if 'proposal' in req:
                state['proposal'] = plan or proposals.freeze(project, path, req['proposal'])
                if 'seed_proposal' in req:
                    revisions.seed(path, req, state['proposal'], seed)
            if 'native_inputs' in req:
                sources.freeze(project, path, req, state)
            if 'preflight' in req:
                root['role'] = 'preflight'
            else:
                enqueue(state['nodes'], 0, req.get('read_tasks', []), 'read')
            if 'seed' in req:
                item = dict(req['seed'], id=0, node=0, role='control')
                state['receipts']['0'] = item
                root['history'].append(0)
                if item['action'] == 'DRAFT':
                    root.update(role='review', candidate=0)
            save(request, req)
            queue(project, path, req, state)
    until = time.monotonic() + wait_ready
    while True:
        info = snapshot(project, key, after=None)
        if info['phase'] != 'preparing' or time.monotonic() >= until:
            return info
        time.sleep(0.25)


def send(project, key, action, after, text=None, priority=False, references=()):
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Недоступно из дочерней сессии.')
    require(
        action in ('pause', 'resume', 'message', 'cancel', 'answer')
        and type(after) is int
        and after > 0
    )
    require(type(priority) is bool and (not priority or action == 'message'))
    if action in ('message', 'answer'):
        require(isinstance(text, str) and text.strip() and len(text) <= 16000)
    else:
        require(text is None)
    cmd = {'action': action, 'after': after, 'text': text, 'priority': priority}
    if references:
        require(action == 'answer', 'Дополнительные источники доступны только при ответе.')
        cmd['references'] = proposals.read_selection(references)['references']
    path = folder(project, key)
    with lock(path):
        req, state = load(path)
        status = phase(path, req, state)
        if cmd in state['commands']:
            return {'key': key, 'status': status, 'duplicate': True}
        require(after == len(state['events']), 'Обновите last_seq перед отправкой.')
        allowed = {
            'answer': ('question',),
            'message': ('running', 'queued', 'paused'),
            'pause': ('running', 'queued'),
            'resume': ('paused', 'interrupted'),
            'cancel': ('running', 'queued', 'question', 'paused', 'interrupted'),
        }
        require(
            status in allowed[action] and not (path / 'cancel').exists(),
            'Проверьте состояние группы.',
        )
        state['commands'].append(cmd)
        if action == 'cancel':
            checked(path / 'cancel').touch(exist_ok=False)
            state['status'] = 'cancelled' if status != 'running' else 'cancelling'
        elif action == 'pause':
            state['pause'] = True
        elif action in ('answer', 'message'):
            state['messages'].append(cmd)
        if action in ('resume', 'answer'):
            require(remaining(req) > 0, 'Срок группы истёк.')
            if rule_review.tracks_findings(req) and status == 'interrupted':
                for entry in state['active']:
                    if entry['role'] == 'edit':
                        editor.reconcile(path, req, state, entry)
            if references:
                require('native_inputs' in req, 'Нужна группа --native с копией источников.')
                root = state['nodes'][0]
                require(
                    req['turns'] - state['count'] >= 2 + int('preflight' in req),
                    'Недостаточно ходов для нового снимка и его независимой проверки.',
                )
                sources.freeze(project, path, req, state, after=after, references=references)
                if 'preflight' in req:
                    state.pop('preflight_id', None)
                    root['role'] = 'preflight'
            state.update(pause=False, active=[])
            queue(project, path, req, state)
        else:
            checkpoint(path, state, action)
        return {
            'key': key,
            'status': state['status'],
            'last_seq': len(state['events']),
            'duplicate': False,
        }


class Stop:
    def __init__(self, path, req):
        self.path = path / 'cancel'
        self.deadline = time.monotonic() + remaining(req)

    def left(self):
        return max(0, self.deadline - time.monotonic())

    @property
    def reason(self):
        return 'cancelled' if self.path.exists() else 'budget' if self.left() <= 0 else None

    def is_set(self):
        return self.reason is not None


def execute(project, path, entry, prompt, stop, files=None):
    slots = checked(app_root() / 'delegations')
    slots.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = attempts(path, entry['id'])
    with reserve(slots, stop, stop.left()) as acquired:
        if not acquired or stop.is_set():
            return {'text': '', 'complete': False, 'errors': ['not_started'],
                    'stop_reason': stop.reason or 'not_started'}
        directory = proposals.workspace(path, files) if files is not None else nullcontext(project)
        guarded = entry.get('guarded_tools', False)
        check_field = tool_guard.result_field(entry)
        scratch_dir = tempfile.TemporaryDirectory(dir=path) if guarded else nullcontext()
        with directory as cwd, scratch_dir as scratch:
            copy_root = cwd.resolve() if files is not None else None
            native = bool(prompt[1].get('native'))
            editing = native and entry['role'] == 'edit'
            if editing or check_field:
                require(native and copy_root is not None and entry['node'] == 0)
                names = prompt[1]['boundaries']['copy_edit_targets'] if editing else []
                settings = editor.configure(copy_root, names, guarded=check_field is not None)
            if prompt[1]['boundaries'].get('temporary_agent') and entry['role'] == 'control':
                require(native and copy_root is not None)
                # Never edit existing settings. The whole private copy expires with this turn.
                settings = copy_root / '.gigacode'
                settings.mkdir(mode=0o700)
                save(settings / 'settings.json', {'permissions': {'allow': ['Agent']}})
            cli = [find_cli()]
            env = {**os.environ, 'SDD_LEAD_CHILD': '1', 'PWD': str(cwd)}
            if guarded:
                env['TMPDIR'] = scratch
                try:
                    cli = tool_guard.prepare(cli[0], copy_root, names, project, log,
                                             Path(scratch), stop.left())
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                    return {
                        'text': '', 'complete': False, 'errors': [error],
                        'tool_guard': 'unavailable', 'stop_reason': 'guard',
                    }
                if stop.is_set():
                    return {'text': '', 'complete': False, 'errors': ['not_started'],
                            'stop_reason': stop.reason, 'tool_guard': 'passed'}
            model = entry.get('model_requested')
            if model:
                cli.extend(['--model', model])
            timeout = stop.left() - entry.get('reserve_s', 0)
            if 'reserve_s' in entry and timeout <= 0:
                return {'text': '', 'complete': False, 'errors': ['not_started'],
                        'stop_reason': 'budget', **({'tool_guard': 'passed'} if guarded else {})}
            started_at = time.time()
            started = time.monotonic()
            reply = run_session(
                cli,
                cwd,
                render_prompt(prompt, copy_root, files),
                log,
                approval_mode='default' if editing else 'plan',
                measure_process=True,
                env=env,
                timeout_seconds=max(0.001, timeout),
                stop_event=stop,
            )
            elapsed = time.monotonic() - started
            proposal = prompt[1].get('proposal', {})
            full = proposal.get('full_diff_file')
            delta = proposal.get('since_review', {}).get('diff_file')
            evidence = observe(
                log,
                reply,
                entry.get('summary_file'),
                copy_root=copy_root,
                files=files,
                diff_file=full or delta,
                native=native,
                editor=editing,
                requested_model=model,
            )
            evidence.update(started_at=started_at, elapsed_s=round(elapsed, 3))
            if check_field:
                issue = tool_guard.violation(evidence, editing)
                if not editing and not guarded:
                    prefs = editor.settings_status(copy_root, *settings)
                    if prefs not in ('unchanged', 'reformatted'):
                        issue = issue or 'Изменились временные разрешения GigaCode.'
                evidence[check_field] = 'rejected' if issue else 'passed'
                if issue:
                    evidence['errors'].append(issue)
            if proposal:
                evidence['diff_chars'] = len(proposal['diff'])
                evidence['full_diff_chars'] = len(files[full] if full else proposal['diff'])
                if full or delta:
                    evidence['diff_attachment'] = 'full' if full else 'delta'
                if 'brief_file' in entry:
                    evidence['brief_delivery'] = (
                        'file' if entry['brief_file'] in evidence.get('read_returns', {})
                        else 'unobserved'
                    )
            if editing:
                editor.capture(copy_root, files, names, settings, evidence,
                               reconcile=entry.get('check_effect', False))
            elif files is not None and not proposals.unchanged(cwd, files, native=native):
                evidence['complete'] = False
                evidence['errors'].append('Изменение рабочей копии вне протокола предложений.')
    if 'process_interval_ns' in reply:
        evidence['live_ns'] = list(reply['process_interval_ns'])
    return evidence


def finish(state, index, item):
    current = state['nodes'][index]
    current['final'] = item['id']
    parent = current['parent']
    if parent is None:
        if item['action'] == 'APPROVE':
            state['status'] = 'reviewed'
        elif item['action'] == 'ASK':
            state['status'] = 'question'
            state['question'] = item['text']
            current.update(
                final=None,
                role='preflight' if item['role'] == 'preflight' else 'control',
            )
        else:
            state['status'] = 'blocked'
    else:
        manager = state['nodes'][parent]
        manager['waiting'].remove(index)
        if item['action'] == 'APPROVE':
            manager['history'].append(current['candidate'])
        manager['history'].append(item['id'])


def receive(req, state, entry, facts, path=None):
    """Deliver usable text and incident evidence independently of the requested operation."""
    index, ident, role = entry['node'], entry['id'], entry['role']
    current = state['nodes'][index]
    item = dict(facts, **entry, task=current['task'])
    updates = item.pop('_updates', None)
    writing = 'native_edit' in req
    tracking = rule_review.tracks_findings(req)
    if tracking and (
        entry['generation'] != state['generation'] or ident != state['count']
        or str(ident) in state['receipts'] or current['final'] is not None
        or role != current['role'] or entry['cursor'] != len(state['messages'])
        or role in ('inspect', 'review') and entry['target'] != current['candidate']
    ):
        # A late failure must not block the current round or replace a newer verdict.
        item.update(action=None, superseded=True)
        if str(ident) in state['receipts']:
            state.setdefault('late_results', []).append({
                k: item.get(k) for k in ('id', 'generation', 'role', 'target', 'text', 'stop_reason')
            })
        else:
            state['receipts'][str(ident)] = item
            current['history'].append(ident)
        return item
    requested = req.get('role_models', {}).get(role)
    if (req.get('guarded_tools') or req.get('review_batches')) and not tool_guard.confirmed(req, item):
        reason = 'guard' if req.get('guarded_tools') else 'tool_check'
        item.update(complete=False, stop_reason=item.get('stop_reason') or reason,
                    recovery='Не подтверждены ограничения инструментов. Сверьте отчёт.')
        state['status'] = 'blocked'
    elif requested and (item.get('model_identity') != 'exact' or item.get('model') != requested):
        reason = 'Клиент не подтвердил выбранную модель для этой роли.'
        item.update(complete=False, recovery=reason, stop_reason=item.get('stop_reason') or 'model')
        item.setdefault('errors', []).append(reason)
        state['status'] = 'blocked'
    if item.get('session') and (
        item['session'] in req.get('previous', {}).get('sessions', [])
        or item['session'] in req.get('seed_sessions', [])
        or any(r.get('session') == item['session'] for r in state['receipts'].values())
    ):
        item.update(complete=False, reused=True)
    if req.get('native') and role in ('control', 'edit'):
        # Free text never selects paths, authorizes writes or approves work.
        action = 'BRIEF' if writing and role == 'control' else 'DRAFT'
        if not item['complete']:
            action = None
        body = item['text']
    else:
        action, body = decision(role, item['text']) if item['complete'] else (None, item['text'])
        if role == 'review' and item['complete'] and action is None:
            item['stop_reason'] = 'no_verdict'
    if entry['cursor'] != len(state['messages']):
        action = None
        item['superseded'] = True
    rules = rule_review.enabled(req)
    if (tracking and action == 'DRAFT'
            and not editor.verified_effect(item, req['native_edit'], updates)):
        item.update(complete=False, rejected_copy=True, recovery='Нет сверки результата записи.')
        action = None
    if tracking and item.get('finding_ids'):
        item['finding_delivery'] = findings.delivery(item)
        if (item['finding_delivery'] == 'unobserved'
                and action in ('BRIEF', 'DRAFT', 'APPROVE', 'REVISE')):
            item.update(stop_reason='undelivered', recovery='Не подтверждена передача замечаний.')
            batches.stop(state, item, 'undelivered')
            action = None
    missing = batches.missing_files(item)
    if missing and (action in ('INSPECTED', 'APPROVE') or rules and action == 'REVISE'
                    or tracking and action in ('BRIEF', 'DRAFT')):
        item.update(missing_files=missing, stop_reason='undelivered',
                    recovery='Не подтверждена доставка обязательных материалов этой проверки.')
        action = None
        if tracking and role in ('control', 'edit'):
            batches.stop(state, item, 'undelivered')
    current.pop('fetch', None)
    if entry.get('summary_in_prompt'):
        item['summary_delivery'] = 'prompt'
    if entry.get('brief_in_prompt'):
        item['brief_delivery'] = 'prompt'
    summary_missing = item.get('summary_delivery') == 'unobserved' or (
        rules and item.get('summary_delivery') not in ('file', 'prompt')
    )
    brief_missing = rules and item.get('brief_delivery') not in ('file', 'prompt')
    if action == 'APPROVE' and (summary_missing or brief_missing):
        # Preserve the independent assessment. Deliver the draft directly once if
        # the CLI provided no evidence of delivery, regardless of the reason.
        current['fetch'] = [entry['target'], 0]
        if summary_missing:
            item.update(undelivered_summary=True, recovery='Нужна передача сводки проверяющему.')
        if brief_missing:
            item.update(undelivered_brief=True, recovery='Нужна передача пояснений проверяющему.')
        action = None
    if rules and action in ('INSPECTED', 'APPROVE', 'REVISE'):
        try:
            batches.record(req, state, item, action, body)
        except ValueError as exc:
            item.update(stop_reason='invalid_coverage', recovery=str(exc))
            batches.stop(state, item, 'invalid_coverage', detail=str(exc))
            action = None
    if action in ('READ', 'DELEGATE', 'EDIT'):
        tasks = [line.strip() for line in body.splitlines() if line.strip()]
        try:
            shared = None
            count = len(tasks)
            if action == 'EDIT':
                require(
                    'proposal' in req and index == 0,
                    'Предложения недоступны этому контролёру.',
                )
                shared, assigned = proposals.assignments(req['proposal'], tasks)
                count = len(assigned)
            require(
                count + 2 <= req['turns'] - state['count'],
                'Список больше остатка сессий. Сократи его и оставь ходы на сводку и ревью.',
            )
            if shared:
                item['shared'] = shared
        except ValueError as error:
            action = None
            item['recovery'] = str(error)
    if action == 'REVISE' and index == 0 and 'proposal' in state:
        item['review_versions'] = dict(state['proposal']['versions'])
    if role == 'edit' and action and not writing:
        try:
            proposals.record(path, req, state, item, action, body)
        except ValueError as error:
            action = None
            item['recovery'] = str(error)
    if 'proposal' in state and not writing and index == 0 and action == 'DRAFT':
        plan = state['proposal']
        if plan['pending'] or not plan['versions']:
            action = None
            item['recovery'] = (
                'Передай SDD EDIT. Нужны решения исполнителей по незакрытым заданиям.'
            )
    if action == 'FETCH':
        fields = body.split()
        if (
            index == 0
            and len(fields) == 3
            and fields[0] == 'prior'
            and all(s.isdecimal() and len(s) <= 12 for s in fields[1:])
        ):
            number, offset = map(int, fields[1:])
            prior = req.get('previous', {}).get('index', [])
            if 1 <= number <= len(prior) and offset < prior[number - 1]['length']:
                current['fetch'] = ['prior', number, offset]
        elif len(fields) == 2 and all(s.isdecimal() and len(s) < 12 for s in fields):
            number, offset = map(int, fields)
            if number in current['history'] and offset < len(
                state['receipts'][str(number)]['text']
            ):
                current['fetch'] = [number, offset]
        if not current.get('fetch'):
            action = None
    if action is None and role != 'read' and not item.get('recovery'):
        item['recovery'] = (
            'Проверь результат и продолжи с сохранённых данных в пределах исходных прав.'
        )
    item.update(action=action, text=body if action else item['text'])
    state['receipts'][str(ident)] = item
    current['history'].append(ident)
    if writing and role == 'edit' and action == 'DRAFT':
        require(isinstance(updates, dict))
        editor.record(path, req, state, item, updates)
        if req.get('review_batches'):
            item['review_plan'] = batches.rebuild(path, req, state)
    if writing and item.get('rejected_copy'):
        if tracking:
            batches.stop(state, item, 'rejected_copy')
        else:
            state['status'] = 'blocked'
    elif req.get('review_batches') and not item.get('superseded') and (
        item.get('stop_reason') == 'budget' or item.get('timed_out')
    ):
        batches.stop(state, item, 'budget_exhausted')
    elif (req.get('review_batches') and role not in ('inspect', 'review')
          and item.get('stop_reason') == 'context-limit' and not item.get('superseded')):
        # Only read-only checks have a smaller retry. Never replay an editor on this signal.
        batches.stop(state, item, 'context-limit')
    elif tracking and role == 'edit' and not action and state['status'] == 'running':
        batches.stop(state, item, item.get('stop_reason') or 'unconfirmed_edit')
    elif req.get('review_batches') and role in ('inspect', 'review') and action is None:
        # A failed read-only call never invalidates the writer or completed portions.
        if item.get('superseded'):
            current['role'] = 'control'
        elif not state['pause']:
            reason = item.get('stop_reason')
            if state['status'] == 'blocked':
                if 'review_gap' not in state:
                    batches.stop(state, item, reason or 'blocked')
            elif reason == 'context-limit' and 'retry_of' not in entry and not item.get('reused'):
                item['recovery'] = 'Один повтор этой проверки с меньшим запросом в новой сессии.'
            elif (role == 'inspect' or reason in ('context-limit', 'undelivered')
                  or item.get('reused') or 'retry_of' in entry and not item['complete']):
                batches.stop(state, item, reason or 'incomplete_inspection')
    elif action == 'INSPECTED':
        if batches.all_inspected(req, state):
            current['role'] = 'review'
    elif action == 'BRIEF':
        current.update(role='edit', planner=ident)
    elif (role in ('read', 'edit') and not writing) or action in (
        'APPROVE',
        'ASK',
        'BLOCKED',
    ):
        finish(state, index, item)
    elif action == 'EDIT':
        plan = state['proposal']
        for name, task in assigned.items():
            if name not in plan['pending']:
                plan['pending'].append(name)
            enqueue(state['nodes'], index, [task], 'edit')
            # Even a queued sibling starts from the version seen by its planner.
            state['nodes'][-1].update(file=name, planner=ident, versions=dict(plan['versions']))
    elif role == 'preflight':
        if action == 'PROCEED':
            state['preflight_id'] = ident
            current['role'] = 'control'
            enqueue(state['nodes'], index, req.get('read_tasks', []), 'read')
    elif action == 'DRAFT':
        current.update(candidate=ident, role='inspect' if req.get('review_batches') else 'review')
    elif action in ('READ', 'DELEGATE'):
        enqueue(state['nodes'], index, tasks, 'read' if action == 'READ' else 'control')
    elif req.get('native') and role == 'review' and action is None:
        # A missing review decision does not invalidate the controller's work.
        # dispatch handles new user messages before the next review.
        current['role'] = 'review'
    elif action != 'FETCH' and not item.get('undelivered_summary'):
        current['role'] = 'control'
    return item


def _native_answers(path, history, files):
    """Let the next session consult previous public answers without a new CLI call."""
    previous = next(
        (
            item
            for item in reversed(history)
            if item['role'] == 'control' and not item.get('reused')
        ),
        None,
    )
    answers = []
    if not previous:
        return answers
    for child in previous.get('native', {}).get('children', []):
        if child.get('answer_chars') and child.get('archive'):
            turn, number = previous['id'], child['number']
            saved = read(archive_path(attempts(path, turn), number))
            name = proposals.attachment(files, f'answer-{turn}-{number}', saved['answer'])
            answers.append({'id': turn, 'child': number, 'file': name})
    return answers


def dispatch(path, req, state):
    req = sources.context(req, state)
    prompts = {}
    prior = execution(req, state)
    busy = {entry['node'] for entry in state['active']}
    capacity = min(req['jobs'] - len(busy), req['turns'] - state['count'])
    for index, current in enumerate(state['nodes']):
        if len(prompts) >= capacity:
            break
        if index in busy or current['final'] is not None or current['waiting']:
            continue
        cursor = len(state['messages'])
        if index == 0 and state['sent'] != cursor and current['role'] != 'preflight':
            current['role'] = 'control'
            current.pop('fetch', None)
        history = [verify(path, state['receipts'][str(i)]) for i in current['history']]
        number = state['count'] + 1
        entry = {
            'node': index,
            'generation': state['generation'],
            'id': number,
            'role': current['role'],
            'cursor': cursor,
            'target': current['candidate'] if current['role'] in ('review', 'inspect') else None,
        }
        if req.get('review_batches') and not batches.schedule(req, state, entry, remaining(req)):
            break
        state['count'] = number
        model = req.get('role_models', {}).get(current['role'])
        if model:
            entry['model_requested'] = model
        if req.get('guarded_tools'):
            entry['guarded_tools'] = True
        elif req.get('review_batches'):
            entry['review_batches'] = True
        if rule_review.tracks_findings(req) and entry['role'] == 'edit':
            entry['check_effect'] = True
        preflight = None
        if 'preflight_id' in state:
            preflight = verify(path, state['receipts'][str(state['preflight_id'])])
        files = proposal = None
        if 'native_inputs' in req:
            files = sources.inputs(path, state)
            entry['revision'] = state['native_base']
            if current['role'] == 'review':
                require(state['receipts'][str(entry['target'])]['revision'] == entry['revision'])
        if 'proposal' in req:
            files, proposal = proposals.view(
                path, req, state, current.get('versions'), editor=current.get('file')
            )
            entry['revision'] = proposal['revision']
            if 'native_edit' in req and current['role'] in ('edit', 'review'):
                entry['planner'] = current['planner']
                planner = verify(path, state['receipts'][str(current['planner'])])
                if current['role'] == 'edit':
                    require(
                        planner['revision'] == entry['revision'] and planner['cursor'] == cursor
                    )
            elif current['role'] == 'edit':
                name = current['file']
                entry.update(
                    file=name,
                    planner=current['planner'],
                    input_sha256=proposals.sha(files[name]),
                )
                planner = verify(path, state['receipts'][str(current['planner'])])
                if planner.get('shared'):
                    proposal['shared'] = planner['shared']
            if index == 0 and (current['role'] in ('control', 'review') or 'native_edit' in req):
                previous = proposals.since_review(path, req, state, history, files, proposal)
                if req.get('review_batches'):
                    batches.attach(path, req, state, entry, previous, files, proposal)
            if 'analysis' in req and current['role'] not in ('preflight', 'inspect'):
                for field in ('answer', 'review'):
                    text = req['analysis'][field]
                    if current['role'] == 'review' or req.get('review_batches'):
                        proposal['analysis'][field + '_file'] = proposals.attachment(
                            files, 'analysis-' + field, text
                        )
                        if rule_review.tracks_findings(req):
                            entry['required_files'].append(proposal['analysis'][field + '_file'])
                    else:
                        proposal['analysis'][field] = text
            if current['role'] == 'review' and index == 0:
                draft = state['receipts'][str(current['candidate'])]
                require(draft['revision'] == entry['revision'])
                if 'native_edit' in req:
                    require(draft['planner'] == entry['planner'] and draft['role'] == 'edit')
                    if 'originals' not in proposal:
                        originals = proposals.originals(path, state)
                        proposal['originals'] = {
                            name: proposals.attachment(files, 'original', originals[name])
                            for name in (change['file'] for change in proposal['changes'])
                        }
                    brief = proposals.attachment(files, 'brief', planner['text'])
                    proposal['brief_file'] = brief
                    if author_requested(current):
                        entry['brief_in_prompt'] = True
                    else:
                        entry['brief_file'] = brief
                name = proposals.attachment(files, 'review', draft['text'])
                proposal['summary_file'] = name
                if author_requested(current):
                    entry['summary_in_prompt'] = True
                else:
                    entry['summary_file'] = name
        fetch = current.get('fetch', [])
        archived = revisions.archive(path, req)[fetch[1] - 1] if fetch[:1] == ['prior'] else None
        prompt = make_prompt(
            req,
            current,
            state['messages'],
            history,
            int(remaining(req)),
            req['turns'] - number,
            prior,
            preflight,
            proposal,
            archived,
            retry='retry_of' in entry,
        )
        if req.get('review_batches'):
            prompt = batches.compact(req, entry, files, prompt)
        elif 'native_inputs' in req or 'native_edit' in req:
            prompt[1]['saved_answers'] = _native_answers(path, history, files)
        prompts[number] = (prompt, files)
        state['active'].append(entry)
        if index == 0:
            state['sent'] = cursor
    return prompts


def worker(project, key, binding, generation):
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Вложенный запуск запрещён.')
    path = folder(project, key)
    with lock(path, name='owner.lock'):
        with lock(path):
            req, state = load(path)
            require(
                state['status'] == 'queued'
                and state['binding'] == binding
                and state['generation'] == generation,
                'Заявка уже исполнена или заменена.',
            )
            state['status'] = 'running'
            checkpoint(path, state, 'running')
        stop = Stop(path, req)
        with ThreadPoolExecutor(max_workers=req['jobs']) as pool:
            futures = {}
            while True:
                with lock(path):
                    req, state = load(path)
                    # Drain active sessions before stopping. Only newly available
                    # slots are filled, and each individual result is durable.
                    if not futures and state['status'] != 'running':
                        return
                    stopping = stop.is_set()
                    if not futures and (
                        stopping or state['pause'] or state['count'] >= req['turns']
                    ):
                        state['status'] = (
                            'cancelled'
                            if stop.path.exists()
                            else 'budget_exhausted'
                            if stopping
                            else 'paused'
                            if state['pause']
                            else 'turns_exhausted'
                        )
                        if req.get('review_batches') and state['status'] in (
                            'budget_exhausted', 'turns_exhausted'
                        ):
                            batches.stop(state, state['nodes'][0], state['status'])
                        checkpoint(path, state, state['status'])
                        return
                    prompts = {}
                    if state['status'] == 'running' and not stopping and not state['pause']:
                        prompts = dispatch(path, req, state)
                    if not prompts and not futures and state['status'] != 'running':
                        checkpoint(path, state, state['status'])
                        return
                    require(prompts or futures)
                    batch = [e for e in state['active'] if e['id'] in prompts]
                    if batch:
                        checkpoint(path, state, 'dispatched', tasks=batch)
                for entry in batch:
                    prompt, files = prompts[entry['id']]
                    extra = {} if files is None else {'files': files}
                    future = pool.submit(execute, project, path, entry, prompt, stop, **extra)
                    futures[future] = entry
                done, _ = wait(futures, return_when=FIRST_COMPLETED)
                for future in done:
                    entry = futures.pop(future)
                    try:
                        evidence = future.result()
                    except Exception as exc:  # noqa: BLE001 - keep successful siblings
                        evidence = {
                            'text': '',
                            'complete': False,
                            'errors': [type(exc).__name__],
                        }
                    with lock(path):
                        req, state = load(path)
                        state['active'].remove(entry)
                        stopping = stop.is_set()
                        save_edit = rule_review.tracks_findings(req) and entry['role'] == 'edit'
                        if stopping or (state['pause'] and entry['role'] != 'read' and not save_edit):
                            evidence['complete'] = False
                            if not evidence.get('stop_reason'):
                                evidence['stop_reason'] = stop.reason if stopping else 'paused'
                        item = receive(req, state, entry, evidence, path)
                        state['started'] |= bool(item.get('session'))
                        if stopping and not futures:
                            state['status'] = (
                                'cancelled' if stop.path.exists() else 'budget_exhausted'
                            )
                        if state['status'] == 'reviewed':
                            if 'native_base' in state:
                                sources.inputs(path, state, verify_history=True)
                            for saved in state['receipts'].values():
                                verify(path, saved)
                        checkpoint(
                            path,
                            state,
                            'received',
                            id=item['id'],
                            role=item['role'],
                            node=item['node'],
                            action=item['action'],
                            complete=item['complete'],
                            incident=bool(item.get('errors') or item.get('denials')),
                        )
                if not futures and not item['complete'] and not stop.is_set():
                    time.sleep(min(1, stop.left()))
