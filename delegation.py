"""Project-scoped, detached GigaCode reads with a replayable Monitor feed."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from bootstrap import app_root, find_cli
from controller import digest, read, save
from platform_support import FileLock, launch_process
from transport import parse_events, run_session


NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
DIRECTIVE = (
    "Выполни одно независимое поручение в режиме чтения. Соблюдай правила проекта. "
    "Не изменяй файлы и внешнее состояние, не делегируй дальше и не меняй разрешения. "
    "Ответь по фактам, укажи источники и непроверенные условия. Если выполнение "
    "невозможно, объясни причину. Задание руководителя:\n"
)


def emit(data):
    # One line per event, also when stdout is a pipe to Monitor on Windows.
    print(json.dumps(data, ensure_ascii=False, separators=(',', ':')), flush=True)


def checked(path):
    if path.is_symlink():
        raise ValueError('Ссылка в каталоге делегирования.')
    return path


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
    folder = folder_for(project, key)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(checked(folder / 'submit.lock')):
        path = checked(folder / 'request.json')
        if path.exists():
            saved = read(path)
            if saved != request or list(saved['tasks']) != list(request['tasks']):
                raise ValueError('Ключ уже используется для другого набора заданий.')
            return snapshot(folder, project, key)
        if not find_cli():
            raise ValueError('GigaCode CLI не найден.')
        save(path, request)
        binding = digest(path)
        state = dict(key=key, binding=binding, status='queued', created=time.time(),
                     tasks={name: 'pending' for name in request['tasks']}, events=[])
        save(checked(folder / 'state.json'), state)
        try:
            argv = [sys.executable, str(Path(__file__).resolve()), '_worker', key, binding]
            with checked(folder / 'worker.log').open('xb') as log:
                launch_process(argv, cwd=project, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        except OSError:
            state['status'] = 'launch_failed'
            save(folder / 'state.json', state)
            raise
        return state


def load_run(folder, project, key):
    path = checked(folder / 'request.json')
    request = read(path)
    state = read(checked(folder / 'state.json'))
    if (request['project'] != str(project) or request['key'] != key or state['key'] != key
            or request['version'] != 1 or digest(path) != state['binding']
            or set(request['tasks']) != set(state['tasks'])):
        raise ValueError('Нарушена привязка к сохранённому поручению.')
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
    elif state['status'] == 'queued' and time.time() - state['created'] > 60:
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


def perform(cli, project, prompt, log, timeout, cancel):
    if cancel.is_set():
        return dict(status='cancelled')
    reply = run_session(cli, project, DIRECTIVE + prompt, log, approval_mode='plan',
                        timeout_seconds=timeout, stop_event=cancel)
    reason = terminal_reason(reply)
    if reason or not reply['ok'] or reply['returncode'] != 0:
        return dict(status='cancelled' if reason == 'cancelled' else 'failed',
                    reason=reason or 'process_error')
    return dict(status='candidate', sha256=digest(log / 'stdout.jsonl'),
                session_hash=hashlib.sha256(reply['session_id'].encode()).hexdigest())


def worker(project, key, binding):
    folder = folder_for(project, key)
    with FileLock(checked(folder / 'worker.lock')):
        request, state = load_run(folder, project, key)
        if state['status'] != 'queued' or binding != state['binding']:
            raise ValueError('Запуск уже начат или изменён.')
        state['status'] = 'running'
        save(folder / 'state.json', state)
        cancel = Cancellation(folder)
        cli = find_cli()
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


def watch(folder, project, key, after):
    last = time.monotonic()
    while True:
        state = snapshot(folder, project, key)
        if not 0 <= after <= len(state['events']):
            raise ValueError('Неверный номер последнего полученного события.')
        for event in state['events'][after:]:
            notice = dict(key=key, seq=event['seq'], task=event['task'], status=event['status'])
            if 'reason' in event:
                notice['reason'] = event['reason']
            emit(notice)
            after = event['seq']
            last = time.monotonic()
        if state['status'] not in ('queued', 'running'):
            emit(dict(key=key, status=state['status'], last_seq=after))
            return
        if time.monotonic() - last >= 180:
            # Monitor defaults to 300 seconds of silence. This is not task progress.
            emit(dict(key=key, status='waiting', last_seq=after))
            last = time.monotonic()
        time.sleep(.25)


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='command', required=True,
                                    metavar='{start,status,watch,result,cancel}')
    for name in ('start', 'status', 'watch', 'result', 'cancel', '_worker'):
        cmd = actions.add_parser(name)
        cmd.add_argument('key')
        if name == 'start':
            cmd.add_argument('--task', nargs=2, action='append', required=True, metavar=('ID', 'PROMPT'))
            cmd.add_argument('--jobs', type=int, default=2)
            cmd.add_argument('--timeout', type=int, default=900)
        elif name == 'watch':
            cmd.add_argument('--after', type=int, default=0)
        elif name == 'result':
            cmd.add_argument('task')
        elif name == '_worker':
            cmd.add_argument('binding')
    args = parser.parse_args()
    project, key = Path.cwd().resolve(), args.key
    folder = folder_for(project, key)
    if args.command == 'start':
        emit(submit(project, key, args.task, args.jobs, args.timeout))
    elif args.command == '_worker':
        worker(project, key, args.binding)
    elif args.command == 'watch':
        watch(folder, project, key, args.after)
    elif args.command == 'result':
        emit(result_for(folder, project, key, args.task))
    else:
        state = snapshot(folder, project, key)
        if args.command == 'cancel' and state['status'] in ('queued', 'running', 'launch_unconfirmed'):
            checked(folder / 'cancel').touch()
        emit(dict(state, cancellation_requested=Cancellation(folder).is_set()))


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
