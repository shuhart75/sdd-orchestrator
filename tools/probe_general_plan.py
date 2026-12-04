"""Test three read-only GigaCode calls in Plan mode and save a small text report."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bootstrap import find_cli
from transport import plan_shell_refusal, run_session


GIT_STATUS = 'git --no-optional-locks status --short --branch --ignore-submodules=all'
PROBES = (
    ('Файловый инструмент', 'list_directory', None),
    ('Одна команда Git', 'run_shell_command', GIT_STATUS),
    ('Составная команда', 'run_shell_command', 'ls -d . && ' + GIT_STATUS),
)


def proposed_command(path, call_id):
    with path.open('r', encoding='utf-8-sig', errors='replace') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get('message'), dict):
                continue
            content = row['message'].get('content')
            for item in content if isinstance(content, list) else ():
                if isinstance(item, dict) and item.get('type') == 'tool_use' and item.get('id') == call_id:
                    arguments = item.get('input')
                    return arguments.get('command') if isinstance(arguments, dict) else None
    return None


def probe(cli, repo, log, tool, command):
    action = (f'Вызови run_shell_command с точным значением command: {command}'
              if command else 'Вызови list_directory для текущего каталога.')
    prompt = (
        'Это диагностическая проверка в режиме планирования. '
        f'{action} Сделай ровно один вызов. Не изменяй файлы, не обращайся к внешним ресурсам. '
        'После результата инструмента заверши ответ. Если инструмент отклонён, заверши ответ сразу.'
    )
    result = run_session([cli], repo, prompt, log, approval_mode='plan', timeout_seconds=60)
    if result.get('timed_out'):
        return 'тайм-аут'
    if result['returncode'] != 0 or not result['terminal_result']:
        return 'сессия CLI не завершилась штатно'
    calls = result['tool_calls']
    if len(calls) != 1 or next(iter(calls.values())) != tool:
        return 'CLI не вызвал ровно один запрошенный инструмент'
    call_id = next(iter(calls))
    if command and proposed_command(Path(result['events_path']), call_id) != command:
        return 'CLI передал другую команду'
    if plan_shell_refusal(result):
        return 'Plan заблокировал вызов'
    if result['permission_denials']:
        return 'отказ в доступе, другая причина'
    returned = [item for item in result['tool_results'] if item['tool_use_id'] == call_id]
    if result['ok'] and len(returned) == 1 and returned[0]['is_error'] is not True and returned[0]['has_content']:
        return 'инструмент вернул результат'
    return 'успешный результат инструмента не подтверждён'


def version(cli):
    try:
        result = subprocess.run([cli, '--version'], capture_output=True, text=True, timeout=10)
        match = re.search(r'\b\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?\b', result.stdout)
        if result.returncode == 0 and match:
            return match[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return 'не определена'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    args = parser.parse_args()
    repo = args.repo.expanduser().resolve()
    if not repo.is_dir() or not (repo/'.git').exists():
        parser.error('Укажите корневую папку Git-проекта.')
    cli = find_cli()
    if not cli:
        parser.error('GigaCode не найден. Запустите скрипт в терминале, где работает gigacode.')
    lines = [f'GigaCode {version(cli)}, {platform.system()} {platform.release()}, режим plan',
             'Результаты вызовов инструментов', '']
    with tempfile.TemporaryDirectory(prefix='sdd-plan-probe-') as directory:
        for index, (label, tool, command) in enumerate(PROBES, 1):
            print(f'[{index}/{len(PROBES)}] {label}', flush=True)
            outcome = probe(cli, repo, Path(directory)/str(index), tool, command)
            lines.append(f'{label} · {outcome}')
    downloads = Path.home()/'Downloads'
    downloads.mkdir(exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=downloads,
                                     prefix=f'sdd-plan-probe-{stamp}-', suffix='.txt', delete=False) as report:
        report.write('\n'.join(lines) + '\n')
    print(report.name)


if __name__ == '__main__':
    main()
