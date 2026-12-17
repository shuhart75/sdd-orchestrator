"""Check or register the local stdio server for one trusted GigaCode project."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from bootstrap import find_cli
from lead_store import require

NAME = 'sdd-lead'
SDD = Path(__file__).resolve().with_name('sdd')


def entry(project, run, control):
    args = [str(SDD), 'lead-mcp', '--project', str(project)]
    if run:
        args.append('--allow-run')
    if control:
        args.append('--allow-control')
    return {'command': sys.executable, 'args': args}


def probe(config):
    """Use only the generated command. Never run executables from project settings."""
    packets = [
        {'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-11-25', 'capabilities': {},
            'clientInfo': {'name': 'sdd-check', 'version': '1'},
        }},
        {'method': 'notifications/initialized'},
        {'id': 2, 'method': 'tools/list'},
    ]
    data = ''.join(json.dumps(dict(p, jsonrpc='2.0')) + '\n' for p in packets)
    out = subprocess.check_output(
        [config['command'], *config['args']], input=data, encoding='utf-8', timeout=30,
    )
    init, listing = [json.loads(line)['result'] for line in out.splitlines()]
    names = sorted(tool['name'] for tool in listing['tools'])
    expected = {'lead_status', 'lead_report', 'lead_inbox'}
    if '--allow-run' in config['args']:
        expected.add('lead_run')
    if '--allow-control' in config['args']:
        expected.update('lead_' + a for a in ('pause', 'resume', 'cancel', 'incident', 'message', 'answer'))
    if '--allow-run' in config['args'] and '--allow-control' in config['args']:
        from v2.mcp import NAMES
        expected.update(NAMES)
    require(init['serverInfo']['name'] == NAME and init.get('instructions') and sorted(expected) == names,
            'Сервер не подтвердил инструкции и ожидаемые инструменты.')
    return names


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'В настройках есть повторяющиеся ключи.')
    return result


def settings_path(project):
    require(project not in (Path.home().resolve(), Path(project.anchor)) and project.is_dir(),
            'Укажите корень отдельного доверенного проекта.')
    directory = project / '.gigacode'
    path = directory / 'settings.json'
    for item in (directory, path):
        require(not item.is_symlink() and item.resolve() == item, 'Ссылка в пути к настройкам.')
    require(not path.exists() or path.is_file(), 'Ожидался файл настроек GigaCode.')
    return path


def prepare(original, config):
    """Insert one field. Preserve existing bytes, including unknown settings and formatting."""
    if original is None:
        return (json.dumps({'mcpServers': {NAME: config}}, ensure_ascii=False, indent=2) + '\n').encode()
    text = original.decode('utf-8')
    obj = json.loads(text, object_pairs_hook=unique)
    require(isinstance(obj, dict) and isinstance(obj.get('mcpServers', {}), dict),
            'Ожидались настройки JSON с объектом mcpServers.')
    servers = obj.get('mcpServers', {})
    if NAME in servers:
        require(servers[NAME] == config, 'Имя sdd-lead занято другой конфигурацией. Проверьте настройки.')
        return original
    # Locate the opening brace of the top-level map or its mcpServers child.
    pos = text.index('{') + 1
    if 'mcpServers' in obj:
        decoder = json.JSONDecoder()
        for name in obj:
            _, end = decoder.raw_decode(text, text.index('"', pos))
            pos = text.index(':', end) + 1
            if name == 'mcpServers':
                pos = text.index('{', pos) + 1
                break
            _, pos = decoder.raw_decode(text, re.compile(r'\s*').match(text, pos).end())
        addition, target = {NAME: config}, servers
    else:
        addition, target = {'mcpServers': {NAME: config}}, obj
    field = json.dumps(addition, ensure_ascii=False)[1:-1]
    updated = text[:pos] + field + (',' if target else '') + text[pos:]
    obj.setdefault('mcpServers', {})[NAME] = config
    require(json.loads(updated, object_pairs_hook=unique) == obj, 'Не удалось сохранить прежние настройки.')
    return updated.encode()


def install(project, original, updated):
    path = settings_path(project)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
        settings_path(project)
        if original is None:
            os.link(temp, path)
        else:
            require(path.read_bytes() == original, 'Настройки изменились. Повторите проверку.')
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, default=Path.cwd(), help='Корень доверенного проекта')
    parser.add_argument('--allow-run', action='store_true', help='Выдача поручений на чтение')
    parser.add_argument('--allow-control', action='store_true', help='Управление и ответы на вопросы')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--check', action='store_true', help='Проверка без изменений (по умолчанию)')
    action.add_argument('--install', action='store_true', help='Добавить sdd-lead в настройки проекта')
    args = parser.parse_args()
    require(not os.environ.get('SDD_LEAD_CHILD'), 'Подключение из дочерней сессии запрещено.')
    project = args.project.resolve(strict=True)
    path = settings_path(project)
    config = entry(project, args.allow_run, args.allow_control)
    original = path.read_bytes() if path.exists() else None
    updated = prepare(original, config)
    names = probe(config)
    cli = find_cli()
    status = 'configured' if updated == original else 'available'
    if args.install and status == 'available':
        require(cli, 'GigaCode CLI не найден.')
        install(project, original, updated)
        status = 'installed'
    print(json.dumps(dict(project=str(project), settings=str(path), status=status,
                          gigacode_found=bool(cli), stdio=names), ensure_ascii=False))


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        main()
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
        sys.exit(str(exc) if type(exc) is ValueError else
                 'Проверьте путь, доступность stdio и формат JSON настроек проекта.')
