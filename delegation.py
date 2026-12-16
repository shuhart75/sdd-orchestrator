"""Project-scoped, detached GigaCode reads with a replayable Monitor feed."""
import argparse
from collections import Counter
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from bootstrap import app_root, find_cli
from controller import digest, read as read_json, save
import managed_reads
import headless
import goal_reads
import criteria_loop
import loop_recovery
import exec_reads
import read_discovery
from managed_reads import checked
from platform_support import FileLock, launch_process
import read_advice
from read_advice import NAME
import read_contract
from transport import parse_events, run_session


DIRECTIVE = (
    "Выполни одно независимое поручение в режиме чтения. Соблюдай правила проекта. "
    "Не изменяй файлы и внешнее состояние, не делегируй дальше и не меняй разрешения. "
    "Ответь по фактам, укажи источники и непроверенные условия. Если выполнение "
    "невозможно, объясни причину. Задание руководителя:\n"
)


def read(path):
    # A Windows reader can briefly lose access while the owner replaces state.json.
    # Never substitute empty state, retry a JSON error or reissue the underlying job.
    if path.name != 'state.json':
        return read_json(path)
    for delay in (.01, .02, .04, .08, None):
        try:
            return read_json(path)
        except (PermissionError, FileNotFoundError):
            if delay is None:
                raise
            time.sleep(delay)


def emit(data):
    # One line per event, also when stdout is a pipe to Monitor on Windows.
    print(json.dumps(data, ensure_ascii=False, separators=(',', ':')), flush=True)


def report_for(folder, project, key, *, brief=False):
    started_at_ms = time.time_ns() // 1_000_000
    started = time.monotonic()
    request, state = load_run(folder, project, key)
    if request['version'] not in (2, 3, 4, 5):
        raise ValueError('Отчёт доступен для поручений delegate plan, delegate goal и delegate loop.')
    state = snapshot(folder, project, key)
    loaded = time.monotonic()
    task = managed_task(project, folder, request, state)
    if not brief:
        return task.report()
    brief_report = dict(key=key, status=state['status'], reason=state.get('reason'),
                        stage=state.get('stage'), last_seq=len(state['events']),
                        task_counts=dict(Counter(task.progress().values())),
                        problems=task.problems, questions=getattr(task, 'questions', []),
                        review_passed=task.reviewed())
    if state.get('reason') and state['events']:
        event = state['events'][-1]
        if event.get('reason') == state['reason'] and 'detail' in event:
            brief_report['detail'] = event['detail']
    if request['version'] in (3, 4, 5):
        errors = task.read_errors()
        if errors:
            brief_report['read_errors'] = errors
    if request['version'] in (4, 5):
        brief_report.update(captured=len(task.receipts), unresolved=list(task.unresolved),
                            uncovered=task.uncovered(), reads_planned=task.used)
    if request['version'] == 5:
        if task.pending_review:
            saved = task.pending_review
            brief_report.update(saved_review=saved['seq'], additional_checks=sum(
                len(v) for v in saved['result']['additional'].values()))
        brief_report.update(steps=task.steps, uncited=task.uncited(), criteria=len(request['criteria']),
                            drafts=len(task.drafts), revisions_by_controller=len(task.repairs),
                            observations=len(task.observations), review_rounds=len(task.reviews))
    if task.reviewed():
        brief_report['summary'] = task.verdict['summary']
    if task.stop:
        brief_report['stop'] = task.stop.encode()[:600].decode(errors='ignore')
    verified = time.monotonic()
    brief_report['timing'] = dict(started_at_ms=started_at_ms, verified_at_ms=time.time_ns() // 1_000_000,
                                  load_ms=round((loaded - started) * 1000, 1),
                                  verify_ms=round((verified - loaded) * 1000, 1))
    return brief_report


def folder_for(project, key):
    if not NAME.fullmatch(key):
        raise ValueError('Недопустимый ключ запуска.')
    root = checked(app_root() / 'delegations')
    scope = hashlib.sha256(os.fsencode(os.path.normcase(str(project))) + b'\0' + key.encode()).hexdigest()
    return checked(root / scope)


def request_for(project, key, tasks, jobs, timeout):
    if (not 1 <= len(tasks) <= 32 or not 1 <= jobs <= 3 or not 1 <= timeout <= 3600
            or any(not NAME.fullmatch(label) or not prompt.strip() for label, prompt in tasks)
            or len({label.casefold() for label, _ in tasks}) != len(tasks)):
        raise ValueError('Нужны 1–32 разных задания, 1–3 места и срок 1–3600 секунд.')
    return dict(version=1, project=str(project), key=key, tasks=dict(tasks), jobs=jobs, timeout=timeout)


def submit(project, key, tasks, jobs, timeout):
    request = request_for(project, key, tasks, jobs, timeout)
    return enqueue(project, request)


def enqueue(project, request, *, saved=None):
    key = request['key']
    folder = folder_for(project, key)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(checked(folder / 'submit.lock')):
        path = checked(folder / 'request.json')
        if path.exists():
            saved = read(path)
            if saved != request or list(saved.get('tasks', {})) != list(request.get('tasks', {})):
                raise ValueError('Ключ уже используется для другого набора заданий.')
            return snapshot(folder, project, key)
        if not find_cli():
            raise ValueError('GigaCode CLI не найден.')
        if saved is not None:
            loop_recovery.install(saved, folder, request['recovery'])
        save(path, request)
        binding = digest(path)
        state = dict(key=key, binding=binding, status='queued', created=time.time(),
                     tasks={name: 'pending' for name in request.get('tasks', {})}, events=[])
        if request['version'] in (2, 3, 4, 5):
            state.update(stage='plan' if request['version'] == 2 else 'prepare', generation=1)
        return launch(project, folder, state)


def launch(project, folder, state):
    save(checked(folder / 'state.json'), state)
    try:
        generation = state.get('generation', 1)
        argv = [sys.executable, str(Path(__file__).resolve()), '_worker', state['key'],
                state['binding'], str(generation)]
        filename = 'worker.log' if generation == 1 else f'worker-{generation}.log'
        with checked(folder / filename).open('xb') as log:
            launch_process(argv, cwd=project, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    except OSError:
        state['status'] = 'launch_failed'
        save(folder / 'state.json', state)
        raise
    return state


def managed_task(project, folder, request, state):
    if request['version'] == 5:
        return criteria_loop.Goal(project, folder, request, state)
    if request['version'] == 4:
        return goal_reads.Goal(project, folder, request, state)
    task = headless.Goal if request['version'] == 3 else managed_reads.Task
    return task(project, folder, request, state)


def resume(project, key, after, answer=None, *, saved_review=None):
    folder = folder_for(project, key)
    with FileLock(checked(folder / 'submit.lock')):
        with FileLock(checked(folder / 'worker.lock')):
            request, state = load_run(folder, project, key)
            if (request['version'] not in (2, 3, 4, 5) or state['status'] != 'paused'
                    or after != len(state['events']) or Cancellation(folder).is_set()):
                raise ValueError('Продолжить можно только текущую паузу по последнему номеру события.')
            task = managed_task(project, folder, request, state)
            state.pop('confirm_only', None)
            if saved_review is not None:
                if (request['version']!=5 or answer is not None or not task.pending_review
                        or task.pending_review['seq']!=saved_review):
                    raise ValueError('Для этой версии результата нет указанного заключения.')
                state['confirm_only'] = saved_review
            if request['version'] == 5 and task.steps >= request['max_steps'] and task.next != 'review':
                raise ValueError('Лимит решений исчерпан. Для нового бюджета нужен новый ключ.')
            if request['version'] in (3, 4, 5) and task.questions:
                headless.answer(folder, state, task, answer)
            elif answer is not None:
                raise ValueError('В этом запуске нет открытого вопроса.')
            state.update(generation=state['generation'] + 1, status='queued', queued=time.time())
            state.pop('reason', None)
        return launch(project, folder, state)


def load_run(folder, project, key):
    path = checked(folder / 'request.json')
    request = read(path)
    state = read(checked(folder / 'state.json'))
    if (request['project'] != str(project) or request['key'] != key or state['key'] != key
            or request['version'] not in (1, 2, 3, 4, 5) or digest(path) != state['binding']):
        raise ValueError('Нарушена привязка к сохранённому поручению.')
    if request['version'] in (2, 3, 4, 5):
        managed_reads.validate_state(state, discovery=request['version'] in (3, 4, 5),
                                     goal=request['version'] in (4, 5), loop=request['version'] == 5)
        return request, state
    if set(request['tasks']) != set(state['tasks']):
        raise ValueError('Состав заданий изменился.')
    completed = set()
    for seq, event in enumerate(state['events'], 1):
        label = event['task']
        if (event['seq'] != seq or label in completed or label not in request['tasks']
                or event['status'] not in ('candidate', 'failed', 'cancelled')
                or event['status'] != state['tasks'][label]):
            raise ValueError('Нарушена последовательность событий.')
        completed.add(label)
    if (set(state['tasks'].values()) - {'pending', 'running', 'candidate', 'failed', 'cancelled'}
            or completed != {task for task, status in state['tasks'].items()
                             if status not in ('pending', 'running')}
            or state['status'] not in ('queued', 'running', 'launch_failed', 'finished', 'failed', 'cancelled')
            or (state['status'] in ('finished', 'failed', 'cancelled')
                and (len(completed) != len(state['tasks']) or state['status'] != final_status(state)))):
        raise ValueError('Состояние запуска не согласуется с событиями.')
    return request, state


def final_status(state):
    outcomes = state['tasks'].values()
    return 'failed' if 'failed' in outcomes else 'cancelled' if 'cancelled' in outcomes else 'finished'


def snapshot(folder, project, key):
    _, state = load_run(folder, project, key)
    if state['status'] == 'running':
        try:
            with FileLock(checked(folder / 'worker.lock')):
                # The owner can finish between reading state and taking the lock.
                _, state = load_run(folder, project, key)
                if state['status'] == 'running':
                    state['status'] = 'interrupted'
        except BlockingIOError:
            pass
    elif state['status'] == 'queued' and time.time() - state.get('queued', state['created']) > 60:
        state['status'] = 'launch_unconfirmed'
    if state['status'] in ('interrupted', 'launch_unconfirmed', 'launch_failed'):
        for label, status in state['tasks'].items():
            if status in ('running', 'pending'):
                state['tasks'][label] = 'unknown'
    return state


class Cancellation:
    def __init__(self, folder):
        self.path = folder / 'cancel'

    def is_set(self):
        return self.path.exists()


def terminal_reason(reply):
    if reply.get('cancelled'):
        return 'cancelled'
    if reply.get('timed_out'):
        return 'timeout'
    if reply.get('permission_denials'):
        return 'denied'
    if reply.get('errors') or not reply.get('terminal_result') or not reply.get('text', '').strip():
        return 'session_error'
    if not (reply.get('session_id') or '').strip():
        return 'session_unknown'
    return None


def perform(cli, project, prompt, log, timeout, cancel, *, managed=False, fetch=False):
    if cancel.is_set():
        return dict(status='cancelled', reason='cancelled')
    reply = run_session(cli, project, prompt if managed else DIRECTIVE + prompt, log, approval_mode='plan',
                        timeout_seconds=timeout, stop_event=cancel)
    reason = terminal_reason(reply)
    if managed and not fetch and (reply.get('tool_calls') or reply.get('tool_results')) and reason != 'denied':
        reason = 'unexpected_tool'
    if fetch and reason == 'session_error' and reply.get('tool_calls'):
        reason = 'mcp_error'
    if reason or not reply['ok'] or reply['returncode'] != 0:
        failure = dict(status='cancelled' if reason == 'cancelled' else 'failed',
                       reason=reason or 'process_error')
        if managed and reply.get('session_id'):
            failure['session_hash'] = hashlib.sha256(reply['session_id'].encode()).hexdigest()
        return failure
    return dict(status='candidate', sha256=digest(log / 'stdout.jsonl'),
                session_hash=hashlib.sha256(reply['session_id'].encode()).hexdigest())


def worker(project, key, binding, generation=1):
    folder = folder_for(project, key)
    with FileLock(checked(folder / 'worker.lock')):
        request, state = load_run(folder, project, key)
        if (state['status'] != 'queued' or binding != state['binding']
                or generation != state.get('generation', 1)):
            raise ValueError('Запуск уже начат или изменён.')
        state['status'] = 'running'
        save(folder / 'state.json', state)
        cancel = Cancellation(folder)
        cli = find_cli()
        if request['version'] in (2, 3, 4, 5):
            def run(prompt, log):
                if not cli:
                    return dict(status='failed', reason='cli_missing')
                if request['version'] in (4, 5) and prompt.startswith(exec_reads.PREFIX):
                    if request.get('recovery'):
                        return dict(status='failed', reason='denied')
                    return exec_reads.run(run_session, [cli], project, prompt, log, request['timeout'], cancel)
                return perform([cli], project, prompt, log, request['timeout'], cancel, managed=True,
                               fetch=request['version'] == 3 and prompt.startswith(headless.FETCH))

            try:
                task = managed_task(project, folder, request, state)
                runner = headless.Supervisor if request['version'] in (3, 4, 5) else managed_reads.Runner
                owner = runner(task, run, cancel)
                if 'confirm_only' in state:
                    if not task.pending_review or task.pending_review['seq'] != state['confirm_only']:
                        raise ValueError('Заключение изменилось.')
                    if owner.phase('confirm',['controller']) and not owner.task.reviewed():
                        owner.save(status='paused',reason='review_changes')
                else:
                    owner.run()
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                state.update(status='failed', reason='evidence_error')
                save(folder / 'state.json', state)
            return
        pending = list(request['tasks'])
        active = {}
        sessions = set()

        def finish(label, outcome):
            if outcome['status'] == 'candidate':
                if outcome['session_hash'] in sessions:
                    outcome = dict(status='failed', reason='session_reused')
                else:
                    sessions.add(outcome['session_hash'])
            state['tasks'][label] = outcome['status']
            state['events'].append(dict(seq=len(state['events']) + 1, task=label, **outcome))
            # Single writer. Completion and cursor advance together.
            save(folder / 'state.json', state)

        with ThreadPoolExecutor(max_workers=request['jobs']) as pool:
            while pending or active:
                while pending and len(active) < request['jobs']:
                    label = pending.pop(0)
                    if cancel.is_set():
                        finish(label, dict(status='cancelled'))
                    elif not cli:
                        finish(label, dict(status='failed', reason='cli_missing'))
                    else:
                        state['tasks'][label] = 'running'
                        save(folder / 'state.json', state)
                        future = pool.submit(perform, [cli], project, request['tasks'][label],
                                             folder / ('session-' + label), request['timeout'], cancel)
                        active[future] = label
                if active:
                    done, _ = wait(active, return_when=FIRST_COMPLETED)
                    for future in done:
                        label = active.pop(future)
                        try:
                            outcome = future.result()
                        except Exception:
                            outcome = dict(status='failed', reason='worker_error')
                        finish(label, outcome)
        state['status'] = final_status(state)
        save(folder / 'state.json', state)


def result_for(folder, project, key, label):
    request, state = load_run(folder, project, key)
    if request['version'] in (2, 3, 4, 5):
        task = managed_task(project, folder, request, state)
        if label not in task.answers or label in task.problems:
            raise ValueError('Нет готового ответа для проверки.')
        return dict(key=key, task=label, status=task.progress()[label], **task.answers[label])
    if not NAME.fullmatch(label) or state['tasks'].get(label) != 'candidate':
        raise ValueError('Нет готового ответа для проверки.')
    event, = [item for item in state['events'] if item['task'] == label]
    log = checked(folder / ('session-' + label))
    events = checked(log / 'stdout.jsonl')
    if (event['status'] != 'candidate' or digest(events) != event['sha256']
            or checked(log / 'prompt.txt').read_bytes() != (DIRECTIVE + request['tasks'][label]).encode()):
        raise ValueError('Журнал или входные данные изменились.')
    parsed = parse_events(events)
    if (terminal_reason(parsed)
            or hashlib.sha256(parsed['session_id'].encode()).hexdigest() != event['session_hash']):
        raise ValueError('Не удалось подтвердить ответ сессии.')
    return dict(key=key, **event, text=parsed['text'])


def nested_notices(folder, seen):
    """Transient counters only. They never advance a durable event cursor."""
    for path in folder.glob('*/exec-observations.json'):
        name = path.parent.name
        if not re.fullmatch(r'[a-f0-9]{32}|session-[A-Za-z0-9_-]+', name):
            continue
        try:
            if path.parent.is_symlink() or path.is_symlink() or path.stat().st_size > 8_000_000:
                continue
            stamp = path.stat().st_mtime_ns
            if seen.get(name) == stamp:
                continue
            summary = read_json(path)['summary']
            counts = {k: summary[k] for k in ('parents', 'observed', 'errors')}
            if not all(type(v) is int and v >= 0 for v in counts.values()):
                continue
            seen[name] = stamp
            yield dict(**counts, gaps=len(summary['gaps']), details=name + '/' + path.name)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue


def watch(folder, project, key, after, *, brief=False):
    if brief and load_run(folder, project, key)[0]['version'] == 1:
        raise ValueError('Краткий итог доступен для delegate plan, delegate goal и delegate loop.')
    last = time.monotonic()
    seen, next_poll = {}, 0
    while True:
        state = snapshot(folder, project, key)
        if not 0 <= after <= len(state['events']):
            raise ValueError('Неверный номер последнего полученного события.')
        if time.monotonic() >= next_poll or state['status'] not in ('queued', 'running'):
            for notice in nested_notices(folder, seen):
                emit(dict(key=key, status='exec_observed', **notice))
            next_poll = time.monotonic() + 2
        for event in state['events'][after:]:
            notice = dict(key=key, seq=event['seq'], task=event['task'], status=event['status'])
            if 'role' in event:
                notice['role'] = event['role']
            for field in ('reason', 'detail', 'correction'):
                if field in event:
                    notice[field] = event[field]
            if event.get('role') == 'collect' and 'facts' in event:
                notice.update(captured=sum('problem' not in r for r in event['facts'].values()),
                              planned=len(event['facts']), transport=event['transport'])
            emit(notice)
            after = event['seq']
            last = time.monotonic()
        if state['status'] not in ('queued', 'running'):
            if brief:
                report = report_for(folder, project, key, brief=True)
                # Another client may already have resumed the observed pause.
                if report['last_seq'] != after or report['status'] != state['status']:
                    continue
                emit(report)
                return
            final = dict(key=key, status=state['status'], last_seq=after)
            if 'reason' in state:
                final['reason'] = state['reason']
            emit(final)
            return
        if time.monotonic() - last >= 180:
            # Monitor defaults to 300 seconds of silence. This is not task progress.
            emit(dict(key=key, status='waiting', last_seq=after))
            last = time.monotonic()
        time.sleep(.25)


def recover(project, key, previous, criteria, steps):
    if key == previous:
        raise ValueError('Для восстановления нужен новый ключ.')
    source = folder_for(project, previous)
    request, state = load_run(source, project, previous)
    with tempfile.TemporaryDirectory(prefix='sdd-recovery-') as scratch:
        dest = Path(scratch).resolve()/'bundle'
        before = digest(source/'state.json')
        seed = loop_recovery.recover(project, source, request, state, dest)
        if digest(source/'state.json') != before or read(source/'state.json') != state:
            raise ValueError('Состояние исходного запуска изменилось.')
        new = criteria_loop.configure(dict(request, key=key), criteria, steps, seed)
        return enqueue(project, new, saved=dest)


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    names = ('start', 'loop', 'goal', 'plan', 'status', 'watch', 'result', 'report', 'resume', 'cancel', 'advice')
    actions = parser.add_subparsers(dest='command', required=True, metavar='{' + ','.join(names) + '}')
    for name in (*names, '_worker'):
        cmd = actions.add_parser(name)
        if name == 'advice':
            cmd.add_argument('--profile', default='default')
            edits = cmd.add_mutually_exclusive_group()
            edits.add_argument('--set', nargs=2, metavar=('TOPIC', 'TEXT'))
            edits.add_argument('--disable', metavar='TOPIC')
            continue
        cmd.add_argument('key')
        if name in ('loop', 'goal', 'plan', 'resume'):
            cmd.add_argument('--follow', action='store_true',
                             help='Выводить события до остановки и завершить кратким отчётом')
        if name in ('start', 'loop', 'goal', 'plan'):
            if name == 'start':
                cmd.add_argument('--task', nargs=2, action='append', required=True, metavar=('ID', 'PROMPT'))
            else:
                if name == 'loop':
                    form = cmd.add_mutually_exclusive_group(required=True)
                    form.add_argument('--goal')
                    form.add_argument('--recover', metavar='KEY', help='Копия материалов прерванного сбора v4 без новых чтений MCP')
                    cmd.add_argument('--criterion', action='append', default=[], help='Дополнительный неизменяемый критерий')
                    cmd.add_argument('--max-steps', type=int, default=16)
                else:
                    cmd.add_argument('--goal', required=True)
                cmd.set_defaults(source=None)
                if name in ('goal', 'loop'):
                    cmd.add_argument('--allow-call', action='append', default=[], metavar='JSON',
                                     help='Точный вызов чтения с name и arguments. Повторите для каждого допуска.')
                    cmd.add_argument('--max-reads', type=int, default=64, help='Лимит планируемых чтений MCP')
                else:
                    cmd.add_argument('--source', action='append', help='Фиксированные материалы для проверки')
                cmd.add_argument('--scope', action='append', help='Каталог исследования внутри проекта')
                cmd.add_argument('--mcp-read', action='append', default=[], metavar='NAME',
                                 help='Точное имя доверенного MCP-инструмента только для чтения')
                cmd.add_argument('--profile', default='default')
                cmd.add_argument('--advice', action='append', default=[])
            cmd.add_argument('--jobs', type=int, default=2)
            cmd.add_argument('--timeout', type=int, default=900)
        elif name in ('watch', 'resume'):
            cmd.add_argument('--after', type=int, default=0, required=name == 'resume')
            if name == 'resume':
                cmd.add_argument('--answer')
                cmd.add_argument('--saved-review', type=int, metavar='SEQ',
                                 help='Только сверить сохранённое заключение из события SEQ')
            else:
                cmd.add_argument('--brief', action='store_true', help='Завершить кратким отчётом')
        elif name == 'result':
            cmd.add_argument('task')
        elif name == 'report':
            cmd.add_argument('--brief', action='store_true', help='Краткий проверенный итог и время его подготовки')
        elif name == '_worker':
            cmd.add_argument('binding')
            cmd.add_argument('generation', type=int, nargs='?', default=1)
    args = parser.parse_args()
    if args.command == 'advice':
        edit = (args.disable, None) if args.disable else args.set
        emit(read_advice.catalog(app_root(), args.profile, edit=edit))
        return
    project, key = Path.cwd().resolve(), args.key
    folder = folder_for(project, key)
    if args.command == 'start':
        emit(submit(project, key, args.task, args.jobs, args.timeout))
    elif args.command in ('loop', 'goal', 'plan'):
        if args.source and (args.scope or args.mcp_read):
            parser.error('--scope и --mcp-read используются только без --source.')
        limits = args.jobs, args.timeout, args.profile, args.advice
        if args.command == 'loop' and args.recover:
            if args.mcp_read or args.allow_call or args.scope or args.recover == key:
                parser.error('Для восстановления укажите новый ключ без расширения источников.')
            state = recover(project, key, args.recover, args.criterion, args.max_steps)
        elif args.command in ('goal', 'loop'):
            request = goal_reads.request_for(project, key, args.goal, args.scope, args.mcp_read, *limits,
                                             args.allow_call, args.max_reads)
        elif args.source:
            request = read_contract.request_for(project, key, args.goal, args.source, *limits)
        else:
            request = read_discovery.request_for(project, key, args.goal, args.scope, args.mcp_read, *limits)
        if args.command != 'loop' or not args.recover:
            if args.command == 'loop':
                request = criteria_loop.configure(request, args.criterion, args.max_steps)
            state = enqueue(project, request)
    elif args.command == 'resume':
        state = resume(project, key, args.after, args.answer, saved_review=args.saved_review)
    elif args.command == 'report':
        emit(report_for(folder, project, key, brief=args.brief))
    elif args.command == '_worker':
        worker(project, key, args.binding, args.generation)
    elif args.command == 'watch':
        watch(folder, project, key, args.after, brief=args.brief)
    elif args.command == 'result':
        emit(result_for(folder, project, key, args.task))
    else:
        state = snapshot(folder, project, key)
        if args.command == 'cancel' and state['status'] in ('queued', 'running', 'launch_unconfirmed'):
            checked(folder / 'cancel').touch()
        emit(dict(state, cancellation_requested=Cancellation(folder).is_set()))
    if args.command in ('loop', 'goal', 'plan', 'resume'):
        if args.follow:
            after = args.after if args.command == 'resume' else 0
            emit(dict(key=key, status='watching', after=after))
            watch(folder, project, key, after, brief=True)
        else:
            emit(state)


if __name__ == '__main__':
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
    except FileNotFoundError:
        sys.exit('Запуск или его файлы не найдены в этом проекте.')
    except BlockingIOError:
        sys.exit('Идёт другая операция. Проверьте статус по тому же ключу.')
    except (ValueError, KeyError, TypeError, OSError) as exc:
        sys.exit(str(exc) if type(exc) is ValueError else 'Ошибка доступа к данным запуска.')
