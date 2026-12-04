"""Read the bounded diagnostic summary and recorded run state for the observer."""
from datetime import datetime
import json
from pathlib import Path
import re

from compact_diagnostics import MAX_REPORT_BYTES
from operator_control import recorded_instance


def report_summary(path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError('Отчёт превышает размер компактной диагностики.')
    data = raw.decode('utf-8')
    offset = data.index('=== FILE ')
    # CHARS counts the producer's text before platform newline translation.
    if data[offset:data.index('\n',offset)].endswith('\r'):
        data = data.replace('\r\n','\n')
        offset = data.index('=== FILE ')
    sections = {}
    trailer = '\n=== END FILE ===\n\n'
    while offset < len(data):
        end = data.index('\n',offset)
        header = re.fullmatch(r'=== FILE (.+) CHARS ([0-9]+) ===',data[offset:end])
        if not header:
            raise ValueError('Не удалось прочитать заголовок раздела диагностики.')
        name = json.loads(header[1])
        start = end + 1
        end = start + int(header[2])
        if not data.startswith(trailer,end):
            raise ValueError('Раздел диагностики записан не полностью.')
        if name in ('summary.json','run/state.json'):
            sections[name] = json.loads(data[start:end])
        offset = end + len(trailer)
    summary = sections['summary.json']
    state = sections.get('run/state.json',{})
    if not isinstance(summary,dict) or not isinstance(state,dict):
        raise ValueError('Некорректная сводка диагностики.')
    problem = summary.get('error') or state.get('error')
    if not problem and state.get('status') == 'blocked':
        problem = 'В снимке запуск заблокирован.'
    return dict(run=summary['run'], at=datetime.fromisoformat(summary['created_at']).timestamp(),
                problem=str(problem)[:600] if problem else None, run_status=state.get('status'))


def attempt_started(task):
    """Use a recorded launch boundary, independent of recent status updates."""
    if not task['config']:
        return next((op.get('launched_at') or op.get('created_at', 0)
                     for op in task['operations'] if op.get('id') == task['id'] and op['action'] == 'new'), 0)
    root = Path(task['config']).parent
    starts = [recorded_instance(root).get('started_at') or 0]
    starts.extend(op.get('created_at', 0) for op in task['operations']
                  if op['action'] in ('new', 'resume', 'restart')
                  and (op['status'] in ('queued', 'waiting', 'running') or op.get('phase') == 'finished'))
    return max(starts)


def current_report(report, started):
    return (report.get('observed_at') or report['at']) >= started


def latest(task, monitor, previous):
    result = {}
    candidates = [previous['report']] if previous.get('report') else []
    ops = [op for op in task['operations'] if op['action'] == 'diagnostics']
    if ops:
        op = ops[0]
        result['collection'] = op['status']
        result['collection_at'] = op.get('created_at')
        if op['status'] == 'failed':
            result['issue'] = str(op.get('error') or 'Сбор диагностики завершился ошибкой.')[:600]
    sources = []
    run_id = task.get('id')
    if task['config']:
        root = Path(task['config']).parent
        run_id = root.name
        home = root.parent.parent if root.parent.name == 'runs' else root
        automatic = home/'diagnostics'/'latest-diagnostics.txt'
        if automatic.is_file():
            sources.append((automatic,None))
    completed = next((op for op in ops if op['status'] == 'succeeded' and op.get('artifact')),None)
    if completed:
        sources.append((Path(completed['artifact']),completed))
    for path, op in sources:
        def load(path):
            if op:
                monitor.workspace.server.actions.artifact(op['id'])
            return report_summary(path)
        try:
            summary = monitor.cached(path,load)
            if summary['run'] == run_id:
                if op and op.get('created_at'):
                    summary = dict(summary, observed_at=min(op['created_at'], summary['at']))
                candidates.append(summary)
            elif op:
                result['issue'] = 'Собранный отчёт относится к другому запуску.'
        except (OSError,ValueError,TypeError,KeyError):
            if op:
                result['issue'] = 'Не удалось проверить собранный диагностический отчёт.'
            # The default automatic file is shared between runs. Unbound
            # content cannot be attributed to this particular assignment.
    if candidates:
        result['report'] = max(candidates,key=lambda report:(report['at'], 'observed_at' in report))
    return result
