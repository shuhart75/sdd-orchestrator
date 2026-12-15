"""Observe GigaCode code_mode telemetry. No authority to approve, cancel or retry."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time


MAX_LINE = 4 * 1024 * 1024
MAX_CALLS = 4096
DETAILS = 'exec-observations.json'


def obj(value):
    return value if isinstance(value, dict) else {}


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,256}', value)


def fingerprint(salt, value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'))
    return hashlib.sha256((salt + data).encode()).hexdigest()


class ExecObserver:
    """One attempt. Rebuilding from the two logs starts at zero and deduplicates by ID."""
    def __init__(self, folder, root=None):
        self.folder = folder
        self.root = root or Path.home()/'.gigacode'
        self.sid = self.path = self.identity = None
        self.offset = 0
        self.partial = self.skipping = False
        self.parents, self.children = {}, {}
        self.conflicts, self.gaps = set(), set()
        self.salt = secrets.token_hex(16)
        self.version = None
        self.ended = set()
        self.last = None
        self.tail = b''

    def observe(self, event):
        if event.get('parent_tool_use_id') or event.get('parent_call_id'):
            return
        sid = event.get('session_id')
        if isinstance(sid, str) and re.fullmatch('[A-Za-z0-9_-]{1,100}', sid):
            if self.sid and self.sid != sid:
                self.gaps.add('session_conflict')
            else:
                self.sid = sid
        parts = obj(event.get('message')).get('content')
        if event.get('type') in ('tool_use', 'tool_result'):
            parts = [event]
        for part in parts if isinstance(parts, list) else ():
            if not isinstance(part, dict) or part.get('parent_tool_use_id'):
                continue
            key = part.get('id')
            name, args = part.get('name'), obj(part.get('input'))
            if name == 'tool_call':
                name, args = args.get('name'), obj(args.get('arguments'))
            if part.get('type') == 'tool_use' and name == 'exec':
                if not valid_id(key) or len(self.parents) >= MAX_CALLS:
                    self.gaps.add('parent_id')
                    continue
                signature = fingerprint(self.salt, args)
                if self.parents.setdefault(key, signature) != signature:
                    self.conflicts.add(key)
                    self.gaps.add('parent_conflict')
            if part.get('type') == 'tool_result' and valid_id(part.get('tool_use_id')):
                if part['tool_use_id'] in self.parents:
                    self.ended.add(part['tool_use_id'])

    def locate(self, final):
        if self.root.is_symlink() or self.root.resolve() != self.root:
            self.gaps.add('unsafe_root')
            return
        paths = set()
        for prefix in ('projects/*/', 'projects/*/chats/', 'tmp/*/chats/', 'sessions/'):
            paths.update(self.root.glob(prefix + self.sid + '.jsonl'))
        if final and not paths:
            paths.update(self.root.rglob(self.sid + '.jsonl'))
        if len(paths) > 1:
            self.gaps.add('ambiguous_journal')
        elif paths:
            self.path = paths.pop()

    def ingest(self, event):
        if not isinstance(event, dict) or event.get('sessionId') != self.sid:
            self.gaps.add('foreign_session')
            return
        if 'version' in event:
            if event['version'] != '26.11.141':
                self.gaps.add('unknown_version')
            else:
                self.version = event['version']
        u = obj(obj(event.get('systemPayload')).get('uiEvent'))
        if u.get('source') != 'code_mode':
            return
        parent, key = u.get('parent_call_id'), u.get('call_id')
        name, args = u.get('function_name'), u.get('function_args')
        status = u.get('status')
        if (u.get('event.name') != 'qwen-code.tool_call' or not valid_id(parent)
                or not valid_id(key) or not valid_id(name) or not isinstance(args, dict)
                or status not in ('success', 'error')
                or ('success' in u and u['success'] is not (status == 'success'))):
            self.gaps.add('unknown_format')
            return
        entry = dict(parent=parent, tool=name, arguments_hash=fingerprint(self.salt, args), status=status)
        if key in self.children:
            if any(self.children[key][k] != v for k, v in entry.items()):
                self.gaps.add('child_conflict')
                self.conflicts.add(key)
        elif len(self.children) >= MAX_CALLS:
            self.gaps.add('capacity')
        else:
            stamp = event.get('timestamp')
            entry.update(observed_at=time.time(), before_parent_end=parent not in self.ended,
                         timestamp=stamp if isinstance(stamp, (int, float)) or
                         isinstance(stamp, str) and re.fullmatch(r'[\d.:+TZ-]{1,40}', stamp) else None)
            self.children[key] = entry

    def read(self, final):
        if not self.path:
            self.locate(final)
        path = self.path
        if not path:
            return
        if path.resolve() != path or not path.is_file():
            self.gaps.add('journal_unavailable')
            return
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            stream.seek(self.offset - len(self.tail))
            if self.identity and (identity != self.identity or stat.st_size < self.offset
                                  or stream.read(len(self.tail)) != self.tail):
                self.gaps.add('journal_changed')
                return
            self.identity = identity
            stream.seek(self.offset)
            limit = self.offset + (128 if final else 4) * 1024 * 1024
            while self.offset < limit:
                raw = stream.readline(MAX_LINE + 1)
                if len(raw) > MAX_LINE or self.skipping:
                    self.gaps.add('oversize')
                    self.skipping = not raw.endswith(b'\n')
                elif not raw.endswith(b'\n'):
                    self.partial = bool(raw)
                    break
                else:
                    self.partial = False
                    try:
                        self.ingest(json.loads(raw))
                    except (ValueError, RecursionError):
                        self.gaps.add('invalid_line')
                self.offset += len(raw)
                self.tail = raw[-64:]
            if final and stat.st_size > self.offset and not self.partial:
                self.gaps.add('backlog')

    def poll(self, final=False):
        if not self.parents and 'parent_id' not in self.gaps:
            return None
        if self.sid and 'session_conflict' not in self.gaps:
            try:
                self.read(final)
            except (OSError, RuntimeError, ValueError):
                self.gaps.add('journal_unavailable')
        gaps = self.gaps.copy()
        if not self.sid:
            gaps.add('missing_session')
        if not self.identity:
            gaps.add('missing_journal')
        elif not self.version:
            gaps.add('unknown_version')
        if self.partial:
            gaps.add('partial_line')
        linked = {k: v for k, v in self.children.items() if v['parent'] in self.parents
                  and v['parent'] not in self.conflicts and k not in self.conflicts}
        if len(linked) < len(self.children):
            gaps.add('unlinked')
        if final and set(self.parents) - {v['parent'] for v in linked.values()}:
            gaps.add('no_children_observed')
        summary = dict(parents=len(self.parents), observed=len(linked),
                       errors=sum(v['status'] == 'error' for v in linked.values()),
                       gaps=sorted(gaps), details=DETAILS)
        state = (self.offset, summary, len(self.ended), len(self.children))
        if state != self.last:
            try:
                self.save(dict(schema=1, session=self.sid, attempt=self.folder.name, version=self.version,
                               offset=self.offset, salt=self.salt, parents=self.parents, calls=self.children,
                               linked=list(linked), ended=sorted(self.ended), summary=summary))
                self.last = state
            except OSError:
                summary = dict(summary, details=None, gaps=sorted(gaps | {'storage'}))
        return summary

    def save(self, value):
        with tempfile.NamedTemporaryFile(mode='w', dir=self.folder, delete=False) as stream:
            json.dump(value, stream)
        Path(stream.name).replace(self.folder/DETAILS)
