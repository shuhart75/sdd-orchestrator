"""Per-attempt client facts. Neither the response text nor a tool result selects a model."""

import re
from collections import Counter

from native_agents import obj
from transport import tool_was_not_run

MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,159}')
TOOL = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,159}')
TOKEN_COUNTS = (
    'input_tokens', 'output_tokens', 'total_tokens', 'cache_read_input_tokens',
    'cache_creation_input_tokens', 'reasoning_tokens',
)


def _label(value, pattern=MODEL):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _parent(record):
    return record.get('parent_tool_use_id') or record.get('parent_call_id') or None


class Observations:
    """Follow root tools in stream order. Never include arguments, outputs or task text."""

    def __init__(self):
        self.calls = {}
        self.gaps = Counter()
        self.models = set()
        self.inits = []
        self.usage = None
        self.invalid_model = False
        self.nested = 0
        self.sessions = set()

    def event(self, event):
        kind = event.get('type')
        message = obj(event.get('message'))
        parts = message.get('content')
        if not _parent(event):
            session = event.get('session_id')
            if isinstance(session, str) and session.strip():
                self.sessions.add(session)
            if kind in ('system', 'assistant', 'result'):
                self._model(event)
                if kind == 'assistant':
                    self._model(message)
            if kind == 'system' and event.get('subtype') == 'init':
                self.inits.append({
                    'session': session,
                    'model': _label(event.get('model')),
                    'client_version': _label(event.get('qwen_code_version')),
                    'permission_mode': _label(event.get('permission_mode')),
                })
            if kind == 'result':
                usage = obj(event.get('usage'))
                self.usage = {
                    k: usage[k] for k in TOKEN_COUNTS
                    if type(usage.get(k)) is int and usage[k] >= 0
                } or None
        for part in parts if isinstance(parts, list) else ():
            if not isinstance(part, dict):
                continue
            call = kind == 'assistant' and part.get('type') == 'tool_use'
            if not call and not (kind == 'user' and part.get('type') == 'tool_result'):
                continue
            if _parent(event) or _parent(part):
                self.nested += 1
                continue
            key = part.get('id' if call else 'tool_use_id')
            if not isinstance(key, str) or not key:
                self.gaps['missing_id'] += 1
            elif call:
                self._call(key, part)
            elif key not in self.calls:
                self.gaps['unmatched_result'] += 1
            else:
                self._reply(self.calls[key], part)

    def _model(self, record):
        for field in ('model', 'model_id', 'modelId'):
            value = record.get(field)
            if value is None:
                continue
            if isinstance(value, dict):
                value = value.get('id') or value.get('name')
            if _label(value):
                self.models.add(value)
            else:
                self.invalid_model = True

    def _call(self, key, part):
        name = part.get('name')
        if name == 'tool_call':
            name = obj(part.get('input')).get('name')
        tool = _label(name, TOOL) or 'unknown'
        if key not in self.calls:
            self.calls[key] = {'tool': tool, 'outcome': 'pending'}
        elif self.calls[key]['tool'] != tool:
            self.calls[key].update(tool='unknown', outcome='ambiguous')
            self.gaps['conflicting_call'] += 1

    def _reply(self, row, part):
        if tool_was_not_run(part):
            outcome = 'denied'
        elif part.get('is_error'):
            outcome = 'error'
        else:
            outcome = 'returned'
        if row['outcome'] not in ('pending', outcome):
            self.gaps['conflicting_result'] += 1
            outcome = 'ambiguous'
        row['outcome'] = outcome

    def report(self, denials, requested=None):
        denied = {d.get('tool_use_id') for d in denials}
        tools = {}
        events = []
        for number, (key, call) in enumerate(self.calls.items(), 1):
            outcome = call['outcome']
            if key in denied:
                outcome = 'denied' if outcome in ('pending', 'error', 'denied') else 'ambiguous'
            counts = tools.setdefault(call['tool'], {})
            counts[outcome] = counts.get(outcome, 0) + 1
            events.append({'number': number, 'tool': call['tool'], 'outcome': outcome})
        init = self.inits[0] if len(self.inits) == 1 else {}
        actual = init.get('model')
        identity = 'unconfirmed'
        if (actual and not self.invalid_model and len(self.sessions) == 1
                and isinstance(init['session'], str) and init['session'] in self.sessions):
            if self.models != {actual} or (requested and requested != actual):
                identity = 'mismatch'
            else:
                identity = 'exact' if requested else 'observed'
        return {
            'model_requested': requested,
            'model': actual,
            'model_identity': identity,
            'client_version': init.get('client_version'),
            'permission_mode': init.get('permission_mode'),
            'usage': self.usage,
            'tool_events': events,
            'tool_outcomes': tools,
            'tool_gaps': dict(self.gaps),
            'nested_tool_events': self.nested,
        }
