"""Detect execution stalls and long-running operations without progress.

Provides:
- Stall detection: No state changes for extended period
- Runtime limits: Maximum execution time per task/run
- Progress velocity tracking: Tasks completed per time window
- Alerting conditions: When to notify operator

Zero external dependencies - Python 3.10+ stdlib only.
"""
import time
from pathlib import Path
from typing import Optional


def detect_stall(root: Path, max_idle_hours: float = 2.0) -> Optional[dict]:
    """Detect if orchestrator is stalled (no progress for extended period).

    Args:
        root: Run directory path
        max_idle_hours: Maximum hours without progress before flagging stall

    Returns:
        Stall information dict if stalled, None if making progress
        Dict contains: stalled, idle_seconds, last_change_at, reason
    """
    from controller import read

    try:
        state = read(root / 'state.json')
        console_status = read(root / 'console-status.json')
    except (OSError, ValueError, KeyError):
        return None

    current_time = time.time()
    if state.get('status') in ('complete', 'interrupted', 'stopped', 'blocked', 'waiting-user', 'pending'):
        return None
    max_idle_seconds = max_idle_hours * 3600

    observed_at = console_status.get('observed_at', 0)
    idle_since_observation = current_time - observed_at

    if idle_since_observation > max_idle_seconds:
        return {
            'stalled': True,
            'idle_seconds': idle_since_observation,
            'last_change_at': observed_at,
            'reason': 'no_telemetry_update'
        }

    operations = console_status.get('operations', [])
    if not operations:
        return None

    for op in operations:
        if op.get('current') is False:
            continue

        idle_seconds = op.get('idle_seconds') or 0
        timeout_seconds = op.get('timeout_seconds', 3600)

        if idle_seconds > max_idle_seconds:
            return {
                'stalled': True,
                'idle_seconds': idle_seconds,
                'timeout_seconds': timeout_seconds,
                'operation': op.get('title'),
                'task_id': op.get('task_id'),
                'model': op.get('model'),
                'reason': 'operation_idle'
            }

    return None


def check_runtime_exceeded(root: Path, max_runtime_hours: float = 48.0) -> Optional[dict]:
    """Check if orchestrator has exceeded maximum runtime.

    Args:
        root: Run directory path
        max_runtime_hours: Maximum total runtime in hours

    Returns:
        Violation dict if exceeded, None if within limits
        Dict contains: exceeded, runtime_seconds, max_allowed_seconds, started_at
    """
    from controller import read

    try:
        state = read(root / 'state.json')
        plan = read(root / 'plan.json')
    except (OSError, ValueError, KeyError):
        return None

    created_at = plan.get('created_at')
    if state.get('status') in ('complete', 'interrupted', 'stopped', 'blocked', 'waiting-user', 'pending'):
        return None
    if not created_at:
        return None

    try:
        import datetime
        started = datetime.datetime.fromisoformat(created_at.replace('Z', '+00:00'))
        started_timestamp = started.timestamp()
    except (ValueError, AttributeError):
        return None

    current_time = time.time()
    runtime_seconds = current_time - started_timestamp
    max_allowed_seconds = max_runtime_hours * 3600

    if runtime_seconds > max_allowed_seconds:
        return {
            'exceeded': True,
            'runtime_seconds': runtime_seconds,
            'max_allowed_seconds': max_allowed_seconds,
            'started_at': started_timestamp,
            'runtime_hours': runtime_seconds / 3600,
            'max_allowed_hours': max_runtime_hours
        }

    return None


def detect_progress_stall(root: Path, window_hours: float = 4.0) -> Optional[dict]:
    """Detect if no tasks have been completed in recent window.

    Args:
        root: Run directory path
        window_hours: Time window to check for completed tasks

    Returns:
        Stall info if no progress, None if tasks completing
        Dict contains: stalled, window_hours, tasks_completed, reason
    """
    from controller import read

    try:
        state = read(root / 'state.json')
    except (OSError, ValueError, KeyError):
        return None

    if state.get('status') != 'running':
        return None
    tasks = state.get('tasks', {})
    if not tasks:
        return None

    total_tasks = len(tasks)
    done_tasks = sum(1 for t in tasks.values() if t.get('status') == 'done')

    if done_tasks == total_tasks:
        return None

    from datetime import datetime
    cutoff = time.time() - window_hours * 3600
    dates = []
    for task in tasks.values():
        stamp = task.get('completed_at') or task.get('finished_at')
        try:
            dates.append(float(stamp) if isinstance(stamp, (int, float)) else datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp())
        except (ValueError, AttributeError, TypeError):
            continue
    # Missing history is unknown, not proof of no progress.
    if not dates or max(dates) >= cutoff:
        return None
    return {
        'stalled': True,
        'window_hours': window_hours,
        'tasks_completed': 0,
        'tasks_done': done_tasks,
        'tasks_total': total_tasks,
        'reason': 'no_tasks_completed_in_window'
    }


def should_alert(root: Path) -> dict:
    """Determine if operator should be alerted about system state.

    Args:
        root: Run directory path

    Returns:
        Alert information dict with level and reasons
        level: 'critical', 'warning', 'info', or None
        reasons: List of alert reasons
        actions: List of recommended actions
    """
    reasons = []
    actions = []
    level = None

    stall = detect_stall(root, max_idle_hours=2.0)
    if stall:
        if stall.get('idle_seconds', 0) > 7200:  # 2 hours
            level = 'critical'
            reasons.append(f"No progress for {stall['idle_seconds']/3600:.1f} hours")
            actions.append('Check if orchestrator is deadlocked')
            if stall.get('operation'):
                actions.append(f"Investigate operation: {stall['operation']}")

    runtime = check_runtime_exceeded(root, max_runtime_hours=48.0)
    if runtime:
        if not level or level == 'warning':
            level = 'critical'
        reasons.append(f"Runtime exceeded: {runtime['runtime_hours']:.1f}h / {runtime['max_allowed_hours']:.1f}h max")
        actions.append('Consider stopping and diagnosing why tasks are taking so long')

    progress_stall = detect_progress_stall(root, window_hours=4.0)
    if progress_stall:
        if not level:
            level = 'warning'
        reasons.append(f"No tasks completed in last {progress_stall['window_hours']:.1f} hours")
        actions.append('Check for blocked tasks or infinite retry loops')

    from controller import read
    try:
        state = read(root / 'state.json')
        if state.get('status') == 'blocked':
            if not level:
                level = 'warning'
            reasons.append('Controller status is blocked')
            actions.append('Review error message and unblock controller')
    except (OSError, ValueError, KeyError):
        pass

    return {
        'level': level,
        'reasons': reasons,
        'actions': actions,
        'stall': stall,
        'runtime': runtime,
        'progress_stall': progress_stall
    }
