"""Private evidence for native readers. CLI output text is never a path or a command."""

import json
import os
import stat
import unicodedata
from collections import Counter
from pathlib import Path

from controller import digest, save
from managed_reads import checked
from native_agents import obj, tool_name

MAX_JOURNAL = 16 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024


def archive_path(folder, number):
    if type(number) is not int or number <= 0:
        raise ValueError('Проверьте номер исполнителя.')
    return checked(folder / f'child-{number}.json')


def _directory(sid):
    # GigaCode encodes project paths differently across versions. Use only a
    # unique session directory at the known depth. Never follow output_file.
    projects = Path.home() / '.gigacode' / 'projects'
    if projects.resolve() != projects or not projects.is_dir():
        return None
    matches = []
    for base in projects.iterdir():
        path = base / 'subagents' / sid
        if path.resolve() == path and path.is_dir():
            matches.append(path)
    return matches[0] if len(matches) == 1 else None


def _read(path, budget):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path:
        raise ValueError('unsafe')
    if info.st_size > min(MAX_JOURNAL, budget):
        raise ValueError('size')
    with path.open('rb') as source:
        if not os.path.samestat(info, os.fstat(source.fileno())):
            raise ValueError('changed')
        raw = source.read(info.st_size + 1)
        if len(raw) != info.st_size:
            raise ValueError('changed')
    return raw


def _extract(raw, names):
    """Keep tool returns and public messages locally. Export only bounded metadata."""
    records, calls, counts, files = [], {}, Counter(), set()
    replies = errors = unknown = 0
    answer = ''
    for line, data in enumerate(raw.splitlines(), 1):
        try:
            event = json.loads(data)
        except (ValueError, RecursionError):
            unknown += 1
            continue
        if not isinstance(event, dict):
            unknown += 1
            continue
        kind = event.get('type')
        msg = obj(event.get('message'))
        parts = msg.get('parts') or msg.get('content')
        public = []
        for part in parts if isinstance(parts, list) else ():
            if not isinstance(part, dict) or part.get('thought') or part.get('type') == 'thinking':
                continue
            use = obj(part.get('functionCall')) or (part if part.get('type') == 'tool_use' else {})
            result = obj(part.get('functionResponse')) or (
                part if part.get('type') == 'tool_result' else {}
            )
            if use and kind == 'assistant':
                name = use.get('name')
                args = obj(use.get('args')) or obj(use.get('input'))
                if name == 'tool_call':
                    name, args = args.get('name'), obj(args.get('arguments'))
                tool = tool_name(name)
                counts[tool] += 1
                key = use.get('id')
                if isinstance(key, str) and key:
                    calls[key] = line if key not in calls else None
                target = args.get('file_path') or args.get('path') or args.get('absolute_path')
                label = (
                    names.get(unicodedata.normalize('NFC', target))
                    if isinstance(target, str)
                    else None
                )
                if label and tool == 'read_file':
                    files.add(label)
                records.append({'line': line, 'tool': tool, 'file': label})
            elif result and kind in ('user', 'tool_result'):
                ref = result.get('id') or result.get('tool_use_id')
                link = calls.get(ref) if isinstance(ref, str) else None
                output = result.get('response', result.get('content'))
                error = result.get('is_error') is True or 'error' in obj(output)
                replies += int(link is not None)
                errors += int(error)
                records.append({'line': line, 'reply_to': link, 'error': error, 'output': output})
            elif kind == 'assistant' and isinstance(part.get('text'), str):
                public.append(part['text'])
        if kind == 'result' and isinstance(event.get('result'), str):
            public = [event['result']]
        if public and ''.join(public).strip():
            answer = '\n'.join(public)
            records.append({'line': line, 'text': answer})
    return {'records': records, 'answer': answer}, {
        'tools': dict(counts),
        'read_files': sorted(files),
        'matched_replies': replies,
        'tool_errors': errors,
        'unparsed_lines': unknown,
        'answer_chars': len(answer),
    }


def capture(tasks, folder, root, files):
    """A missing observation is a gap for the reviewer. Never repeat a read here."""
    names = {}
    for name in files or ():
        for target in (name, str(root / name)):
            names[unicodedata.normalize('NFC', target)] = name
    directory = None
    if tasks.tasks:
        try:
            directory = _directory(tasks.session)
        except (OSError, RuntimeError):
            pass
    budget = MAX_TOTAL
    for task, key in tasks.tasks.items():
        row = tasks.calls[key]
        row['journal'] = 'unavailable'
        if directory is None:
            continue
        try:
            raw = _read(directory / f'agent-{task}.jsonl', budget)
            budget -= len(raw)
            record, summary = _extract(raw, names)
            target = archive_path(folder, row['number'])
            save(target, record)
            row.update(summary, archive=digest(target), journal='saved')
        except (OSError, ValueError, RecursionError, RuntimeError):
            continue
    return dict(tasks.summary(), tools=dict(tasks.tools), children=list(tasks.calls.values()))
