"""Bounded observation of native GigaCode tasks. Never read commands from prose."""

import re
from collections import Counter

MAX_TASKS = 128
FINAL = {'completed', 'failed', 'stopped', 'cancelled', 'canceled'}
TOOLS = (
    'read_file',
    'grep_search',
    'list_directory',
    'glob',
    'tool_search',
    'exec',
    'run_shell_command',
    'agent',
    'edit',
    'write_file',
    'edit_file',
    'replace',
)


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,160}', value)


def obj(value):
    return value if isinstance(value, dict) else {}


def tool_name(name):
    return name if name in TOOLS else 'other'


class NativeTasks:
    """One CLI invocation. A launcher reply and a child notification are distinct."""

    def __init__(self):
        self.session = None
        self.calls = {}
        self.tasks = {}
        self.tools = Counter()
        self.gaps = set()
        self.peak = 0

    def observe(self, event):
        if event.get('parent_tool_use_id') or event.get('parent_call_id'):
            return
        kind = event.get('type')
        sid = event.get('session_id')
        if not identifier(sid):
            return
        if self.session is None:
            self.session = sid
        if self.session != sid:
            return
        if kind == 'system':
            subtype = event.get('subtype')
            if subtype in ('task_started', 'task_notification'):
                self._task(obj(event.get('data')), subtype)
            return
        parts = obj(event.get('message')).get('content')
        for part in parts if isinstance(parts, list) else ():
            if not isinstance(part, dict) or part.get('parent_tool_use_id'):
                continue
            if kind == 'assistant' and part.get('type') == 'tool_use':
                name, args = part.get('name'), obj(part.get('input'))
                if name == 'tool_call':
                    name, args = args.get('name'), obj(args.get('arguments'))
                self.tools[tool_name(name)] += 1
                if name == 'agent':
                    self._call(part.get('id'), args)
            elif kind == 'user' and part.get('type') == 'tool_result':
                key = part.get('tool_use_id')
                if identifier(key) and key in self.calls:
                    reply = 'error' if part.get('is_error') is True else 'returned'
                    if self.calls[key].setdefault('launch_reply', reply) != reply:
                        self.gaps.add('conflicting_reply')

    def _call(self, key, args):
        if not identifier(key) or len(self.calls) >= MAX_TASKS:
            self.gaps.add('invalid_call_or_capacity')
            return
        if key in self.calls:
            self.gaps.add('repeated_call_id')
            return
        self.calls[key] = {
            'number': len(self.calls) + 1,
            'explore': args.get('subagent_type') == 'Explore',
            'background': args.get('run_in_background') is True,
            'started': False,
        }

    def _task(self, data, subtype):
        key, task = data.get('tool_use_id'), data.get('task_id')
        if not identifier(key) or key not in self.calls:
            return  # Shell and other CLI tasks have their own notifications.
        if not identifier(task):
            self.gaps.add('invalid_task_id')
            return
        row = self.calls[key]
        if subtype == 'task_started':
            if self.tasks.get(task, key) != key or (row['started'] and task not in self.tasks):
                self.gaps.add('conflicting_start')
                return
            self.tasks[task] = key
            row['started'] = True
            self.peak = max(self.peak, self._outstanding())
            return
        if self.tasks.get(task) != key:
            self.gaps.add('unmatched_notification')
            return
        status = data.get('status')
        if not isinstance(status, str) or status not in FINAL:
            self.gaps.add('unknown_status')
            return
        if row.setdefault('status', status) != status:
            self.gaps.add('conflicting_notification')
            return
        for name in ('duration_ms', 'tool_uses'):
            value = obj(data.get('usage')).get(name)
            if type(value) is int and value >= 0:
                row[name] = value

    def _outstanding(self):
        return sum(r['started'] and 'status' not in r for r in self.calls.values())

    def summary(self):
        rows = list(self.calls.values())
        return {
            'attempted': len(rows),
            'launch_errors': sum(r.get('launch_reply') == 'error' for r in rows),
            'started': len(self.tasks),
            'outstanding': self._outstanding(),
            'peak_outstanding': self.peak,
            'notifications': dict(Counter(r['status'] for r in rows if 'status' in r)),
            'gaps': sorted(self.gaps),
        }
