"""Session evidence and bounded recovery instructions for general assignments."""
import re
from dataclasses import dataclass
from pathlib import Path

from controller import Blocked, digest
from session_outcome import classify
from transport import plan_shell_refusal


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
    return SessionFailure(message, cause, instructions, receipt(role, log, result))


def advice(record):
    return '\n'.join(record.get('instructions', ())) if record else ''


def session_name(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z]+-[0-9a-f]{32}', value)
