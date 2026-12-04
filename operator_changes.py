"""Read-only comparisons of saved Git versions in an assignment."""
import os
import re
import subprocess
import tempfile

from controller import read
from workspace import _forbidden

COMMIT = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
DIFF_LIMIT = 160_000


def git_diff(work, base, head, *options, path=None, limit=DIFF_LIMIT):
    env = dict(os.environ)
    for key in list(env):
        if key.startswith('GIT_'):
            del env[key]
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0')
    args = ['git', '-C', str(work), '--literal-pathspecs', 'diff', '--no-ext-diff',
            '--no-textconv', '--no-color', '--no-renames', *options, base, head, '--']
    if path is not None:
        args.append(path)
    try:
        with tempfile.TemporaryFile() as output:
            subprocess.run(args, env=env, stdout=output, stderr=subprocess.DEVNULL,
                           check=True, timeout=8)
            output.seek(0)
            raw = output.read(limit + 1)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('Сохранённые версии недоступны для сравнения.') from exc
    return raw[:limit], len(raw) > limit


def changes(root, scope, path, expected_head):
    if not root:
        raise ValueError('Сравнение доступно для поручений по разработке.')
    work = root/'work'/'main'
    if not work.is_dir() or work.is_symlink() or work.parent.is_symlink():
        raise ValueError('Рабочая копия поручения недоступна.')
    config, state = read(root/'config.json'), read(root/'state.json')
    scope = scope or 'assignment'
    if scope == 'assignment':
        base, head = config.get('baseline'), state.get('main_head')
        from operator_workspace import Workspace
        accepted = Workspace.ready(root, state)
    else:
        record = state.get('integration', {}) if scope == 'integration' else state.get('tasks', {}).get(scope, {})
        if record.get('status') != 'done':
            raise ValueError('Изменения отдельного шага доступны после интеграции.')
        base, head = record.get('integration_base'), record.get('integrated_head')
        accepted = True
    if not all(isinstance(ref, str) and COMMIT.fullmatch(ref) for ref in (base, head)):
        raise ValueError('В этом запуске не сохранены версии для сравнения.')
    result = dict(base=base, head=head, accepted=accepted)
    if path is not None:
        if expected_head != head:
            raise ValueError('Версия изменилась. Обновите список файлов.')
        if not path or _forbidden(path, allow_input=True):
            raise ValueError('Файл недоступен для сравнения.')
        raw, truncated = git_diff(work, base, head, path=path)
        from prior_context import redact
        return dict(**result, text=redact(raw.decode('utf-8', 'replace'))[0], truncated=truncated)
    raw, truncated = git_diff(work, base, head, '--name-status', '-z')
    entries = raw.split(b'\0')[:-1]
    files = []
    for code, name in zip(entries[::2], entries[1::2]):
        try:
            file = name.decode('utf-8')
        except UnicodeDecodeError:
            continue
        if not _forbidden(file, allow_input=True):
            files.append(dict(path=file, status=code.decode('ascii')))
    return dict(**result, files=files[:500], truncated=truncated or len(files) > 500)
