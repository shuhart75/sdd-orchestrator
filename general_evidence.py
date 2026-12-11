"""Evidence explicitly attached to a saved step, separate from its verdict."""
import hashlib
import json
import re
import time

from controller import digest as file_digest, read, save
from platform_support import FileLock
from prior_context import redact

MAX_BYTES = 256_000
MAX_CONTEXT = 18_000


def step_binding(step):
    value = [step[key] for key in ('id', 'title', 'mode', 'check', 'depends_on')]
    if 'operation' in step:
        value.append(step['operation'])
    if 'operation_revision' in step:
        value.extend((step['operation_revision'], step['arguments']))
    if 'required_tools' in step:
        value.append({'required_tools': step['required_tools']})
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def attach(folder, key, name, content):
    if not isinstance(name, str) or not re.fullmatch(r'[^/\\\x00-\x1f]{1,160}', name):
        raise ValueError('Недопустимое имя файла.')
    if not isinstance(content, str) or not content.strip() or len(content.encode()) > MAX_BYTES:
        raise ValueError('Выберите текстовый отчёт размером до 256 КБ.')
    try:
        with FileLock(folder/'worker.lock'):
            if read(folder/'state.json')['status'] not in ('blocked', 'failed', 'stopped'):
                raise ValueError('Материалы можно добавить к остановленному поручению.')
            path = folder/'general-plan.json'
            plan = read(path)
            step = next((item for item in plan['steps'] if item['id'] == key), None)
            if step is None or step['status'] == 'done':
                raise ValueError('Выберите шаг, результат которого ещё проверяется.')
            digest = hashlib.sha256(content.encode()).hexdigest()
            binding = step_binding(step)
            filename = binding + '-' + digest + '.json'
            directory = folder/'general-evidence'
            if directory.is_symlink():
                raise ValueError('Недоступен каталог доказательств.')
            save(directory/filename, {'step':key, 'name':name, 'content':content,
                                     'binding':binding, 'sha256':digest, 'at':time.time()})
            step['attached_evidence'] = {'name':name, 'sha256':digest}
            step.pop('recovery', None)
            step.pop('recovery_note', None)
            save(path, plan)
    except BlockingIOError as exc:
        raise ValueError('Поручение ещё выполняется.') from exc
    return {'saved':True}


def report_context(content):
    if len(content) <= MAX_CONTEXT:
        return redact(content)[0]
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        value = None
    if isinstance(value, dict):
        scalars = {key:item for key, item in value.items() if not isinstance(item, (dict, list))}
        exchange = value.get('analytics_exchange')
        if isinstance(exchange, dict) and isinstance(exchange.get('source_merge'), dict):
            merge = exchange['source_merge']
            scalars['analytics_exchange'] = {'source_merge': {key: merge[key]
                for key in ('status', 'incoming', 'after') if isinstance(merge.get(key), str)}}
        return redact(json.dumps(scalars, ensure_ascii=False))[0][:MAX_CONTEXT]
    return redact(content)[0][:MAX_CONTEXT]


def attached_report(folder, step):
    attachment = step.get('attached_evidence')
    if not attachment:
        return []
    digest = attachment.get('sha256', '')
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('Не удалось проверить сохранённый отчёт.')
    binding = step_binding(step)
    path = folder/'general-evidence'/(binding + '-' + digest + '.json')
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Не удалось проверить сохранённый отчёт.')
    record = read(path)
    content = record['content']
    if (record['step'] != step['id'] or record['binding'] != binding
            or hashlib.sha256(content.encode()).hexdigest() != digest):
        raise ValueError('Отчёт изменился после прикрепления.')
    return [dict(source='файл оператора', name=record['name'], sha256=digest,
                 shortened=len(content) > MAX_CONTEXT, text=report_context(content))]


def capture_command_reports(log):
    """Keep JSON actually returned by an executed shell tool as evidence."""
    from general_workflows import CODA_COMMANDS
    from transport import _text

    path = log/'stdout.jsonl'
    if not path.is_file() or path.is_symlink():
        return None
    shell_calls, reports = {}, []
    with path.open(encoding='utf-8-sig', errors='replace') as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            message = event.get('message') if isinstance(event, dict) else None
            content = message.get('content') if isinstance(message, dict) else None
            for part in content if isinstance(content, list) else ():
                if not isinstance(part, dict):
                    continue
                if part.get('type') == 'tool_use' and part.get('name') in ('bash', 'run_shell_command'):
                    if isinstance(part.get('id'), str):
                        arguments = part.get('input')
                        command = arguments.get('command') if isinstance(arguments, dict) else None
                        directory = arguments.get('dir_path') if isinstance(arguments, dict) else None
                        shell_calls[part['id']] = (command if command in CODA_COMMANDS.values()
                                                   and directory in (None, '', '.') else None)
                if (part.get('type') != 'tool_result' or not isinstance(part.get('tool_use_id'), str)
                        or part['tool_use_id'] not in shell_calls):
                    continue
                command = shell_calls[part['tool_use_id']]
                if part.get('is_error') is True and not command:
                    continue
                raw = _text(part.get('content')).replace('\r\n', '\n').strip()
                if not raw.startswith('{'):
                    _, separator, raw = raw.partition('Output:\n')
                    if not separator:
                        continue
                    raw = raw.lstrip()
                if len(raw) > MAX_BYTES:
                    continue
                try:
                    report, end = json.JSONDecoder().raw_decode(raw)
                except (ValueError, RecursionError):
                    continue
                footer = raw[end:].strip()
                code = None
                if footer:
                    match = re.fullmatch(r'(?:Error: [^\n]*\n)?Exit Code: (\d{1,3})'
                                         r'(?:\nSignal: \(none\))?(?:\nProcess Group PGID: \d+)?', footer)
                    if match is None:
                        continue
                    code = int(match[1])
                if (part.get('is_error') is True and not code) or (not command and code not in (None, 0)):
                    continue
                if isinstance(report, dict):
                    item = {'tool_call':part['tool_use_id'], 'text':report_context(raw[:end]),
                            'shortened':end > MAX_CONTEXT}
                    if command:
                        item['command'] = command
                    if code is not None:
                        item['exit_code'] = code
                    reports = [entry for entry in reports if entry.get('command') != command]
                    reports.append(item)
    if not reports:
        return None
    target = log/'command-evidence.json'
    save(target, reports)
    return file_digest(target)


def for_step(folder, step, *, command=None):
    from general_recovery import session_name

    evidence = attached_report(folder, step)
    attempt = next((record for record in reversed(step.get('attempts', [])) if record['phase'] == 'write'), None)
    if not attempt or not attempt.get('command_evidence_sha256') or not session_name(attempt.get('session')):
        return evidence
    sessions = folder/'sessions'
    path = sessions/attempt['session']/'command-evidence.json'
    if any(item.is_symlink() for item in (path, path.parent, sessions)) or not path.is_file():
        raise ValueError('Отчёт предыдущей команды недоступен.')
    if file_digest(path) != attempt['command_evidence_sha256']:
        raise ValueError('Отчёт предыдущей команды отличается от сохранённого.')
    reports = read(path)
    selected = [report for report in reports if report.get('command') == command] if command else reports[-1:]
    return evidence + [dict(source='вывод команды', session=attempt['session'], **report) for report in selected]
