#!/usr/bin/env python3
"""Collect the latest Mac web startup without touching the running operation."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import tempfile


def read(path):
    if path.is_symlink():
        raise ValueError('Unexpected symbolic link')
    return json.loads(path.read_text(encoding='utf-8'))


def latest_operation(root):
    operations = []
    for folder in (root / 'operator-control').iterdir():
        if folder.is_symlink() or not re.fullmatch('[a-f0-9]{32}', folder.name):
            continue
        try:
            request = read(folder / 'request.json')
            if request.get('action') == 'new':
                operations.append((float(request['created_at']), folder))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not operations:
        raise ValueError('Операция «Новая работа» не найдена.')
    return max(operations)


def processes(folder):
    """Use argv to locate the worker, then export only known process roles."""
    output = subprocess.check_output(
        ['ps', '-axww', '-o', 'pid=,ppid=,etime=,%cpu=,state=,args='],
        text=True, errors='replace', timeout=10,
    )
    rows = [parts for line in output.splitlines() if len(parts := line.split(maxsplit=5)) == 6]
    workers = {row[0] for row in rows if 'operator_worker.py' in row[5] and str(folder) in row[5]}
    owned = set(workers)
    while descendants := {row[0] for row in rows if row[1] in owned} - owned:
        owned.update(descendants)
    result = []
    for pid, parent, elapsed, cpu, state, command in rows:
        if pid not in owned:
            continue
        program = Path(command.split()[0]).name
        role = 'web-worker' if pid in workers else (
            program if program in {'git', 'git-upload-pack', 'git-remote-https',
                                   'ssh', 'node', 'npm', 'python3', 'gigacode'} else 'child'
        )
        result.append(dict(role=role, elapsed=elapsed, cpu_percent=cpu, state=state))
    return result


def tail(path):
    if path.is_symlink() or not path.is_file():
        return ''
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 16384))
        return stream.read().decode('utf-8', 'replace')


def main():
    root = Path.home() / 'Library/Application Support/GigaCode SDD'
    created, operation = latest_operation(root)
    state_path = operation / 'state.json'
    state = read(state_path) if state_path.is_file() else {}
    log = tail(operation / 'worker.log')
    report = {
        'created_at': datetime.fromtimestamp(created, timezone.utc).isoformat(),
        'collected_at': datetime.now(timezone.utc).isoformat(),
        'status': state.get('status') if state.get('status') in {
            'queued', 'running', 'waiting', 'failed', 'stopped', 'succeeded',
        } else 'unknown',
        'phase': state.get('phase') if state.get('phase') in {
            'preparation', 'execution', 'finished',
        } else 'unknown',
        'has_question': bool(state.get('question')),
        'has_error': bool(state.get('error')),
        'has_run_config': bool(state.get('config')),
        'has_worker_output': bool(log),
    }
    try:
        report['processes'] = processes(operation)
    except (OSError, subprocess.SubprocessError):
        report['processes'] = 'unavailable'
    downloads = Path.home() / 'Downloads'
    downloads.mkdir(exist_ok=True)
    public = downloads / 'sdd-web-start-share.txt'
    public.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    with tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', dir=downloads, prefix='sdd-web-start-local-',
        suffix='.txt', delete=False,
    ) as local:
        detail = {key: state.get(key) for key in ('config', 'question', 'error', 'notice', 'messages')}
        local.write(json.dumps(detail, ensure_ascii=False, indent=2) + '\n\n' + log)
        print(local.name)
    print(public)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
