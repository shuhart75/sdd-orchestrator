"""Declare operator-selected, parameterized read operations for ordinary plans."""
import hashlib
import json
from pathlib import Path
import re
import sys

from controller import Blocked, read


NAME = re.compile(r'[a-z][a-z0-9_.-]{0,63}')
FIELD = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,63}')
SNAPSHOT = 'read-operation-entry.py'


def label(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 1000


def register_reads(directory, manifest_path, reserved):
    manifest_path = manifest_path.expanduser().resolve(strict=True)
    manifest = read(manifest_path)
    if (not isinstance(manifest, dict) or set(manifest) != {'version', 'script', 'operations'}
            or type(manifest['version']) is not int or manifest['version'] != 1):
        raise ValueError('Некорректный манифест операций чтения.')
    script = manifest['script']
    if not isinstance(script, str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.py', script):
        raise ValueError('Укажите файл Python рядом с манифестом операций чтения.')
    source = manifest_path.parent/script
    if source.is_symlink() or not source.is_file():
        raise ValueError('Недоступен адаптер операций чтения.')
    data = source.read_bytes()
    compile(data, str(source), 'exec')
    operations = manifest['operations']
    if not isinstance(operations, dict) or not 1 <= len(operations) <= 32:
        raise ValueError('Укажите от одной до 32 операций чтения.')
    registered = {}
    for name, operation in operations.items():
        if (not NAME.fullmatch(name) or name in reserved or not isinstance(operation, dict)
                or set(operation) != {'title', 'check', 'parameters'}
                or not all(label(operation[key]) for key in ('title', 'check'))):
            raise ValueError('Некорректное описание операции чтения.')
        params = operation['parameters']
        if not isinstance(params, dict) or len(params) > 16:
            raise ValueError('Некорректный список параметров операции чтения.')
        for key, pattern in params.items():
            if (not FIELD.fullmatch(key) or not isinstance(pattern, str) or not 0 < len(pattern) <= 256):
                raise ValueError('У каждого параметра требуется строковый шаблон.')
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError('Некорректный шаблон параметра ' + key + '.') from exc
        contract = {**operation, 'mode': 'read', 'script_sha256': hashlib.sha256(data).hexdigest()}
        revision = hashlib.sha256(json.dumps([name, contract], sort_keys=True).encode()).hexdigest()
        registered[name] = {**contract, 'revision': revision}
    (directory/SNAPSHOT).write_bytes(data)
    return registered


def validate_arguments(schema, arguments, *, dependencies=None):
    if not isinstance(arguments, dict) or set(arguments) != set(schema):
        raise ValueError('Передайте точный набор параметров операции чтения.')
    for key, pattern in schema.items():
        value = arguments[key]
        if dependencies is not None and isinstance(value, dict):
            if (set(value) == {'step', 'field'} and isinstance(value['step'], str)
                    and value['step'] in dependencies
                    and isinstance(value['field'], str) and FIELD.fullmatch(value['field'])):
                continue
        elif (isinstance(value, str) and len(value) <= 1024 and not any(ord(c) < 32 for c in value)
              and re.fullmatch(pattern, value)):
            continue
        raise ValueError('Недопустимое значение параметра ' + key + '.')


def invoke(registry, operation, config, arguments, project, assignments, cancel):
    from project_checks import run_command

    entry = registry.parent/SNAPSHOT
    if (entry.is_symlink() or not entry.is_file()
            or hashlib.sha256(entry.read_bytes()).hexdigest() != config['script_sha256']):
        raise Blocked('Изменился зарегистрированный адаптер операции ' + operation + '.')
    validate_arguments(config['parameters'], arguments)
    request = dict(version=1, operation=operation, arguments=arguments, assignments=str(assignments))
    receipt = run_command([sys.executable, '-I', '-S', '-B', '-X', 'utf8', str(entry)],
                          project, cancel, request=request, timeout=60)
    if receipt.get('reason') or receipt['exit_code'] != 0:
        return {**receipt, 'status': 'error', 'reason': receipt.get('reason', 'operation-exit')}
    try:
        result = json.loads(receipt['stdout'])
        if (not isinstance(result, dict) or set(result) != {'message', 'data'}
                or not label(result['message']) or not isinstance(result['data'], dict)):
            raise ValueError()
        json.dumps(result['data'], allow_nan=False)
    except (ValueError, RecursionError):
        return {**receipt, 'status': 'error', 'reason': 'operation-result-contract'}
    return {**receipt, 'status': 'passed', 'result': result['message'], 'data': result['data']}
