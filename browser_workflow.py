"""Delegate reproducible UI checks to execution, retaining independent acceptance."""
from contextlib import contextmanager
import hashlib
from browser_proof import page_url, same_page, png_valid
import json
from pathlib import Path
import re
import time
from urllib.parse import urljoin, urlsplit

PROTOCOL = 1
INSTRUCTIONS = '''
AUTONOMOUS_BROWSER_CHECKS:
For UI work, discover the installed Playwright MCP tools and inspect the actual running test
application yourself. Use the declared test stand and isolated test records. Browser tool approval
is not permission to alter production data. Do not send the operator your routine test checklist.
If a stand is unavailable, request its normal managed service/prerequisite first. Do not rebuild a
frozen artifact. Respect actual tool denials; never bypass them with shell or unsafe browser code.
Consult tool schemas before calls. Save screenshots inside this candidate's declared evidence paths,
not Downloads or another workspace. For browser_take_screenshot include scale="css", type="png"
and an explicit filename. Close your own browser when finished; do not stop application services.
Record a readable browser-checks.md alongside evidence: actual URL, build/manifest identity and how
it was verified, requirement, preconditions, each action, expected and observed result, screenshot
paths, failures and remaining limitations. A page load, screenshot or CLI exit code alone is not
proof of a scenario. Exercise existing required scenarios with permitted browser actions; preserve
application behavior, API contracts, business wording, and the agreed feature scope.
For UI changes, capture before/after at the normal desktop size and a narrower viewport. Inspect
readability, clipped identifiers/text, table column sizing and horizontal scrolling, primary action
visibility, hierarchy/spacing/contrast, loading/empty/error states and keyboard focus.
Compare page insets, vertical gaps, content alignment and density against the recorded project
layout basis at each viewport; record source rule/token, observed mismatch and disposition.
If no authoritative guide exists, distinguish consistency with reference screens from assumptions.
Fix observed layout defects within the task scope, then repeat checks. Do not redesign solely on preference or
invent product requirements. Include concrete visual findings and their disposition in the report.
Delegated browser checks are mandatory work, not human answers or waivers. Prior manual fallback
caused by missing tooling does not by itself require another human test now that tools are available.
Human business decisions remain human decisions. If a current attempt fails for a real access or
environment limitation, explain the precise failed operation and evidence in an operator question.
'''
REVIEW = '''
BROWSER_REVIEW: inspect the pinned browser report, scenario results and screenshot artifacts.
Check build identity and requirement coverage, not just tool success. Review visual findings and
before/after evidence for changed UI; if your tools cannot inspect images, state that limitation.
Missing feasible browser proof or fixable UI defects are changes for the executor, not a request
that the operator repeat the tests. Genuine external decisions/access limitations remain blocked.
Do not launch browsers or touch the live stand from the immutable review session.
'''


def enabled(root):
    path = Path(root)/'browser-automation.json'
    if not path.is_file() or path.is_symlink():
        return False
    return json.loads(path.read_text()).get('enabled') is True


def activate(runner):
    from controller import save
    import operator_questions as questions
    path = runner.root/'browser-automation.json'
    desired = runner.cfg.get('browser_automation', True)
    if type(desired) is not bool:
        raise ValueError('browser_automation must be a boolean')
    if not path.exists() or enabled(runner.root) != desired:
        save(path, {'protocol': PROTOCOL, 'enabled': desired})
    if desired:
        for question in questions.questions(runner.root, pending_only=True):
            delegate(runner.root, question)


def verification_context(root, question):
    """Use explicit task/topic lineage, never classify business prose by keywords."""
    if question.get('manual_check'):
        return {'check': question['manual_check'], 'source_question': question['id']}
    import operator_questions as questions
    related = [q for q in questions.questions(root) if q.get('manual_check')
               and all(q.get(k) == question.get(k) for k in ('binding', 'task', 'topic'))
               and q.get('created_at', 0) <= question.get('created_at', 0)]
    if not related:
        return None
    source = max(related, key=lambda q: (q.get('created_at', 0), q['id']))
    return {'check': source['manual_check'], 'source_question': source['id'],
            'followup': (question.get('requests') or [{}])[-1].get('question', question['question']),
            'requests': question.get('requests', []),
            'rule': 'Earlier checklist is context, not a current verdict. Read the follow-up and current '
                    'scenario before testing; verify current build/preconditions. Preserve previous '
                    'human observations. Do not claim the old expectations or answers prove this check.'}


def delegate(root, question):
    from controller import save
    import operator_questions as questions
    if not enabled(root) or question.get('answer') or question.get('resolved') or question.get('action'):
        return False
    context = verification_context(root, question)
    if context is None:
        return False
    with questions.locked(root) as folder:
        if any((folder/(question['id']+suffix)).exists() for suffix in ('-answer.json', '-resolved.json')):
            return False
        path = folder/(question['id']+'-automation.json')
        if not path.exists():
            save(path, {'status': 'assigned', 'assigned_at': time.time(),
                        'binding': question['binding'], 'verification': context,
                        'rule': 'Assigned to executor, not accepted or answered'})
        record = json.loads(path.read_text())
        if record.get('status') == 'assigned' and record.get('verification') != context:
            record.update(verification=context, updated_at=time.time())
            save(path, record)
        return record.get('status') == 'assigned'


def assigned(root, key):
    import operator_questions as questions
    if not enabled(root):
        return None
    return next((q for q in questions.questions(root) if q['id'] == key
                 and q.get('automation', {}).get('status') == 'assigned'
                 and not q.get('answer') and not q.get('resolved')), None)


def obligations(root, task=None):
    import operator_questions as questions
    if not enabled(root):
        return []
    return [_obligation(q) for q in questions.questions(root) if q.get('automation', {}).get('status') == 'assigned'
            and not q.get('answer') and not q.get('resolved')
            and (task in (None, 'integration') or q['task'] == task)]


def _obligation(question):
    verification = question['automation']['verification']
    return {'id': question['id'], 'task': question['task'],
            'check': question.get('manual_check') or verification['check'],
            **({'clarification': verification} if verification.get('followup') else {})}


def historical_task_contexts(root, task):
    """Reconstruct old task bindings from the durable browser assignment timeline."""
    import operator_questions as questions
    if not enabled(root):
        return
    timelines = {}
    for question in questions.questions(root, historical=True):
        if task['id'] != 'integration' and question['task'] != task['id']:
            continue
        automation = question.get('automation', {})
        started = automation.get('assigned_at')
        if not isinstance(started, (int, float)) or not automation.get('verification'):
            continue
        if automation.get('status') not in ('assigned', 'needs-human'):
            continue
        endpoints = [(question.get('answer') or {}).get('answered_at'),
                     (question.get('resolved') or {}).get('resolved_at')]
        if automation['status'] == 'needs-human':
            endpoints.append(automation.get('updated_at'))
        ended = min((time for time in endpoints if isinstance(time, (int, float))), default=float('inf'))
        timelines.setdefault(question['binding'].get('acceptance_revision'), []).append(
            (started, ended, _obligation(question)))
    base = {key: value for key, value in task.items() if key != 'browser_checks'}
    if 'sdd-browser' in base.get('resources', []):
        base['resources'] = [name for name in base['resources'] if name != 'sdd-browser']
    # Mailbox order is by ID. Check even the period before the first assignment.
    for timeline in timelines.values():
        timestamps = {time for start, end, _ in timeline for time in (start, end) if time != float('inf')}
        timestamps.add(float('-inf'))
        for time in sorted(timestamps, reverse=True):
            checks = [item for start, end, item in timeline if start <= time < end]
            context = task_context(root, base, checks=checks)
            yield context
            if context.get('resources') == []:
                yield {key: value for key, value in context.items() if key != 'resources'}


def failed_browser_call(result):
    """Only a recorded failed browser call permits returning a delegated check to a human."""
    calls = result.get('resolved_tool_calls', {})
    if not calls and result.get('events_path'):
        from transport import parse_events
        calls = parse_events(Path(result['events_path'])).get('resolved_tool_calls', {})
    return any(item.get('is_error') is True and calls.get(item.get('tool_use_id'), '').startswith('mcp__playwright__browser_')
               for item in result.get('tool_results', []))


def release(root, key, result):
    from controller import save
    import operator_questions as questions
    if not failed_browser_call(result):
        return False
    with questions.locked(root) as folder:
        path = folder/(key+'-automation.json')
        if not path.is_file():
            return False
        record = json.loads(path.read_text())
        record.update(status='needs-human', events_path=result['events_path'], updated_at=time.time())
        save(path, record)
    questions.notify_actionable(root, state=None, ids=[key])
    return True


def resume_candidate(root, task, value):
    checks = obligations(root, task['id'])
    keys = {item['id'] for item in checks}
    wait_keys = set(value.get('acceptance_wait', {}).get('question_ids', []))
    if not keys or not (value.get('question_id') in keys or wait_keys & keys):
        return False
    previous = value.get('feedback')
    previous = previous.get('browser_checks', []) if isinstance(previous, dict) else []
    assigned_checks = set(value.get('browser_assignments', []))
    legacy_marker = value.get('browser_assignment')
    if legacy_marker:
        if _fingerprint(checks) == legacy_marker:
            previous = checks
        elif not previous or _fingerprint(previous) != legacy_marker:
            previous = next((context['browser_checks'] for context in historical_task_contexts(root, task)
                             if 'browser_checks' in context and
                             _fingerprint(context['browser_checks']) == legacy_marker), [])
        assigned_checks.update(_assignment_key(item) for item in previous)
    pending = []
    requested = wait_keys | {value.get('question_id')}
    for item in checks:
        if item['id'] not in requested:
            continue
        key = _assignment_key(item)
        if key not in assigned_checks:
            pending.append(item)
            assigned_checks.add(key)
    if not pending:
        return False
    report = _evidence_report(pending, capture_progress(value['workspace'], value) if value.get('workspace')
                              else {'captures': [], 'rejected': [], 'actions': []})
    value['browser_assignments'] = sorted(assigned_checks)
    value.update(status='pending', stage='execute', feedback=report)
    # Keep analyst decisions visible while a separate delegated check is executed.
    value.pop('recovered_review', None)
    return True


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _assignment_key(item):
    check = item['check']
    # Exact scope, build and expectations are part of the identity. A question
    # ID or a different wording of its title does not change the work.
    url = urlsplit(check['url'])
    identity = {**check, 'requirements': sorted(check['requirements']),
                'url': url._replace(path=url.path or '/').geturl()}
    return _fingerprint([item['task'], identity, item.get('clarification', {}).get('followup')])


def task_context(root, task, *, checks=None):
    if checks is None:
        checks = obligations(root, task['id'])
    task = {**task, 'browser_checks': checks} if checks else dict(task)
    # Add a runtime reservation, never rewrite the pinned plan. This also serializes
    # competing candidates through the existing ResourceLane.
    paths = [Path(p) for p in task.get('writes', [])]
    ui = any(p.suffix.lower() in ('.tsx', '.jsx', '.html', '.css', '.vue', '.svelte')
             or any(part.lower() in ('frontend', 'ui', 'web') for part in p.parts) for p in paths)
    if enabled(root) and (checks or ui or task.get('id') == 'integration'):
        task['resources'] = sorted(set(task.get('resources', [])) | {'sdd-browser'})
    return task


def capture_progress(work, value):
    """Bind successful navigation/snapshot/screenshot calls to extant candidate PNGs."""
    work = Path(work).resolve()
    found, rejected, actions = [], [], []
    def reject(path, reason, call=None):
        rejected.append({'events_path': str(path), 'reason': reason, 'tool_use_id': call})
    for name, expected in value.get('evidence_files', {}).items():
        path = Path(name)
        if path.name != 'stdout.jsonl':
            continue
        if not path.is_file() or path.is_symlink():
            reject(path, 'journal missing or symlink')
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            reject(path, 'journal digest changed')
            continue
        calls, resolved, cwd, url, snapshot = {}, set(), None, None, False
        action_count = len(actions)
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get('parent_tool_use_id') is not None:
                    continue
                if event.get('type') == 'system' and event.get('subtype') == 'init':
                    directory = event.get('cwd')
                    cwd = Path(directory).resolve() if isinstance(directory, str) and directory else None
                    url, snapshot = None, False
                message = event.get('message')
                content = message.get('content') if isinstance(message, dict) else None
                for item in content if isinstance(content, list) else []:
                    if not isinstance(item, dict):
                        continue
                    if item.get('type') == 'tool_use':
                        tool, args = item.get('name'), item.get('input', {})
                        if tool == 'tool_call' and isinstance(args, dict):
                            tool, args = args.get('name'), args.get('arguments', {})
                        calls[item.get('id')] = (tool, args)
                    if item.get('type') != 'tool_result':
                        continue
                    tool, args = calls.get(item.get('tool_use_id'), (None, {}))
                    if not isinstance(tool, str) or not tool.startswith('mcp__playwright__browser_'):
                        continue
                    call = item.get('tool_use_id')
                    resolved.add(call)
                    actions.append({'events_path': str(path), 'tool_use_id': call, 'tool': tool,
                                    'status': 'failed' if item.get('is_error') is True else
                                              'completed' if item.get('is_error') is False else 'unknown',
                                    'url': args.get('url') if isinstance(args, dict)
                                           and tool == 'mcp__playwright__browser_navigate' else url,
                                    'arguments': args,
                                    'candidate_context_valid': bool(isinstance(args, dict) and cwd is not None
                                                                    and cwd.is_relative_to(work))})
                    if item.get('is_error') is not False:
                        reject(path, 'browser call failed or outcome unknown', call)
                        if tool in ('mcp__playwright__browser_navigate', 'mcp__playwright__browser_close'):
                            url, snapshot = None, False
                        continue
                    if not isinstance(args, dict) or cwd is None or not cwd.is_relative_to(work):
                        reject(path, 'call cwd is outside candidate or arguments invalid', call)
                        continue
                    if tool == 'mcp__playwright__browser_navigate':
                        url, snapshot = args.get('url'), False
                    if tool == 'mcp__playwright__browser_snapshot':
                        snapshot = bool(url)
                    actual = page_url(item.get('content'))
                    if (actual or tool == 'mcp__playwright__browser_navigate') and not same_page(actual, url):
                        reject(path, 'actual page missing or changed', call)
                        url, snapshot = None, False
                        continue
                    if tool == 'mcp__playwright__browser_close':
                        url, snapshot = None, False
                    if tool != 'mcp__playwright__browser_take_screenshot':
                        continue
                    if not url or not snapshot:
                        reject(path, 'screenshot needs successful navigation and snapshot', call)
                        continue
                    filename = args.get('filename')
                    if not isinstance(filename, str) or not filename:
                        reject(path, 'screenshot filename missing', call)
                        continue
                    image = cwd/filename
                    if image.is_symlink() or not image.resolve().is_relative_to(work) or not image.is_file():
                        reject(path, 'screenshot missing, symlink or outside candidate', call)
                        continue
                    if not png_valid(image):
                        reject(path, 'invalid or incomplete browser PNG', call)
                        continue
                    found.append({'url': url, 'screenshot': image.resolve().relative_to(work).as_posix(),
                                   'sha256': hashlib.sha256(image.read_bytes()).hexdigest(), 'session_sha256': expected})
        if len(actions) == action_count:
            reject(path, 'no recognized top-level browser call outcomes')
        for call, (tool, args) in calls.items():
            if (call not in resolved and isinstance(tool, str)
                    and tool.startswith('mcp__playwright__browser_')):
                actions.append({'events_path': str(path), 'tool_use_id': call, 'tool': tool,
                                'arguments': args, 'status': 'unknown',
                                'rule': 'No recorded outcome; reconcile live state before retry.'})
    return {'captures': found, 'rejected': rejected, 'actions': actions,
            'rule': 'Tool receipts preserve completed actions, not scenario acceptance. '
                    'Reconcile live state before repeating a mutating action; independent review is required.'}


def captures(work, value):
    return capture_progress(work, value)['captures']


def same_application(left, right, *, route=True):
    """Normalize URL origins and the empty root, preserving explicit routes."""
    try:
        a, b = urlsplit(left), urlsplit(right)
        def origin(url):
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
                return None
            return url.scheme, url.hostname, url.port or (443 if url.scheme == 'https' else 80)
        return (origin(a) is not None and origin(a) == origin(b)
                and (not route or (a.path or '/', a.query, a.fragment) ==
                     (b.path or '/', b.query, b.fragment)))
    except (ValueError, TypeError):
        return False


_STEP_ROUTE = re.compile(r"""https?://[^\s<>"'`(),;]+|(?<![\w:/])/[\w][^\s<>"'`(),;]*""")


def _step_routes(check):
    for index, step in enumerate(check.get('steps', []), 1):
        for match in _STEP_ROUTE.finditer(step['action']):
            url = urljoin(check['url'], match.group().rstrip('.'))
            if same_application(check['url'], url, route=False):
                yield {'step': index, 'url': url}


def _has_route(item, captured):
    check = item['check']
    # A follow-up may change route or preconditions. Its historical checklist is
    # context; independent review must check the current scenario and build.
    if any(same_application(check['url'], url, route=not item.get('clarification')) for url in captured):
        return True
    # Older checklists use a bare stand URL as a locator. A capture of an explicit
    # scenario page admits the evidence to independent review, just as a capture
    # of the bare URL did. It never establishes completion of actions or acceptance.
    if urlsplit(check['url']).path not in ('', '/'):
        return False
    return any(same_application(route['url'], url)
               for route in _step_routes(check) for url in captured)


def missing_evidence(root, task, work, value):
    checks = obligations(root, task['id'])
    if not checks:
        return []
    captured = {item['url'] for item in captures(work, value)}
    return [item for item in checks if not _has_route(item, captured)]


def missing_report(root, task, work, value):
    progress = capture_progress(work, value)
    captured = {item['url'] for item in progress['captures']}
    missing = [item for item in obligations(root, task['id']) if not _has_route(item, captured)]
    report = _evidence_report(missing, progress)
    report['missing_reasons'] = [{'id': item['id'], 'reason': 'no valid capture for requested URL',
                                  'expected_url': item['check']['url'], 'captured_urls': sorted(captured)}
                                 for item in missing]
    return report


def _evidence_report(checks, progress):
    captured = sorted({item['url'] for item in progress['captures']})
    route_evidence = []
    for item in checks:
        routes = list(_step_routes(item['check'])) if not item.get('clarification') else []
        route_evidence.append({'id': item['id'], 'expected_url': item['check']['url'],
            'steps_with_saved_capture': [route for route in routes
                                         if any(same_application(route['url'], url) for url in captured)],
            'steps_without_saved_capture': [route for route in routes
                                            if not any(same_application(route['url'], url) for url in captured)]})
    return {'browser_checks': checks, 'route_evidence': route_evidence, 'captured_urls': captured,
            'browser_progress': progress,
            'instruction': 'Repair only missing or rejected evidence for these checks. Verify the current '
                           'build before using saved captures. Use matching navigation receipts instead of '
                           'recapturing pages. Use the saved scenario report for already evidenced actions. '
                           'A capture alone proves no action outcome. Reconcile live record state before '
                           'deciding whether any action still needs execution. '
                           'Read the current accepted review; preserve independent external blockers. '+INSTRUCTIONS}


def complete(root, record):
    """Only the controller's accepted final integration can close delegated obligations."""
    from controller import save
    import operator_questions as questions
    pending = obligations(root)
    if not pending:
        return
    if record.get('manual_review_state') != questions.manual_state(root, 'integration'):
        raise ValueError('Browser obligations changed after final review')
    if record.get('review', {}).get('verdict') != 'pass':
        raise ValueError('Independent final acceptance required')
    for item in pending:
        with questions.locked(root) as folder:
            save(folder/(item['id']+'-resolved.json'), {'reason': 'Delegated check accepted by final independent review',
                 'resolved_at': time.time(), 'review': record['review'], 'integrated_head': record.get('integrated_head')})


@contextmanager
def session_lease(runner, task, stop):
    if 'sdd-browser' not in task.get('resources', []) or not enabled(runner.root):
        yield
        return
    from bootstrap import app_root
    from platform_support import FileLock
    from controller import Interrupted
    folder = app_root()/'browser-runtime'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = FileLock(folder/'session.lock')
    acquired = False
    try:
        with runner.activity('Ожидание браузера для ' + task['id'],
                             metadata={'kind': 'resource', 'task_id': task['id'], 'phase': 'ожидание браузера'}):
            while True:
                if stop.is_set():
                    raise Interrupted('Interrupted while waiting for browser')
                try:
                    lock.__enter__()
                    acquired = True
                    break
                except BlockingIOError:
                    stop.wait(.2)
        yield
    finally:
        if acquired:
            lock.__exit__(None, None, None)
