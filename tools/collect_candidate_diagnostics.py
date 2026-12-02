#!/usr/bin/env python3
"""Collect complete candidate checkpoints into one local UTF-8 report."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import tempfile


def read_candidates(run_dir, cycle_prefix):
    cycles = run_dir / 'execution-cycles'
    if cycles.is_symlink() or not cycles.is_dir():
        raise ValueError(f'Каталог циклов недоступен: {cycles}')
    matches = sorted(
        path for path in cycles.iterdir()
        if path.name.startswith(cycle_prefix) and re.fullmatch('[a-f0-9]{64}', path.name)
        and not path.is_symlink() and path.is_dir()
    )
    if len(matches) != 1:
        raise ValueError(f'По префиксу {cycle_prefix} найдено циклов: {len(matches)}')

    cycle = matches[0]
    candidates = []
    for slot in sorted(cycle.iterdir()):
        if not re.fullmatch('[a-f0-9]{16}', slot.name) or slot.is_symlink() or not slot.is_dir():
            continue
        path = slot / 'candidate.json'
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        name = path.relative_to(run_dir).as_posix()
        try:
            content = data.decode('utf-8')
            if not isinstance(json.loads(content), dict):
                raise ValueError('ожидался объект JSON')
        except ValueError as exc:
            raise ValueError(f'Не удалось прочитать {name}: {exc}') from exc
        candidates.append((name, hashlib.sha256(data).hexdigest(), content))
    if not candidates:
        raise ValueError(f'В цикле {cycle.name} нет файлов candidate.json')
    return cycle.name, candidates


def write_report(downloads, run_name, cycle, candidates):
    downloads.mkdir(parents=True, exist_ok=True)
    collected_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    temporary = tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', newline='', dir=downloads,
        prefix=f'sdd-candidates-{run_name}-', suffix='.tmp', delete=False,
    )
    path = Path(temporary.name)
    destination = path.with_suffix('.txt')
    try:
        with temporary as report:
            report.write('SDD Orchestrator. Исходные записи вариантов (UTF-8)\n')
            report.write(f'Запуск {run_name}\nЦикл {cycle}\nВремя сбора {collected_at}\n\n')
            for name, digest, content in candidates:
                report.write(f'SHA-256 {digest}\n')
                report.write(f'=== FILE "{name}" CHARS {len(content)} ===\n')
                report.write(content)
                report.write('\n=== END FILE ===\n\n')
        path.replace(destination)
    finally:
        path.unlink(missing_ok=True)
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Собрать candidate.json одного цикла в текстовый отчёт в ~/Downloads.'
    )
    parser.add_argument('run_dir', type=Path, help='каталог сохранённого запуска')
    parser.add_argument('cycle', help='хеш цикла исполнения или его однозначный префикс')
    args = parser.parse_args(argv)
    if not re.fullmatch('[a-f0-9]{1,64}', args.cycle):
        parser.error('Укажите хеш цикла исполнения или его шестнадцатеричный префикс.')
    run_dir = args.run_dir.expanduser()
    try:
        cycle, candidates = read_candidates(run_dir, args.cycle)
        destination = write_report(Path.home() / 'Downloads', run_dir.name, cycle, candidates)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')
    print(destination)


if __name__ == '__main__':
    main()
