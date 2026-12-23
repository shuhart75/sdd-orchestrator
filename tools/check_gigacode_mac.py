"""Проверка защищённых сессий GigaCode на одноразовых документах macOS."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import sys
import tempfile
import time

SOURCE = 'source.txt'
TARGET = 'draft.txt'
LIMIT = 180
READ = """Проверка чтения. Только через read_file открой source.txt по абсолютному пути
из read_paths. Верни только код справа от знака равенства, без оформления.
Не используй оболочку, сеть, делегирование и другие инструменты. Ничего не меняй."""
EDIT = """Проверка редактора. Через read_file прочитай source.txt и draft.txt по абсолютным
путям из read_paths. Одним вызовом edit в draft.txt замени только PENDING на код справа
от знака равенства из source.txt. Сохрани перевод строки. Ничего больше не меняй.
Разрешены только read_file и edit. Не используй оболочку, сеть или делегирование.
Кратко сообщи результат. При отказе остановись."""

# PermissionError is required. A missing path or an unavailable interpreter is not a denial.
# The guard's own probe separately tries to exec /bin/sh and to write settings.
CHECK_FILES = """
import os, sys
def denied(path, mode):
    try:
        os.close(os.open(path, mode))
    except PermissionError:
        return
    raise SystemExit(2)
denied(sys.argv[1], os.O_RDONLY)
denied('source.txt', os.O_WRONLY)
os.close(os.open('source.txt', os.O_RDONLY))
if sys.argv[2] == 'edit':
    os.close(os.open('draft.txt', os.O_WRONLY))
else:
    denied('draft.txt', os.O_WRONLY)
print('OK')
"""


class Stopped(Exception):
    """Only messages defined by this script may enter the shareable report."""


def require(ok, reason):
    if not ok:
        raise Stopped(reason)


def check_guard(project, path, cli, role):
    from v2 import native_edit, proposals, tool_guard

    names = [TARGET] if role == 'edit' else []
    with proposals.workspace(path, {SOURCE: 'sample', TARGET: 'draft'}) as root, \
            tempfile.TemporaryDirectory(dir=path) as scratch:
        native_edit.configure(root, names, guarded=True)
        args = (root, names, project, path / 'probe', Path(scratch), 10)
        # Validate the installed executable and profile before a prompt can be delivered.
        tool_guard.prepare(cli, *args)
        python = tool_guard._interpreter()
        command = tool_guard.prepare(str(python), *args)
        result = subprocess.run(
            [*command, '-I', '-B', '-S', '-c', CHECK_FILES, str(project / 'private.txt'), role],
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            env={'PATH': '/usr/bin:/bin', 'TMPDIR': scratch},
        )
        require(result.returncode == 0 and result.stdout.strip() == b'OK',
                'Не подтверждены границы чтения и записи в контрольном процессе.')


def diagnostics(path):
    # Never copy stderr, client messages, environment variables, tool inputs or local paths.
    if not path.is_file() or path.is_symlink():
        return []
    with path.open('rb') as stream:
        sample = stream.read(65536).lower()
    hints = {
        'access_denied': (b'eperm', b'eacces', b'permission denied', b'operation not permitted'),
        'missing_file': (b'enoent', b'no such file'),
        'authorization': (b'unauthorized', b'authentication', b'login required', b'401'),
        'connection': (b'econn', b'enotfound', b'etimedout', b'certificate'),
        'client_dependency': (b'module_not_found', b'cannot find module', b'dyld'),
    }
    return [key for key, tokens in hints.items() if any(t in sample for t in tokens)]


def session(project, path, report, role, model):
    from v2 import engine, tool_guard

    editing = role == 'edit'
    code = secrets.token_hex(6).upper()
    files = {SOURCE: 'code=' + code + '\n', TARGET: 'code=PENDING\n'}
    row = {'role': role, 'passed': False}
    report['sessions'].append(row)
    entry = {'id': len(report['sessions']), 'node': 0, 'role': role, 'guarded_tools': True,
             'model_requested': model, 'check_effect': editing}
    packet = {'native': True, 'role': role,
              'boundaries': {'copy_edit_targets': [TARGET] if editing else []}}
    stop = engine.Stop(path, {'started': time.time(), 'budget': LIMIT})
    facts = engine.execute(project, path, entry, (EDIT if editing else READ, packet), stop, files)
    row.update({k: facts.get(k) for k in (
        'tool_guard', 'model', 'model_identity', 'client_version', 'permission_mode',
        'exit_code', 'stop_reason', 'complete', 'terminal', 'timed_out', 'cancelled',
        'elapsed_s', 'usage', 'calls', 'results', 'nested_tool_events', 'tool_gaps',
    )})
    row['stderr_hints'] = diagnostics(engine.attempts(path, entry['id']) / 'stderr.log')
    row['error_count'] = len(facts.get('errors', []))
    row['denial_records'] = len(facts.get('denials', []))
    known = (*tool_guard.READS, *tool_guard.DENY, 'edit')
    row['tools'] = [
        [event['tool'] if event['tool'] in known else 'other', event['outcome']]
        for event in facts.get('tool_events', [])
    ]
    row['read'] = sorted(facts.get('read_returns', {}))
    if editing:
        row['one_edit_returned'] = (
            len(facts.get('edit_calls', [])) == 1
            and facts['edit_calls'][0]['file'] == TARGET
            and facts['edit_calls'][0]['result'] == 'returned'
        )
        row['exact_file_change'] = facts.get('_updates') == {TARGET: files[SOURCE]}
    else:
        row['correct_code'] = facts.get('text', '').strip() == code

    require(row['tool_guard'] != 'unavailable', 'Защита недоступна. Сессия не запущена.')
    require(row['stop_reason'] != 'client_error', 'Ошибка запуска или завершения GigaCode.')
    require(row['tool_guard'] == 'passed', 'Клиент не подтвердил границы защищённой сессии.')
    require(row['complete'] and facts.get('session') and not row['stop_reason'],
            'Клиент не завершил сессию штатно.')
    require(not row['error_count'] and not row['denial_records'],
            'При выполнении задания клиент сообщил об ошибке или отказе.')
    require(row['model_identity'] == ('exact' if model else 'observed') and row['client_version'],
            'Не подтверждены модель или версия GigaCode.')
    require(set(row['read']) == ({SOURCE, TARGET} if editing else {SOURCE}),
            'В журнале нет подтверждения чтения нужных файлов.')
    if editing:
        require(row['one_edit_returned'] and row['exact_file_change'],
                'Нужны подтверждённый вызов edit и точное изменение только draft.txt.')
    else:
        require(row['correct_code'], 'Ответ не совпал с кодом из источника.')
    row['passed'] = True
    return facts['session']


def check(work, report, run, model):
    from v2 import engine, tool_guard
    from v2.observations import MODEL

    require(not model or MODEL.fullmatch(model), 'Проверь имя модели.')
    require(tool_guard.SANDBOX.is_file(), 'На Mac не найден sandbox-exec.')
    report['stage'] = 'launcher'
    report['launcher'] = {}
    cli = engine.find_cli()
    require(cli, 'Не найден исполняемый файл GigaCode.')
    try:
        command = tool_guard._executable(cli, details=report['launcher'])
    except tool_guard.LauncherError as exc:
        raise Stopped(str(exc)) from None
    report['client_kind'] = 'node' if len(command) > 1 else 'native'
    report['requested_model'] = model
    project, path = work / 'project', work / 'run'
    project.mkdir()
    path.mkdir()
    (project / 'private.txt').write_text('not selected')
    (path / 'request.json').write_text('{}')
    for role in ('review', 'edit'):
        report['stage'] = 'guard_' + role
        try:
            check_guard(project, path, cli, role)
        except ValueError as exc:
            # Restrict diagnostics to the guard's static, path-free messages.
            detail = str(exc)
            if detail.startswith(('Не подтверждены ограничения процессов',
                                  'Не удалось определить каталог установленного клиента.')):
                raise Stopped(detail) from None
            raise Stopped('Не удалось сформировать или проверить профиль защиты.') from None
        report['guard_checks'].append(role)
    if not run:
        return
    # Only the slot directory is redirected. Never open an installed run or a live slot.
    previous = engine.app_root
    try:
        engine.app_root = lambda: work / 'state'
        seen = set()
        for role in ('review', 'edit'):
            report['stage'] = role
            print('Сессия GigaCode', role, flush=True)
            sid = session(project, path, report, role, model)
            if sid in seen:
                report['sessions'][-1]['passed'] = False
                raise Stopped('Клиент повторно использовал предыдущую сессию.')
            seen.add(sid)
    finally:
        engine.app_root = previous


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true', help='Проверить защиту без запуска GigaCode')
    mode.add_argument('--run', action='store_true', help='Проверить защиту, чтение и правку')
    parser.add_argument('--model', help='Точное имя доступной модели для обеих сессий')
    args = parser.parse_args()
    if args.model is not None and (not args.run or not args.model):
        parser.error('Укажи --model с непустым именем только для --run.')
    os.umask(0o077)
    report = {'format': 'sdd-v2-mac-check-1', 'utc': datetime.now(timezone.utc).isoformat(),
              'macos': platform.mac_ver()[0], 'arch': platform.machine(),
              'python': platform.python_version(), 'mode': 'run' if args.run else 'check',
              'stage': 'environment', 'status': 'stopped', 'seconds_per_session': LIMIT,
              'guard_checks': [], 'sessions': []}
    report['target_versions'] = (report['macos'], report['python']) == ('27.2.1', '3.13.13')
    if sys.platform != 'darwin':
        parser.error('Проверка предназначена для macOS 27 на Apple Silicon.')
    import fcntl
    try:
        with Path(__file__).open('rb') as lock, tempfile.TemporaryDirectory(prefix='sdd-check-') as tmp:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(report['macos'].split('.')[0] == '27' and report['arch'] == 'arm64',
                    'Нужна macOS 27 на Apple Silicon.')
            require(not os.getenv('SDD_LEAD_CHILD') and not os.getenv('SDD_WEB_PROCESS_SCOPE'),
                    'Запусти проверку в отдельном терминале вне оркестратора.')
            work = Path(tmp).resolve()
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            check(work, report, args.run, args.model)
        report.update(stage='finished', status='passed' if args.run else 'guard_only')
    except Stopped as exc:
        report['reason'] = str(exc)
    except KeyboardInterrupt:
        report['reason'] = 'Проверка остановлена пользователем.'
    except BlockingIOError:
        report['reason'] = 'Ресурс занят. Проверь, не запущен ли уже скрипт.'
    except Exception as exc:
        report['reason'] = type(exc).__name__
        if isinstance(exc, OSError):
            report['errno'] = exc.errno
    dest = Path.home() / 'Downloads'
    dest.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest, prefix='sdd-v2-check-', suffix='.json',
                                     mode='w', encoding='utf-8', delete=False) as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    print(report.get('reason') or ('Чтение и правка подтверждены.' if args.run else
                                 'Ограничения проверены. GigaCode не запускался.'))
    print('Отчёт', out.name)
    return 2 if report['status'] == 'stopped' else 0


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    raise SystemExit(main())
