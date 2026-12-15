"""Project individual MCP outcomes from the controller's bound session journal."""
import hashlib
import json
import re

from browser_proof import page_url, same_page
from prior_context import redact
from transport import _text


MCP_NAME = re.compile(r'mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+')
SESSION_NAME = re.compile(r'(?:execution|research)-[a-f0-9]{32}')
MAX_VISIBLE_CALLS = 16
MAX_RESULT_CHARS = 1_200


NAV = 'mcp__playwright__browser_navigate'
SNAP = 'mcp__playwright__browser_snapshot'


def targets(value):
    text = ' '.join(value.get(key) or '' for key in ('title', 'description', 'check'))
    return list(dict.fromkeys(url.rstrip('.,)') for url in re.findall(r'https?://[^\s"<>«»]+', text)))


def explicit_navigation(value):
    text = ' '.join(value.get(key) or '' for key in ('title', 'description', 'check')).lower()
    return ('playwright' in text and re.search(r'\b(?:открой|открыть|open|navigate)\b', text)
            and not re.search(r"\b(?:не|never|not|don't|как|how to)\s+(?:откр|open|navigate)", text))


def requirements(step):
    required = list(step.get('required_tools', []))
    if not step.get('operation') and explicit_navigation(step):
        if NAV not in required:
            required.insert(0, NAV)
        if SNAP not in required[required.index(NAV)+1:]:
            required.append(SNAP)
    return required


def valid_requirements(names):
    return (isinstance(names, list) and 1 <= len(names) <= 12
            and all(isinstance(name, str) and MCP_NAME.fullmatch(name) for name in names))


def call_details(part):
    name = part.get('name')
    arguments = part.get('input')
    if name == 'tool_call' and isinstance(arguments, dict):
        name, arguments = arguments.get('name'), arguments.get('arguments')
    if not isinstance(name, str) or not MCP_NAME.fullmatch(name):
        return None
    details = {'tool': name}
    # Include the requested address, keeping other tool arguments private by default.
    if isinstance(arguments, dict) and isinstance(arguments.get('url'), str):
        url = arguments['url']
        details['requested_url'] = redact(url)[0][:MAX_RESULT_CHARS]
        if details['requested_url'] != url:
            details['address_hidden'] = True
    return details


def read_journal(path, expected_digest):
    """Return ordered, explicit results. Denials and ambiguous IDs cannot provide proof."""
    calls, returns, denied, ambiguous = {}, {}, set(), set()
    digest = hashlib.sha256()
    position = 0
    with path.open('rb') as stream:
        for number, raw in enumerate(stream, 1):
            digest.update(raw)
            try:
                event = json.loads(raw.decode('utf-8-sig'))
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict) or event.get('parent_tool_use_id') is not None:
                continue
            denials = event.get('permission_denials')
            for item in denials if isinstance(denials, list) else ():
                if isinstance(item, dict) and isinstance(item.get('tool_use_id'), str):
                    denied.add(item['tool_use_id'])
            message = event.get('message')
            content = message.get('content') if isinstance(message, dict) else None
            for part in content if isinstance(content, list) else ():
                if not isinstance(part, dict):
                    continue
                position += 1
                if part.get('type') == 'tool_use' and isinstance(part.get('id'), str):
                    key = part['id']
                    if not key.strip() or key in calls:
                        ambiguous.add(key)
                    details = call_details(part)
                    calls[key] = {**details, 'call_position': position} if details else None
                if part.get('type') == 'tool_result' and isinstance(part.get('tool_use_id'), str):
                    key = part['tool_use_id']
                    if key in returns:
                        ambiguous.add(key)
                        continue
                    if not calls.get(key):
                        continue
                    error = part.get('is_error')
                    excerpt = redact(_text(part.get('content')))[0][:MAX_RESULT_CHARS]
                    if calls[key]['tool'].startswith('mcp__playwright__browser_'):
                        actual = page_url(part.get('content'))
                        if actual:
                            calls[key]['page_url'] = redact(actual)[0][:MAX_RESULT_CHARS]
                            if calls[key]['page_url'] != actual:
                                calls[key]['address_hidden'] = True
                    returns[key] = {'line': number, 'result_position': position, 'status': 'failed' if error is True else
                                    'completed' if error is False and excerpt.strip() else 'unknown',
                                    'result': excerpt}
    if digest.hexdigest() != expected_digest:
        return None
    records = []
    keys = [*returns, *(key for key in calls if key not in returns)]
    for key in keys:
        if not calls[key]:
            continue
        item = {**calls[key], **returns.get(key, {'status': 'unknown'}), 'call': key}
        if key in ambiguous or key in denied:
            item['status'] = 'denied' if key in denied else 'unknown'
            item.pop('result', None)
        records.append(item)
    return records


def coverage(required, actions, urls=()):
    remaining = iter(required)
    wanted = next(remaining, None)
    previous = 0
    matched = []
    current = None
    index = 0
    for item in actions:
        if item['tool'] == NAV:
            current = None
            requested = item.get('requested_url')
            if (item.get('address_hidden') or item['status'] != 'completed' or not same_page(requested, item.get('page_url'))
                    or (urls and not same_page(requested, urls[index % len(urls)]))):
                continue
            current = requested
        elif item['tool'].startswith('mcp__playwright__browser_') and NAV in required:
            if item.get('address_hidden') or item['tool'].endswith('__browser_close') or (item.get('page_url')
                    and not same_page(current, item['page_url'])):
                current = None
            if not current:
                continue
        if (wanted and item['status'] == 'completed' and item['tool'] == wanted
                and item['call_position'] > previous):
            index += int(wanted == NAV)
            matched.append(item)
            wanted = next(remaining, None)
            previous = item['result_position']
    return matched, [wanted, *remaining] if wanted else []


def for_step(folder, step, binding, urls=()):
    phase = step.get('mode')
    attempt = next((item for item in reversed(step.get('attempts', []))
                    if item.get('phase') == phase), None)
    if not attempt or attempt.get('step_binding', binding) != binding:
        return None
    session = attempt.get('session')
    expected = attempt.get('events_sha256')
    if (not isinstance(session, str) or not SESSION_NAME.fullmatch(session)
            or session.partition('-')[0] != {'write':'execution', 'read':'research'}.get(phase)
            or not isinstance(expected, str) or not re.fullmatch('[a-f0-9]{64}', expected)):
        return None
    sessions = folder/'sessions'
    log = sessions/session
    path = log/'stdout.jsonl'
    if any(part.is_symlink() for part in (sessions, log, path)) or not path.is_file():
        return None
    records = read_journal(path, expected)
    if not records:
        return None
    required = requirements(step)
    matched, missing = coverage(required, records, urls or targets(step))
    matched_ids = {item['call'] for item in matched}
    other = [item for item in records if item['call'] not in matched_ids]
    visible = matched + other[-(MAX_VISIBLE_CALLS - len(matched)):]
    visible.sort(key=lambda item: item.get('line', float('inf')))
    return {'session': session, 'sha256': expected, 'actions': visible,
            'omitted_actions': len(records) - len(visible),
            'missing_required_tools': missing}
