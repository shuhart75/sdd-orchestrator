"""Scoped project inventory and receipts for explicitly selected MCP reads."""
import json
import os
from pathlib import Path
import re

from controller import Blocked, relative
from read_advice import NAME, profile_key
from read_contract import MAX_BYTES, InvalidEvidence, require, sha, unique_fields
from workspace import _secret

TEXT = set('md txt rst json jsonl yaml yml toml csv tsv py js ts tsx java kt go rs sql xml ini properties sh'.split())
EXCLUDED = {'.git', '.codex', '.gigacode', '.ssh', 'node_modules', '__pycache__', 'vendor', 'third_party'}
MCP_NAME = re.compile(r'mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+')
MAX_NAMES = 512


def allowed(path):
    parts = path.parts
    return (not _secret(path.as_posix().lower())
            and all(not any(ord(c) < 32 for c in p) and ':' not in p and '\\' not in p
                    and p.casefold() not in EXCLUDED
                    and (not p.startswith('.') or p in ('.github', '.workspace-state'))
                    for p in parts))


def catalog(project, scopes):
    """List names only. Hidden state requires a named scope. Never follow links."""
    result = {}
    for scope in scopes:
        try:
            relative(scope)
        except Blocked as exc:
            raise ValueError('Укажите каталог внутри проекта.') from exc
        base = project / scope
        if (not allowed(Path(scope)) or base.resolve() != base or not base.is_dir()
                or any(p.is_symlink() for p in (base, *base.parents) if p.is_relative_to(project))):
            raise ValueError('Недоступный каталог исследования.')
        for root, dirs, files in os.walk(base):
            directory = Path(root)
            dirs[:] = sorted(d for d in dirs if d != '.workspace-state' and allowed(Path(d))
                             and not (directory / d).is_symlink() and (directory / d).resolve() == directory / d)
            for name in sorted(files):
                path = directory / name
                rel = path.relative_to(project)
                if (not allowed(rel) or len(rel.as_posix()) > 260
                        or path.suffix.lower()[1:] not in TEXT or path.is_symlink() or not path.is_file()):
                    continue
                size = path.stat().st_size
                if 0 < size <= MAX_BYTES:
                    result[rel.as_posix()] = size
                if len(result) > MAX_NAMES:
                    result.pop(rel.as_posix())
                    return result, True
    return result, False


def request_for(project, key, goal, scopes, tools, jobs, timeout, profile, advice):
    profile_key(profile)
    scopes = scopes or ['.']
    if (not goal.strip() or len(goal) > 8000 or not 1 <= jobs <= 3 or not 1 <= timeout <= 3600
            or len(scopes) > 32 or len(tools) > 16 or any(not MCP_NAME.fullmatch(t) for t in tools)
            or len(advice) > 3 or any(not NAME.fullmatch(t) for t in advice)):
        raise ValueError('Проверьте цель, инструменты и пределы запуска.')
    names, truncated = catalog(project, scopes)
    return dict(version=3, project=str(project), key=key, goal=goal, scopes=scopes, catalog=names,
                truncated=truncated, mcp_reads=tools, sources={}, jobs=jobs, timeout=timeout,
                profile=profile, advice=advice)


def tool_response(stream, expected, *, allow_lookup=False):
    """Match one root call and its original result. Never trust the model's transcription."""
    lookup = None
    lookup_id = None
    session = None
    call_id = None
    body = None
    for raw in stream.read_bytes().splitlines():
        if not raw.strip():
            continue
        event = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique_fields)
        require(isinstance(event, dict))
        if event.get('parent_tool_use_id') is None and 'session_id' in event:
            sid = event['session_id']
            require(isinstance(sid, str) and sid and (session is None or sid == session))
            session = sid
        message = event.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        for item in content if isinstance(content, list) else []:
            if not isinstance(item, dict) or item.get('type') not in ('tool_use', 'tool_result'):
                continue
            require(all(obj.get(key) is None for obj in (event, item)
                        for key in ('parent_tool_use_id', 'parent_call_id')))
            if item['type'] == 'tool_use':
                name, args = item.get('name'), item.get('input')
                if (allow_lookup and name == 'tool_search' and not lookup_id and not lookup
                        and not call_id and args == {'query': 'select:' + expected['name']}):
                    lookup = item.get('id')
                    require(isinstance(lookup, str) and lookup)
                    continue
                require(not lookup and item.get('id') != lookup_id)
                if name == 'tool_call' and isinstance(args, dict):
                    name, args = args.get('name'), args.get('arguments')
                require(call_id is None and name == expected['name']
                        and isinstance(item.get('id'), str) and item['id']
                        and json.dumps(args, sort_keys=True, allow_nan=False)
                        == json.dumps(expected['arguments'], sort_keys=True, allow_nan=False))
                call_id = item['id']
            else:
                if lookup and item.get('tool_use_id') == lookup:
                    require(item.get('is_error', False) is False)
                    lookup_id, lookup = lookup, None
                    continue
                require(call_id and body is None and item.get('tool_use_id') == call_id
                        and item.get('is_error', False) is False)
                body = item.get('content')
                if isinstance(body, list):
                    require(body and all(isinstance(v, dict) and v.get('type') == 'text'
                                         and isinstance(v.get('text'), str) for v in body))
                    body = '\n'.join(v['text'] for v in body)
                require(isinstance(body, str) and body.strip())
    require(body and call_id and not lookup)
    return call_id, body


def capture(stream, expected, *, event=None):
    call_id, body = tool_response(stream, expected)
    if event is not None:
        import read_original
        require(0 < len(body.encode()) <= MAX_BYTES)
        evidence = dict(call_id=call_id, stream_sha256=event['sha256'], session_hash=event['session_hash'])
        stamp = read_original.archive(stream.parent, expected, evidence, body.encode(), replay='seq' in event)
        if 'seq' in event:
            require(event.get('original_receipt') == stamp)
        else:
            event['original_receipt'] = stamp
            read_original.extraction(stream.parent, 'saved')
        try:
            value = extract(call_id, body)
        except ValueError as exc:
            if 'seq' not in event:
                read_original.extraction(stream.parent, 'failed', exc)
            raise
        if 'seq' not in event:
            read_original.extraction(stream.parent, 'validated')
        return value
    return extract(call_id, body)


def extract(call_id, body):
    require(body and len(body.encode()) <= MAX_BYTES and '\0' not in body)
    if re.search(r'<persisted-output>|output was too large|has_next[\x22\x27]*\s*:\s*true|'
                 r'\b(?:401 unauthorized|429 too many requests)\b|"(?:isError|is_error)"\s*:\s*true',
                 body, re.I):
        raise InvalidEvidence('Нужен полный успешный ответ инструмента.')
    return dict(id=call_id, sha256=sha(body.encode()), bytes=len(body.encode()), lines=body.splitlines())
