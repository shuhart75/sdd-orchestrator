"""Opt-in macOS process and file restrictions for disposable native edit sessions."""

import json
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


def _executable(cli):
    """Never start a shell wrapper. Normalize the common npm node shebang."""
    require(cli, 'Клиент GigaCode недоступен.')
    program = Path(cli).resolve(strict=True)
    with program.open('rb') as stream:
        header = stream.read(128)
    if header.startswith(b'#!'):
        node = shutil.which('node')
        require(
            header.splitlines()[0] == b'#!/usr/bin/env node' and node,
            'Защищённый запуск не поддерживает эту обёртку клиента.',
        )
        return [str(Path(node).resolve(strict=True)), str(program)]
    require(header[:4] in (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf'),
            'Неизвестный формат исполняемого файла GigaCode.')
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
    # Restrict data reads independently of the tool registry. The client still
    # needs system libraries, configuration and network access to its provider.
    runtime = ['/System', '/usr', '/dev', '/private/etc', '/opt/homebrew',
               '/Library/Apple', '/Library/Frameworks', '/private/preboot/Cryptexes',
               '/private/var/db/dyld', '/private/var/db/timezone']
    if Path(command[0]) == _interpreter():
        runtime.append(Path(sys.base_prefix).resolve())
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
        '(deny file-read-data)',
        f'(allow file-read-data (literal {_quote(command[0])}))',
        f'(allow file-read-data (literal {_quote(Path.home() / ".gigacode/settings.json")}))',
    ]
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
