"""Observe local reads in a disposable proposal copy. Never decide task acceptance."""

import unicodedata
from collections import Counter
from pathlib import Path


def _reason(content):
    # These labels describe a tool error. Never include the message in a report.
    if isinstance(content, list):
        content = ' '.join(
            p['text'] for p in content if isinstance(p, dict) and isinstance(p.get('text'), str)
        )
    text = content.casefold() if isinstance(content, str) else ''
    for label, fragments in (
        ('denied', ('permission denied', 'requires approval', 'access denied', 'not allowed')),
        (
            'absolute_path_required',
            (
                'must be absolute',
                'must be an absolute',
                'expected absolute',
                'absolute path is required',
                'requires an absolute path',
            ),
        ),
        ('not_found', ('file not found', 'enoent', 'root_not_found', 'no such file')),
        ('timeout', ('timed out', 'timeout')),
        ('invalid_range', ('out of range', 'exceeds file length')),
    ):
        if any(fragment in text for fragment in fragments):
            return label
    return 'other'


class CopyReads:
    """Associate calls with results in stream order within one root session."""

    def __init__(self, root, files, *, native=False, editor=False):
        self.native = native
        self.editor = editor
        self.names = {}
        for name in files:
            for path in (name, str(root / name)):
                self.names[unicodedata.normalize('NFC', path)] = name
        self.calls = {}
        self.duplicate = set()
        self.sequence = 0

    def event(self, event):
        if event.get('parent_call_id') or event.get('parent_tool_use_id'):
            return
        message = event.get('message')
        parts = message.get('content') if isinstance(message, dict) else None
        for part in parts if isinstance(parts, list) else []:
            if (
                not isinstance(part, dict)
                or part.get('parent_tool_use_id')
                or part.get('parent_call_id')
            ):
                continue
            self.sequence += 1
            if part.get('type') == 'tool_use' and event.get('type') == 'assistant':
                self._call(part)
            elif part.get('type') == 'tool_result' and event.get('type') == 'user':
                self._result(part)

    def _call(self, part):
        ident = part.get('id')
        if not isinstance(ident, str) or not ident:
            return
        if ident in self.calls:
            self.duplicate.add(ident)
            return
        tool = part.get('name')
        args = part.get('input')
        if self.native and tool == 'tool_call' and isinstance(args, dict):
            tool, args = args.get('name'), args.get('arguments')
        if tool not in ('read_file', 'grep_search', 'glob', 'list_directory'):
            if not self.editor:
                return
            if tool == 'tool_search':
                return
            if tool != 'edit':
                # An error or denial remains evidence, not a successful out-of-scope use.
                tool = 'outside_editor_scope'
        args = dict(args) if isinstance(args, dict) else {}
        raw = args.pop('file_path', None) or args.pop('path', None)
        if self.native and not raw:
            raw = args.pop('absolute_path', None)
        mode, name = 'unspecified', None
        if isinstance(raw, str) and raw:
            # Lexical lookup only. Do not probe paths supplied by the model.
            path = Path(raw)
            mode = 'absolute' if path.is_absolute() else 'relative'
            name = self.names.get(unicodedata.normalize('NFC', str(path)))
        self.calls[ident] = {
            'tool': tool,
            'file': name,
            'mode': mode,
            'start': self.sequence,
            'args': args,
            'result': 'pending',
        }

    def _result(self, part):
        ident = part.get('tool_use_id')
        if not isinstance(ident, str) or ident not in self.calls:
            return
        call = self.calls[ident]
        if call['result'] != 'pending':
            self.duplicate.add(ident)
            return
        call['end'] = self.sequence
        if part.get('is_error'):
            call.update(result='error', reason=_reason(part.get('content')))
        else:
            call['result'] = (
                'returned'
                if part.get('content') or call['tool'] in ('edit', 'outside_editor_scope')
                else 'empty'
            )

    def report(self, summary_file, diff_file=None, *, denials=()):
        counts = Counter()
        returned = Counter()
        failures = []
        waiting = {}
        delivery = 'unobserved'
        diff_read = False
        edits = []
        outside = []
        denied = {d.get('tool_use_id') for d in denials}
        for ident, call in self.calls.items():
            if call['tool'] == 'outside_editor_scope':
                if call['result'] == 'returned' and ident not in denied:
                    outside.append(ident)
                continue
            if call['tool'] == 'edit':
                outcome = 'ambiguous' if ident in self.duplicate else call['result']
                edits.append(
                    {
                        'tool_use_id': ident,
                        'file': call['file'],
                        'result': 'denied' if ident in denied else outcome,
                    }
                )
                continue
            if ident in self.duplicate:
                if call['tool'] == 'read_file':
                    counts['ambiguous'] += 1
                continue
            tool, name = call['tool'], call['file']
            if tool == 'read_file':
                counts[call['mode']] += 1
            if call['result'] == 'error':
                item = {
                    'tool_use_id': ident,
                    'tool': tool,
                    'file': name,
                    'mode': call['mode'],
                    'reason': call['reason'],
                }
                failures.append(item)
                if name:
                    waiting.setdefault((tool, name), []).append((call, item))
            elif call['result'] == 'returned' and name and ident not in denied:
                if tool == 'read_file':
                    returned[name] += 1
                if tool == 'read_file' and name == summary_file:
                    delivery = 'file'
                if tool == 'read_file' and name == diff_file:
                    diff_read = True
                for previous, item in waiting.get((tool, name), ()):
                    if (
                        previous['end'] < call['start']
                        and previous['args'] == call['args']
                        and 'later_result' not in item
                    ):
                        item['later_result'] = {'tool_use_id': ident, 'mode': call['mode']}
        result = {'read_file_paths': dict(counts), 'read_failures': failures}
        if self.native:
            result['read_returns'] = dict(returned)
        if self.editor:
            result['edit_calls'] = edits
            if outside:
                result['outside_editor_scope'] = outside
        if summary_file:
            result['summary_delivery'] = delivery
        if diff_file:
            result['diff_read_observed'] = diff_read
        return result
