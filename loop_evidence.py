"""Read-only projection of root actions, independent of exec result attribution."""
import json
from pathlib import Path
import re

from exec_observer import valid_id
from exec_reads import check, root, blocks, canonical
from policy import WRITE_ALLOW
from prior_context import redact
from read_contract import sha, unique_fields

# Textual analysis cannot authorize shell, edits, other sessions or unplanned MCP.
RESTRICTED = {name.casefold() for name in (*WRITE_ALLOW, 'bash', 'run_shell_command',
              'agent', 'create_sub_session', 'send_message', 'task_stop', 'tool_call')}


def describe(name, args, position):
    encoded = canonical(args)
    safe = {}
    if isinstance(args, dict):
        for field in ('file_path', 'path', 'dir_path', 'absolute_path', 'query', 'pattern', 'include'):
            value = args.get(field)
            if isinstance(value, str):
                safe[field] = redact(value)[0][:240]
    return dict(tool=name, parameters=safe, arguments_sha256=sha(encoded.encode()),
                position=position, outcome='unknown',
                restricted=name.casefold() in RESTRICTED or name.casefold().startswith('mcp__'))


def project(stream, expected, sid, interrupted, facts):
    """Match exec by exact source, ID and outcome. Concurrent auxiliary calls are independent."""
    by_code = {source: index for index, (source, _, _) in enumerate(expected)}
    parents, results, pending, used = {}, {}, {}, set()
    with Path(stream).open('rb') as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line, object_pairs_hook=unique_fields)
            except (UnicodeError, json.JSONDecodeError):
                if interrupted and not line.endswith(b'\n'):
                    break
                raise
            check(isinstance(event, dict) and event.get('session_id', sid) == sid, 'session_mismatch')
            for part in blocks(event):
                kind = part.get('type')
                if kind not in ('tool_use', 'tool_result'):
                    continue
                check(not any(v.get(k) for v in (event, part)
                              for k in ('parent_call_id', 'parent_tool_use_id')), 'unexpected_nested_call')
                if kind == 'tool_use':
                    key = part.get('id')
                    check(valid_id(key) and key not in used, 'ambiguous_call')
                    name, args = root(part)
                    check(isinstance(name, str) and re.fullmatch('[A-Za-z0-9_.:-]{1,256}', name), 'tool_name')
                    used.add(key)
                    if name == 'exec':
                        check(isinstance(args, dict) and set(args) == {'source'}
                              and isinstance(args['source'], str) and args['source'] in by_code, 'program_changed')
                        index = by_code[args['source']]
                        check(index not in parents, 'repeated_program')
                        parents[index] = key, args
                        pending[key] = None
                    else:
                        observation = describe(name, args, number)
                        pending[key] = observation
                        if name != 'tool_search' or args != {'query':'select:exec'}:
                            facts.append(observation)
                else:
                    key = part.get('tool_use_id')
                    check(valid_id(key) and key in pending, 'ambiguous_return')
                    observation = pending.pop(key)
                    if observation is None:
                        if part.get('is_error', False) is False:
                            results[key] = part.get('content')
                    else:
                        observation['outcome'] = 'error' if part.get('is_error') else 'returned'
                        body = canonical(part.get('content')).encode()
                        observation.update(result_bytes=len(body), result_sha256=sha(body))
    return parents, results
