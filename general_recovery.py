"""Session evidence and bounded recovery instructions for general assignments."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from controller import Blocked, digest, read
from session_outcome import classify
from transport import execution_result_usable, parse_events, plan_shell_refusal


@dataclass(frozen=True)
class SessionReply:
    text: str
    receipt: dict


class SessionFailure(ValueError):
    def __init__(self, message, cause, instructions, receipt):
        super().__init__(message)
        self.cause = cause
        self.instructions = instructions
        self.receipt = receipt


class AuditBlocked(Blocked):
    """Required audit still has no verdict after recovery."""


def receipt(role, log, result):
    evidence = {'session': log.name, 'role': role, 'terminal': bool(result.get('terminal_result')),
                'returncode': result.get('returncode'), 'errors': result.get('errors', [])[:20]}
    events = log/'stdout.jsonl'
    if events.is_file() and not events.is_symlink():
        evidence['events_sha256'] = digest(events)
        if result.get('launch_failed_before_start') is True and not events.stat().st_size:
            evidence['launch_failed_before_start'] = True
        if role == 'execution':
            from general_evidence import capture_command_reports
            report = capture_command_reports(log)
            if report:
                evidence['command_evidence_sha256'] = report
    return evidence


def failure(role, mode, log, result, message):
    # The development classifier is used for cause only. It grants no authority
    # to advance a general step or to repeat a command.
    event_path = result.get('events_path')
    cause = (classify(result, 'execute' if mode != 'plan' else 'review')['cause']
             if isinstance(event_path, str) and Path(event_path) == log/'stdout.jsonl' else
             'tool-permission' if result.get('permission_denials') else 'session')
    instructions = []
    if mode == 'plan':
        refused_by_plan = plan_shell_refusal(result, allow_other_shell_refusals=role == 'decision')
        if refused_by_plan:
            instructions.append('Используй файловые инструменты. Отклонённые команды не повторяй.')
        if refused_by_plan or (not result.get('permission_denials') and result.get('terminal_result')):
            corrections = result.get('read_call_corrections', [])
            if 'tool-name' in corrections:
                instructions.append('Выбери точное имя файлового инструмента из списка доступных вызовов.')
            if 'search-pattern' in corrections:
                instructions.append('Повтори поиск простым шаблоном без look-around или прочитай файл.')
            if 'directory-path' in corrections:
                instructions.append('Для list_directory передай параметр path.')
            if ('partial-search-timeout' in corrections and result.get('returncode') == 0
                    and not (result.get('timed_out') or result.get('cancelled'))):
                instructions.append('Поиск прервался и вернул частичные совпадения. Прочитай конкретный '
                                    'отчёт или сузь поиск точным путём, шаблоном или фильтром файлов. '
                                    'Подтверди, что найденный отчёт относится к проверяемой попытке.')
        if cause in ('timeout', 'context-limit', 'transport'):
            instructions.append('Используй сохранённые факты и повтори только незавершённое чтение.')
    evidence = receipt(role, log, result)
    if (role in ('execution', 'research') and cause in ('tool-permission', 'tool-errors')
            and event_path == str(log/'stdout.jsonl') and execution_result_usable(result)):
        evidence['completed_transport'] = True
    return SessionFailure(message, cause, instructions, evidence)


def advice(record):
    return '\n'.join(record.get('instructions', ())) if record else ''


def session_name(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z]+-[0-9a-f]{32}', value)


def refused_plan_shell_input(folder, attempt):
    """Find the single unexecuted shell call in a saved research receipt."""
    session = attempt.get('session')
    if (attempt.get('phase') != 'read' or attempt.get('role') != 'research'
            or attempt.get('terminal') is not True or attempt.get('returncode') != 0
            or not session_name(session) or not session.startswith('research-')):
        return None
    sessions = folder/'sessions'
    log = sessions/session
    events = log/'stdout.jsonl'
    status_file = log/'session-status.json'
    if any(path.is_symlink() for path in (sessions, log, events, status_file)):
        return None
    try:
        if attempt.get('events_sha256') != digest(events):
            return None
        status = read(status_file)
        if (status.get('role') != 'research' or status.get('outcome') != 'failed'
                or status.get('returncode') != 0 or status.get('timed_out') is not False
                or status.get('cancelled') is not False):
            return None
        result = dict(parse_events(events), returncode=0)
        denials = result['permission_denials']
        if len(denials) != 1 or not plan_shell_refusal(result):
            return None
        denial, = denials
        calls = []
        with events.open(encoding='utf-8-sig') as stream:
            for line in stream:
                if not line.strip():
                    continue
                message = json.loads(line).get('message')
                content = message.get('content') if isinstance(message, dict) else None
                for item in content if isinstance(content, list) else ():
                    if (isinstance(item, dict) and item.get('type') == 'tool_use'
                            and item.get('id') == denial['tool_use_id'] and item.get('name') == 'run_shell_command'):
                        calls.append(item.get('input'))
        return calls[0] if len(calls) == 1 and isinstance(calls[0], dict) else None
    except (OSError, ValueError, AttributeError):
        return None
