"""Streamed headless sessions with private logs and guarded process-group cleanup."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
import threading
import time

from platform_support import launch_process, stop_process_scope, process_scope_exists


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(x.get("text", "") for x in value
                         if isinstance(x, dict) and isinstance(x.get("text"), str))
    return ""


def parse_events(path: Path, *, _legacy_denial_text=False) -> dict:
    """Retain complete JSONL events before interruption; fail closed on errors.

    Diagnostics contain tool identifiers rather than potentially secret arguments.
    The original private log remains evidence for each failed call.
    """
    path = Path(path)
    errors, denials, tool_calls, tool_results = [], [], {}, []
    resolved_tool_calls = {}
    syntax_errors = []
    plan_shell_refusals = set()
    missing_path_errors = []
    search_timeout_errors = []
    tool_errors = []
    read_tool_errors = []
    read_call_corrections = set()
    unregistered_tool_errors = []
    session_id, final_text, terminal = None, "", None
    event_count = 0
    context_failure = False
    provider_failure = None
    if not path.exists():
        errors.append("Missing stdout.jsonl")
    else:
        with path.open("rb") as source:
            for number, raw in enumerate(source, 1):
                if not raw.strip():
                    continue
                try:
                    event = json.loads(raw.decode("utf-8-sig"))
                    if not isinstance(event, dict):
                        raise ValueError("Event is not an object")
                except (ValueError, UnicodeError):
                    errors.append(f"Malformed stream event on line {number}")
                    continue
                event_count += 1
                root = event.get("parent_tool_use_id") is None
                if root and isinstance(event.get("session_id"), str):
                    session_id = event["session_id"]
                raw_denials = event.get("permission_denials") or []
                if not isinstance(raw_denials, list):
                    raw_denials = [raw_denials]
                for denial in raw_denials:
                    if isinstance(denial, dict):
                        denials.append({k: denial[k] for k in ("tool_name", "tool_use_id")
                                        if isinstance(denial.get(k), str)})
                    else:
                        denials.append({"reason": "CLI reported permission denial"})
                message = event.get("message", {})
                content = message.get("content", []) if isinstance(message, dict) else []
                if not isinstance(content, list):
                    content = []
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "tool_use":
                        tool_id = item.get("id")
                        if isinstance(tool_id, str):
                            name = item.get('name')
                            tool_calls[tool_id] = name if isinstance(name, str) else 'unknown'
                            resolved = name
                            arguments = item.get('input')
                            if name == 'tool_call' and isinstance(arguments, dict):
                                target = arguments.get('name')
                                if isinstance(target, str) and re.fullmatch(r'mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+', target):
                                    resolved = target
                            resolved_tool_calls[tool_id] = resolved if isinstance(resolved, str) else 'unknown'
                    if item.get("type") != "tool_result":
                        continue
                    tool_id = item.get("tool_use_id", "unknown")
                    if not isinstance(tool_id, str):
                        tool_id = "unknown"
                    tool_results.append({"tool_use_id": tool_id,
                                         "is_error": item.get("is_error"),
                                         "has_content": bool(item.get("content"))})
                    body = _text(item.get("content", "")).lower()
                    denied = (item.get("is_error") is True or _legacy_denial_text) and any(pattern in body for pattern in (
                        "non-interactive mode cannot prompt", "permission denied",
                        "requires approval", "requires confirmation", "not allowed by",
                        "shell.python3.wrapper", "invalid_shell_projection",
                        "shell syntax could not be validated"))
                    if denied:
                        denials.append({"tool_use_id": tool_id,
                                        "tool_name": tool_calls.get(tool_id, "unknown"),
                                        "reason": "Tool permission/confirmation denied"})
                    if item.get("is_error") is True:
                        error = f"Tool {tool_calls.get(tool_id, 'unknown')} ({tool_id}) returned an error"
                        errors.append(error)
                        tool_errors.append(error)
                        tool = tool_calls.get(tool_id, '').lower()
                        if tool and body.startswith(f'tool "{tool}" not found in registry. '
                                                    'tools must use the exact names that are registered.'):
                            unregistered_tool_errors.append(error)
                            read_call_corrections.add('tool-name')
                        if (tool in {'grep_search', 'read_file', 'list_directory'}
                                and (('root_not_found' in body and 'check that the search path exists' in body)
                                     or body.startswith('file not found:')
                                     or body.startswith('error listing directory: enoent:'))):
                            missing_path_errors.append(error)
                        if tool == 'grep_search' and body.strip() == 'ripgrep timed out':
                            search_timeout_errors.append(error)
                        if (tool in {'grep_search', 'read_file', 'list_directory', 'glob', 'read', 'grep'}
                                and not denied and (error in missing_path_errors or not any(
                                    word in body for word in ('denied', 'blocked', 'permission', 'approval')))):
                            read_tool_errors.append(error)
                            if tool in {'grep_search', 'grep'} and 'regex parse error' in body:
                                read_call_corrections.add('search-pattern')
                            if tool == 'list_directory' and "required property 'path'" in body:
                                read_call_corrections.add('directory-path')
                        if (tool == 'grep_search' and not denied and body.startswith('found ')
                                and re.search(r'\n\[search stopped early — partial result: \d+ matches? collected '
                                              r'before the search timed out\. more matches may exist; narrow the '
                                              r'search \(a more specific path, pattern, or glob filter\) to '
                                              r'complete it\.\]\s*\Z', body)):
                            read_call_corrections.add('partial-search-timeout')
                        if tool_calls.get(tool_id, '').lower() == 'run_shell_command' and plan_shell_blocked(body):
                            plan_shell_refusals.add(tool_id)
                        if (tool_calls.get(tool_id, '').lower() in {'bash', 'run_shell_command'}
                                and 'shell security policy denied this command' in body
                                and 'reason: command_substitution' in body):
                            syntax_errors.append({'error': error, 'result_index': len(tool_results) - 1})
                if root and event.get("type") == "assistant":
                    text = _text(content)
                    if text:
                        final_text = text
                if root and event.get("type") == "result":
                    terminal = event
                    text = _text(event.get("result", ""))
                    if text:
                        final_text = text
                if root and event.get("type") == "error":
                    errors.append("CLI emitted a root error event")
                if root and not event.get('parent_call_id') and event.get('type') in (
                        'assistant', 'result', 'error', 'system'):
                    body = (_text(content) + '\n' + _text(event.get('result', ''))).lower()
                    # GigaCode may wrap a provider error in a successful result.
                    # Match the entire root reply, never quoted diagnostics or tool output.
                    compression = 'compression_failed_api_error'
                    error = event.get('error')
                    code = error.get('code') if isinstance(error, dict) else error
                    if (compression in (event.get('subtype'), event.get('code'), code)
                            or body.strip() == compression):
                        provider_failure = 'context-limit'
                        context_failure = True
                    elif re.fullmatch(r'\s*\[api error:[\s\S]*\]\s*', body):
                        context_failure |= bool(re.search(r'\b413\b', body)) or any(
                            marker in body for marker in (compression, 'length limit exceeded',
                                'request too large', 'context is too large', 'maximum context length',
                                'context length exceeded'))
                        provider_failure = 'context-limit' if context_failure else 'transport'
    if terminal is None:
        errors.append("Missing terminal root result event")
    elif terminal.get("is_error") is True or terminal.get("subtype", "success") != "success":
        errors.append("Terminal root result reports failure")
    elif terminal.get("is_error") is not False and terminal.get("subtype") != "success":
        errors.append("Terminal root result does not explicitly confirm success")
    if denials:
        errors.append("CLI reported denied permissions; interactive approval is unavailable")
    if context_failure:
        errors.append('CLI context exhausted; fresh focused review required')
    if provider_failure:
        errors.append('CLI provider rejected request: ' + provider_failure)
    return {"ok": not errors, "returncode": None, "timed_out": False,
            "cancelled": False, "permission_denials": denials,
            "session_id": session_id, "text": final_text,
            "events_path": str(path), "errors": errors,
            "event_count": event_count, "terminal_result": terminal is not None,
            "provider_failure": provider_failure,
            "tool_errors": tool_errors,
            "tool_calls": tool_calls, "resolved_tool_calls": resolved_tool_calls, "tool_results": tool_results,
            "syntax_errors": syntax_errors, "plan_shell_refusals": sorted(plan_shell_refusals), "missing_path_errors": missing_path_errors,
            "read_tool_errors": read_tool_errors, "search_timeout_errors": search_timeout_errors,
            "read_call_corrections": sorted(read_call_corrections),
            "unregistered_tool_errors": unregistered_tool_errors}


def revalidate_saved_result(result, events):
    """Reparse audited evidence; callers must verify stream/input hashes first.

    Only the exact old text-heuristic classification can lose a denial. Keep
    process, timeout, cancellation and all unrelated saved errors unchanged.
    Never modify the historical receipt or its original stream.
    """
    parsed = parse_events(events)
    if parsed['text'] != result.get('text'):
        raise ValueError('Saved result differs from its original stream')
    old_denials = result.get('permission_denials', [])
    corrected = old_denials != parsed['permission_denials']
    if corrected and old_denials != parse_events(events, _legacy_denial_text=True)['permission_denials']:
        raise ValueError('Saved permission denials differ from their original stream')
    errors = list(result.get('errors', []))
    if corrected and not parsed['permission_denials']:
        errors = [error for error in errors if error !=
                  'CLI reported denied permissions; interactive approval is unavailable']
    updated = dict(result)
    for key in ('permission_denials', 'tool_calls', 'resolved_tool_calls', 'tool_results', 'terminal_result',
                'syntax_errors', 'missing_path_errors', 'read_tool_errors', 'provider_failure'):
        updated[key] = parsed[key]
    updated['errors'] = list(dict.fromkeys(errors + parsed['errors']))
    updated['ok'] = (not updated['errors'] and updated.get('returncode') == 0
                     and not updated.get('timed_out') and not updated.get('cancelled')
                     and not (updated.get('cleanup') or {}).get('preserved'))
    return updated


def execution_result_usable(result):
    """Completed work may enter checks despite failed tools; never authorize a denied call.

    This is not acceptance and does not apply to capability probes or reviews.
    Reparse original events so a receipt's summary cannot hide transport failure.
    """
    if (result.get('returncode') != 0 or result.get('timed_out') or result.get('cancelled')
            or not result.get('terminal_result') or (result.get('cleanup') or {}).get('preserved')):
        return False
    try:
        evidence = parse_events(Path(result['events_path']))
    except (OSError, ValueError, KeyError, TypeError):
        return False
    calls, returned = evidence['tool_calls'], evidence['tool_results']
    failed = {item['tool_use_id'] for item in returned if item['is_error'] is True}
    if set(calls) - {item['tool_use_id'] for item in returned}:
        return False
    for denial in evidence['permission_denials']:
        key = denial.get('tool_use_id')
        if (key not in failed or key not in calls
                or denial.get('tool_name') != calls[key]):
            return False
    allowed = {'Tool ' + calls.get(key, 'unknown') + ' (' + key + ') returned an error' for key in failed}
    if evidence['permission_denials']:
        allowed.add('CLI reported denied permissions; interactive approval is unavailable')
    return (evidence['terminal_result'] and not (set(evidence['errors']) - allowed)
            and not (set(result.get('errors', [])) - allowed))


def tool_was_not_run(item):
    body = _text(item.get('content', '')).lower()
    return item.get('is_error') is True and any(marker in body for marker in (
        'the command was not run', 'the command was not started',
        'shell security policy denied this command:',
        'plan mode blocked this shell command because'))


def review_denials_accounted(result):
    """Account for denied calls separately from terminal/transport success."""
    if not result.get('permission_denials'):
        return None
    evidence = parse_events(Path(result['events_path']))
    if evidence['permission_denials'] != result.get('permission_denials'):
        return None
    returned = {}
    for line in Path(result['events_path']).read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue  # Other transport defects are classified separately.
        if not isinstance(row, dict):
            continue
        message = row.get('message', {})
        content = message.get('content', []) if isinstance(message, dict) else []
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict) and item.get('type') == 'tool_result':
                key = item.get('tool_use_id')
                if isinstance(key, str):
                    returned.setdefault(key, []).append(item)
    errors = {'CLI reported denied permissions; interactive approval is unavailable'}
    for denial in evidence['permission_denials']:
        key = denial.get('tool_use_id')
        if not isinstance(key, str) or key not in evidence['tool_calls'] or denial.get('tool_name') != evidence['tool_calls'][key]:
            return None
        items = returned.get(key, [])
        if len(items) != 1 or not tool_was_not_run(items[0]):
            return None
        errors.add('Tool ' + evidence['tool_calls'][key] + ' (' + key + ') returned an error')
    return errors


def review_denial_errors(result):
    """Only a completed transport can supply a usable review verdict."""
    return review_denials_accounted(result) if execution_result_usable(result) else None


def review_diagnostic_errors(result, *, plan_retry=False):
    """Completed read failures are warnings, not a veto on the reviewed result.

    The caller still validates coverage, findings, snapshot and mandatory checks.
    Unknown shell/write errors, incomplete calls and transport failures stay fatal.
    Explicitly unexecuted denied calls remain accounted for without rerunning them.
    """
    if (result.get('returncode') != 0 or not result.get('terminal_result')
            or result.get('timed_out') or result.get('cancelled')
            or (result.get('cleanup') or {}).get('preserved')):
        return None
    if set(result.get('tool_calls', {})) - {r['tool_use_id'] for r in result.get('tool_results', [])}:
        return None
    allowed = set(result.get('read_tool_errors', result.get('missing_path_errors', [])))
    if plan_retry:
        allowed.update(result.get('unregistered_tool_errors', []))
    if result.get('permission_denials'):
        denied = review_denial_errors(result)
        if denied is None:
            return None
        allowed.update(denied)
    errors = set(result.get('errors', []))
    return errors if errors <= allowed else None


def plan_shell_blocked(body):
    return (body.startswith('plan mode blocked this shell command because it was classified as state-modifying.')
            or (body.startswith('plan mode could not determine whether this shell command is read-only,')
                and 'the command was not run; plan mode remains active' in body))


def plan_shell_refusal(result, *, allow_other_shell_refusals=False):
    """Retry Plan-mode investigation only when the CLI explicitly blocked every denied call."""
    if not result.get('permission_denials'):
        return False
    if not execution_result_usable(result):
        return False
    evidence = parse_events(Path(result['events_path']))
    denials = evidence['permission_denials']
    if not denials or denials != result['permission_denials']:
        return False
    if allow_other_shell_refusals:
        if any(item.get('tool_name') != 'run_shell_command' for item in denials):
            return False
    else:
        declared = {item.get('tool_use_id') for item in denials}
        if declared != set(evidence['plan_shell_refusals']):
            return False
    errors = review_diagnostic_errors(evidence | {'returncode': 0}, plan_retry=True)
    return errors is not None


def missing_read_paths_only(result):
    """Recognize a complete response with only missing-path errors from file tools."""
    missing = set(result.get('missing_path_errors', []))
    if (not missing or result.get('permission_denials') or missing != set(result.get('errors', []))
            or not execution_result_usable(result)):
        return False
    evidence = parse_events(Path(result['events_path']))
    return missing == set(evidence['missing_path_errors']) == set(evidence['errors'])


def planning_search_timeout_only(result):
    """A finished planning draft may survive a known local search timeout."""
    timeouts = set(result.get('search_timeout_errors', []))
    if not timeouts or result.get('permission_denials') or not execution_result_usable(result):
        return False
    evidence = parse_events(Path(result['events_path']))
    observed = set(evidence['search_timeout_errors'])
    failures = observed | set(evidence['missing_path_errors'])
    return (not evidence['permission_denials'] and timeouts == observed
            and set(result['errors']) == set(evidence['errors']) == failures
            and result.get('text') == evidence['text'])


def review_feedback_usable(result):
    """Read/search failures may inform rejection, never successful acceptance."""
    return (result.get('returncode') == 0 and result.get('terminal_result')
            and not result.get('timed_out') and not result.get('cancelled')
            and not result.get('permission_denials')
            and not (result.get('cleanup') or {}).get('preserved')
            and bool(result.get('read_tool_errors', result.get('missing_path_errors')))
            and set(result['errors']) == set(result.get('read_tool_errors', result.get('missing_path_errors', [])))
            and not (set(result['tool_calls']) - {r['tool_use_id'] for r in result['tool_results']}))


def preflight_session_ok(result):
    """Accept a recovered shell syntax rejection only for capability probes."""
    if (result.get('returncode') != 0 or result.get('timed_out') or result.get('cancelled')
            or result.get('permission_denials') or not result.get('terminal_result')
            or (result.get('cleanup') or {}).get('preserved')):
        return False
    calls, returned = result['tool_calls'], result['tool_results']
    if set(calls) - {item['tool_use_id'] for item in returned}:
        return False
    recoverable = result.get('syntax_errors', [])
    if set(result['errors']) != {item['error'] for item in recoverable}:
        return False
    for item in recoverable:
        if not any(value['is_error'] is not True and value['has_content']
                   and calls.get(value['tool_use_id'], '').lower() in {'bash', 'run_shell_command'}
                   for value in returned[item['result_index'] + 1:]):
            return False
    return True


def _private_file(path: Path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.fdopen(os.open(path, flags, 0o600), "wb", buffering=0)


def cleanup_observation(process):
    observation = {'leader_returncode': process.poll()}
    try:
        observation['scope_state'] = 'present-or-inaccessible' if process_scope_exists(process.pid) else 'absent'
    except OSError as exc:
        observation.update(scope_state='unknown', inspection_error=type(exc).__name__)
    return observation


def finish_process(process, cleanup_guard=None):
    """Preserve a service-bearing group rather than blindly terminating it.

    The optional guard returns a diagnostic dict when cleanup is unsafe. No
    signal is sent in that case, including on timeout or cancellation. Callers
    must stop scheduling and record the preserved group before allowing resume.
    """
    if cleanup_guard is not None:
        try:
            diagnostic = cleanup_guard(process.pid)
        except Exception as exc:
            diagnostic = {"reason": "Cannot verify process cleanup: " + type(exc).__name__}
        if diagnostic:
            observation = cleanup_observation(process)
            if isinstance(observation['leader_returncode'], int) and observation['scope_state'] == 'absent':
                return {"preserved": False, "process_group": process.pid, "observation": observation}
            return {"preserved": True, "process_group": process.pid, "diagnostic": diagnostic,
                    "observation": observation}
    try:
        stop_process_scope(process)
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        # Preserve ownership and the partial stream instead of losing both to
        # a cleanup exception. Do not try another signalling mechanism.
        observation = cleanup_observation(process)
        if isinstance(observation['leader_returncode'], int) and observation['scope_state'] == 'absent':
            return {"preserved": False, "process_group": process.pid, "observation": observation}
        return {"preserved": True, "process_group": process.pid, "observation": observation,
                "diagnostic": {"reason": "Process cleanup failed", "operation": "stop_process_scope",
                               "error_type": type(exc).__name__, "errno": getattr(exc, 'errno', None)}}
    return {"preserved": False, "process_group": process.pid}


def run_session(cli: list[str], cwd: Path, prompt: str, log_dir: Path,
                approval_mode="auto-edit", timeout_seconds=3600,
                env: dict | None = None,
                stop_event: threading.Event | None = None,
                cleanup_guard=None, activity_callback=None, idle_timeout_seconds=None,
                measure_process=False) -> dict:
    """Run a fresh session with stdin task and stream-json output.

    cli is an argv prefix, normally ["gigacode"]. env is a complete environment
    when supplied; omitted variables must not leak back from the parent process.
    log_dir is private (0700), logs are 0600 and never overwritten. Validation
    errors raise ValueError; launch/CLI failures return unsuccessful diagnostics.
    With measure_process, two or more live probes provide a monotonic interval
    in nanoseconds. Keep this opt-in to preserve existing receipt formats.
    No shell interpolation, token limits or iteration limits are introduced.
    """
    if not cli or not all(isinstance(x, str) and x for x in cli):
        raise ValueError("cli must be a nonempty argv list")
    if "--safe-mode" in cli:
        raise ValueError("safe-mode disables the required SDD context")
    if approval_mode not in ("plan", "default", "auto-edit", "auto"):
        raise ValueError("Unsupported approval mode")
    if not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if idle_timeout_seconds is not None and (not isinstance(idle_timeout_seconds, (int, float))
                                             or idle_timeout_seconds <= 0):
        raise ValueError('idle_timeout_seconds must be positive')
    cwd, log_dir = Path(cwd), Path(log_dir)
    if not cwd.is_dir():
        raise ValueError("Session cwd does not exist")
    if log_dir.is_symlink():
        raise ValueError("Session log directory must not be a symlink")
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(log_dir, 0o700)
    events_path = log_dir / "stdout.jsonl"
    argv = list(cli) + ["--output-format", "stream-json", "--approval-mode", approval_mode,
                        "--prompt", "Read the complete task from stdin and execute it."]
    before_exec = False
    timed_out, cancelled, process, launch_error = False, False, None, None
    cleanup = None
    idle_timeout = False
    activity = None
    live_from = live_through = None
    with _private_file(log_dir / "prompt.txt") as task:
        task.write(prompt.encode("utf-8"))
    try:
        with (log_dir / "prompt.txt").open("rb") as task, \
                _private_file(events_path) as stdout, \
                _private_file(log_dir / "stderr.log") as stderr:
            environment = None if env is None else dict(env)
            try:
                process = launch_process(argv, cwd=cwd, stdin=task, stdout=stdout,
                                         stderr=stderr, env=environment)
                from session_activity import SessionActivity
                activity = SessionActivity(events_path)
                started = time.monotonic()
                next_poll = started
                while True:
                    # Only count intervals bounded by successful liveness probes.
                    # Slot waits, saving replies and process cleanup are excluded.
                    before_poll = time.monotonic_ns() if measure_process else None
                    if process.poll() is not None:
                        break
                    if measure_process:
                        if live_from is None:
                            live_from = time.monotonic_ns()
                        else:
                            live_through = before_poll
                    now = time.monotonic()
                    if now >= next_poll:
                        summary = activity.poll()
                        activity.save(summary)
                        if activity_callback is not None:
                            activity_callback(summary)
                        next_poll = now + 1
                        if idle_timeout_seconds is not None and summary['idle_seconds'] >= idle_timeout_seconds:
                            timed_out = idle_timeout = True
                            break
                    if stop_event is not None and stop_event.is_set():
                        cancelled = True
                        break
                    if time.monotonic() - started >= timeout_seconds:
                        timed_out = True
                        break
                    time.sleep(0.05)
            except OSError as exc:
                before_exec = process is None and getattr(exc, "before_exec", False)
                launch_error = f"Cannot start CLI: {type(exc).__name__}"
            finally:
                if process is not None:
                    cleanup = finish_process(process, cleanup_guard)
    except BaseException:
        if process is not None and cleanup is None:
            finish_process(process, cleanup_guard)
        raise
    result = parse_events(events_path)
    if live_through is not None and live_through > live_from:
        result['process_interval_ns'] = [live_from, live_through]
    if activity is not None:
        summary = activity.poll(final=True)
        activity.save(summary)
        result['activity'] = summary
    result.update(returncode=process.returncode if process is not None else None,
                  timed_out=timed_out, idle_timeout=idle_timeout, cancelled=cancelled, cleanup=cleanup)
    if cancelled:
        reason = getattr(stop_event, 'reason', None)
        result['cancellation_reason'] = reason if isinstance(reason, str) else 'stop-requested'
    if cleanup and cleanup['preserved']:
        cleanup['trigger'] = (result.get('cancellation_reason') if cancelled else
                              'idle-timeout' if idle_timeout else 'timeout' if timed_out else 'session-exit')
        result['errors'].append('Process group preserved: service cleanup requires inspection')
    if before_exec:
        result["launch_failed_before_start"] = True
    if launch_error:
        result["errors"].append(launch_error)
    if timed_out:
        result["errors"].append("Session journal idle timeout; partial events preserved" if idle_timeout else
                                "Session process timeout; partial events preserved")
    if cancelled:
        result["errors"].append("Session cancelled; partial events preserved")
    if process is not None and process.returncode != 0:
        result["errors"].append(f"CLI exited with code {process.returncode}")
    result["ok"] = not result["errors"]
    return result
