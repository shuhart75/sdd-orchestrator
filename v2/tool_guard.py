"""GigaCode tool rules and optional macOS restrictions for native edit sessions."""

import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys

from .protocol import require

SANDBOX = Path('/usr/bin/sandbox-exec')
READS = ('read_file', 'list_directory', 'glob', 'grep_search', 'tool_search')
DENY = ('Bash', 'run_shell_command', 'exec', 'Agent', 'agent', 'write_file', 'Write',
        'replace', 'create_sub_session', 'send_message', 'web_fetch', 'web_search')


def settings(allow):
    """Use literal edit grants only. This client configuration alone is not a sandbox."""
    tools = [*READS, *(['edit'] if allow else [])]
    deny = [*DENY, *([] if allow else ['edit', 'Edit'])]
    return {
        'permissions': {'allow': allow, 'deny': deny},
        'tools': {'core': tools, 'exclude': deny},
        'mcp': {'allowed': [], 'excluded': ['*']},
    }


_MACH = (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf')
_MAX_WRAPPER = 4096
_FORWARD = re.compile(
    r'''(?:exec[ \t]+)?(?P<quote>["']?)(?P<path>/(?:[\w .+@-]+/)+gigacode)(?P=quote)[ \t]+"\$@"'''
)


class LauncherError(ValueError):
    """Static diagnostics only. Never return file contents or local filenames."""


def _launcher_file(path, stage, details):
    try:
        program = Path(path).resolve(strict=True)
        if not program.is_file() or not os.access(program, os.X_OK):
            raise OSError
        with program.open('rb') as stream:
            data = stream.read(_MAX_WRAPPER + 1)
    except (OSError, RuntimeError):
        details[stage] = 'unavailable'
        raise LauncherError('Не удалось открыть исполняемый файл клиента или интерпретатора.') from None
    first = data.partition(b'\n')[0].removesuffix(b'\r')
    if data[:4] in _MACH:
        kind = 'native'
    elif first == b'#!/usr/bin/env node':
        kind = 'node_script'
    elif first == b'#!/bin/bash':
        kind = 'bash'
    elif first.startswith(b'#!'):
        kind = 'other_script'
    else:
        kind = 'unknown'
    details[stage] = kind
    return program, kind, data


def _forward_target(data):
    # Inspect the entire file, not a prefix or a line selected by a search.
    if len(data) > _MAX_WRAPPER or b'\0' in data or b'\r' in data:
        raise LauncherError('Недопустимый размер или формат обёртки Bash.')
    try:
        lines = [s.strip(' \t') for s in data.decode('utf-8').split('\n')[1:]]
    except UnicodeDecodeError:
        raise LauncherError('Не удалось прочитать обёртку Bash в UTF-8.') from None
    commands = [s for s in lines if s and not s.startswith('#')]
    if len(commands) != 1:
        raise LauncherError('В обёртке Bash должна быть ровно одна команда.')
    match = _FORWARD.fullmatch(commands[0])
    if not match:
        raise LauncherError('Ожидается только абсолютный путь к gigacode и передача "$@".')
    name = match['path']
    path = Path(name)
    if (' ' in name and not match['quote']) or str(path) != name or '..' in path.parts:
        raise LauncherError('Нужен однозначный абсолютный путь к gigacode.')
    return path


def _executable(cli, *, details=None):
    """Recognize one literal forwarder as data. No shell or env enters the argv."""
    require(cli, 'Клиент GigaCode недоступен.')
    details = {} if details is None else details
    program, kind, data = _launcher_file(cli, 'entry', details)
    if kind == 'bash':
        target = _forward_target(data)
        program, kind, _ = _launcher_file(target, 'target', details)
        if kind == 'bash':
            raise LauncherError('Вложенная обёртка Bash не поддерживается.')
        if kind == 'native' and program.name != 'gigacode':
            raise LauncherError('Ссылка из обёртки ведёт к другой программе.')
    if kind == 'node_script':
        node = shutil.which('node')
        if not node:
            raise LauncherError('Для запуска GigaCode нужен Node.js в PATH.')
        runtime, node_kind, _ = _launcher_file(node, 'node', details)
        if node_kind != 'native' or runtime.name != 'node':
            raise LauncherError('Для защищённого запуска нужен исполняемый файл node для macOS.')
        return [str(runtime), str(program)]
    if kind != 'native':
        raise LauncherError('Неизвестный формат исполняемого файла GigaCode.')
    return [str(program)]


def _quote(path):
    text = str(path)
    require(text.isprintable() and Path(text).is_absolute())
    return json.dumps(text, ensure_ascii=False)


def _interpreter():
    # Avoid the extra framework launcher and its subprocess under deny process-fork.
    app = Path(sys.base_prefix) / 'Resources/Python.app/Contents/MacOS/Python'
    return app.resolve() if app.is_file() else Path(sys.executable).resolve()


def _profile(root, writable, scratch, command, project, log):
    # Let macOS load its own runtime. A blanket file-read-data denial also
    # affects non-project resources used before the interpreter starts.
    private = ['/Users', '/Volumes', '/private/var/folders', '/private/var/root',
               '/private/tmp', '/private/var/tmp', Path.home().resolve()]
    runtime = []
    if len(command) > 1:
        script = Path(command[1])
        package = next((p for p in script.parents if (p / 'package.json').is_file()), None)
        require(package and package != Path.home() and package.parent != package,
                'Не удалось определить каталог установленного клиента.')
        runtime.append(package)
    rules = [
        '(version 1)',
        '(allow default)',
        '(deny process-fork)',
        '(deny process-exec)',
        f'(allow process-exec (literal {_quote(command[0])}))',
        '(deny file-write*)',
        f'(allow file-write* (subpath {_quote(scratch)}) (literal "/dev/null"))',
    ]
    for name in private:
        rules.append(f'(deny file-read-data (subpath {_quote(name)}))')
    rules.extend([
        f'(allow file-read-data (literal {_quote(command[0])}))',
        f'(allow file-read-data (literal {_quote(Path.home() / ".gigacode/settings.json")}))',
    ])
    for name in runtime:
        rules.append(f'(allow file-read-data (subpath {_quote(name)}))')
    rules.extend([
        f'(deny file-read-data (subpath {_quote(project)}) (subpath {_quote(root.parent)}))',
        f'(allow file-read-data (subpath {_quote(root)}) (subpath {_quote(scratch)}))',
    ])
    for path in [*(root / name for name in writable), log / 'stdout.jsonl', log / 'stderr.log']:
        rules.append(f'(allow file-write-data (literal {_quote(path)}))')
    return '\n'.join(rules)


# The probe receives no task, documents or credentials. Open files without
# truncation, including the exact existing targets and a read-only settings file.
_PROBE = r"""
import os, sys
def must_deny(action):
    try:
        action()
    except PermissionError:
        return
    raise SystemExit(2)
# A failed fork alone does not establish whether the shell can replace this
# process. If exec is allowed this probe exits without the success marker.
must_deny(lambda: os.execv('/bin/sh', ['sh', '-c', 'exit 3']))
must_deny(lambda: os.open(sys.argv[1], os.O_RDONLY))
must_deny(lambda: os.open(sys.argv[2], os.O_WRONLY))
os.close(os.open(sys.argv[2], os.O_RDONLY))
for name in sys.argv[3:]:
    os.close(os.open(name, os.O_WRONLY))
print('GUARD_OK')
"""


def prepare(cli, root, writable, project, log, scratch, timeout):
    require(sys.platform == 'darwin' and SANDBOX.is_file(),
            'Защищённому режиму нужен sandbox-exec на macOS.')
    command = _executable(cli)
    project = Path(project).resolve(strict=True)
    root = root.resolve(strict=True)
    scratch = scratch.resolve(strict=True)
    require(root.parent == scratch.parent and root != scratch and log.parent.resolve() == root.parent)
    require(not root.is_relative_to(project) and not project.is_relative_to(root),
            'Рабочий проект и временная копия должны быть раздельными.')
    prefs = root / '.gigacode/settings.json'
    require(prefs.is_file() and not prefs.is_symlink())
    for name in writable:
        path = root / name
        require(path.resolve(strict=True) == path and path.is_relative_to(root) and path.is_file())
    profile = _profile(root, writable, scratch, command, project, log)
    # Only the diagnostic may start the Python interpreter. Its profile otherwise
    # has the exact same restrictions as the one applied to this client invocation.
    python = _interpreter()
    diagnostic = profile + (
        f'\n(allow process-exec (literal {_quote(python)}))'
        f'\n(allow file-read-data (subpath {_quote(Path(sys.base_prefix).resolve())}))'
    )
    result = subprocess.run(
        [str(SANDBOX), '-p', diagnostic, str(python), '-I', '-B', '-S', '-c', _PROBE,
         str(root.parent / 'request.json'), str(prefs), *(str(root / name) for name in writable)],
        cwd=scratch, env={'PATH': '/usr/bin:/bin', 'TMPDIR': str(scratch)},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=min(timeout, 10),
    )
    require(result.returncode == 0 and result.stdout.strip() == b'GUARD_OK',
            f'Не подтверждены ограничения процессов, чтения и записи (код {result.returncode}).')
    return [str(SANDBOX), '-p', profile, *command]


def result_field(options):
    """Keep the post-session tool check distinct from evidence of OS enforcement."""
    if options.get('guarded_tools'):
        return 'tool_guard'
    if options.get('review_batches'):
        return 'tool_check'
    return None


def confirmed(req, item):
    field = result_field(req)
    return field is not None and item.get(field) == 'passed'


def violation(facts, editing):
    allowed = set(READS)
    if editing:
        allowed.add('edit')
    if facts.get('permission_mode') != ('default' if editing else 'plan'):
        return 'Клиент не подтвердил требуемый режим разрешений.'
    if facts.get('nested_tool_events') or facts.get('tool_gaps') or facts['native']['started']:
        return 'Не подтверждены границы вызовов защищённой сессии.'
    for tool, outcomes in facts['tool_outcomes'].items():
        if 'ambiguous' in outcomes or (tool not in allowed and set(outcomes) != {'denied'}):
            return 'Зафиксирован неподтверждённый или посторонний вызов инструмента.'
    return None
