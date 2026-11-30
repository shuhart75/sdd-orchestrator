"""System health score calculation (0-100) with component breakdown.

Health is composed of:
- Success Rate (40 points): Task acceptance, execution, review pass rates
- Recovery Effectiveness (20 points): Incidents resolved vs failed/exhausted
- Progress Velocity (15 points): Tasks completed per hour vs baseline
- Stability (15 points): Time since last failure, repeated failures penalty
- Observer Agreement (10 points): Observer confidence, findings resolution

Zero external dependencies - Python 3.10+ stdlib only.
"""
import time
from typing import TypedDict


class HealthResult(TypedDict):
    score: int
    level: str
    components: dict[str, float]
    trend: str
    updated_at: float


def calculate_health(metrics: dict) -> HealthResult:
    """Calculate overall system health score (0-100).

    Args:
        metrics: Aggregated metrics from metrics_snapshot()
            Required keys:
            - execution_attempts, execution_success
            - review_attempts, review_success
            - check_attempts, check_success
            - recovery_started, recovery_verified, recovery_failed, recovery_exhausted
            - tasks_accepted, tasks_total
            - active_incidents, exhausted_incidents
            - observer_findings_open, observer_confidence_avg
            - elapsed_seconds (optional, for velocity)
            - last_failure_at (optional, for stability)

    Returns:
        Health result with score, level, component breakdown, and trend
    """
    components = component_scores(metrics)

    score = int(sum(components.values()))
    score = max(0, min(100, score))

    level = health_level(score)
    trend = health_trend(metrics, score)

    return {
        'score': score,
        'level': level,
        'components': components,
        'trend': trend,
        'updated_at': time.time()
    }


def component_scores(metrics: dict) -> dict[str, float]:
    """Calculate individual component scores.

    Returns:
        Dictionary with 5 component scores:
        - success_rate: 0-40 points
        - recovery: 0-20 points
        - velocity: 0-15 points
        - stability: 0-15 points
        - observer: 0-10 points
    """
    return {
        'success_rate': _success_rate_score(metrics),
        'recovery': _recovery_score(metrics),
        'velocity': _velocity_score(metrics),
        'stability': _stability_score(metrics),
        'observer': _observer_score(metrics)
    }


def health_level(score: int) -> str:
    """Map score to health level.

    Args:
        score: 0-100

    Returns:
        'critical', 'warning', 'caution', or 'healthy'
    """
    if score < 30:
        return 'critical'
    elif score < 50:
        return 'warning'
    elif score < 70:
        return 'caution'
    else:
        return 'healthy'


def health_trend(metrics: dict, current_score: int) -> str:
    """Determine health trend direction.

    Args:
        metrics: Current metrics
        current_score: Current health score

    Returns:
        'improving', 'stable', or 'degrading'
    """
    previous_score = metrics.get('previous_health_score')
    if previous_score is None:
        return 'stable'

    delta = current_score - previous_score

    if delta >= 5:
        return 'improving'
    elif delta <= -5:
        return 'degrading'
    else:
        return 'stable'


def _success_rate_score(metrics: dict) -> float:
    """Calculate success rate component (0-40 points).

    Weighted average of:
    - Task acceptance rate: 50% weight
    - Execution success rate: 30% weight
    - Review pass rate: 20% weight
    """
    max_points = 40.0

    tasks_accepted = metrics.get('tasks_accepted', 0)
    tasks_total = metrics.get('tasks_total', 1)
    acceptance_rate = tasks_accepted / max(1, tasks_total)

    execution_success = metrics.get('execution_success', 0)
    execution_attempts = metrics.get('execution_attempts', 0)
    execution_rate = execution_success / max(1, execution_attempts) if execution_attempts > 0 else 1.0

    review_success = metrics.get('review_success', 0)
    review_attempts = metrics.get('review_attempts', 0)
    review_rate = review_success / max(1, review_attempts) if review_attempts > 0 else 1.0

    weighted_rate = (acceptance_rate * 0.5 + execution_rate * 0.3 + review_rate * 0.2)

    return weighted_rate * max_points


def _recovery_score(metrics: dict) -> float:
    """Calculate recovery effectiveness component (0-20 points).

    Based on:
    - Recovery verification rate
    - Penalty for exhausted incidents
    - Penalty for active incidents (less severe)
    """
    max_points = 20.0

    recovery_started = metrics.get('recovery_started', 0)
    recovery_verified = metrics.get('recovery_verified', 0)
    recovery_failed = metrics.get('recovery_failed', 0)
    recovery_exhausted = metrics.get('recovery_exhausted', 0)
    active_incidents = metrics.get('active_incidents', 0)

    if recovery_started == 0:
        return max_points

    verification_rate = recovery_verified / max(1, recovery_started)

    exhausted_penalty = min(10.0, recovery_exhausted * 3.0)
    failed_penalty = min(5.0, recovery_failed * 1.5)
    active_penalty = min(3.0, active_incidents * 0.5)

    score = verification_rate * max_points - exhausted_penalty - failed_penalty - active_penalty

    return max(0.0, score)


def _velocity_score(metrics: dict) -> float:
    """Calculate progress velocity component (0-15 points).

    Based on tasks completed per hour vs baseline:
    - Baseline: 0.5 tasks/hour (1 task every 2 hours)
    - 1.0+ tasks/hour: full points
    - Linear interpolation between 0 and baseline
    """
    max_points = 15.0
    baseline_velocity = 0.5

    tasks_accepted = metrics.get('tasks_accepted', 0)
    elapsed_seconds = metrics.get('elapsed_seconds', 0)

    if elapsed_seconds == 0 or tasks_accepted == 0:
        return 0.0

    velocity = tasks_accepted / (elapsed_seconds / 3600)

    if velocity >= baseline_velocity * 2:
        return max_points
    elif velocity >= baseline_velocity:
        ratio = (velocity - baseline_velocity) / baseline_velocity
        return max_points * (0.7 + ratio * 0.3)
    else:
        return max_points * (velocity / baseline_velocity) * 0.7


def _stability_score(metrics: dict) -> float:
    """Calculate stability component (0-15 points).

    Based on:
    - Time since last failure (more time = higher score)
    - Penalty for repeated failures
    - Penalty for recent exhausted incidents
    - **NEW**: Severe penalty for detected stalls
    """
    max_points = 15.0

    # Check for stalls first - this is critical
    if metrics.get('stalled'):
        stall_hours = metrics.get('stall_idle_seconds', 0) / 3600
        if stall_hours > 4:
            return 0.0  # Critical stall >4h
        elif stall_hours > 2:
            return max_points * 0.2  # Severe stall 2-4h
        else:
            return max_points * 0.4  # Warning stall <2h

    # Check for excessive runtime
    runtime_hours = metrics.get('elapsed_seconds', 0) / 3600
    if runtime_hours > 48:
        return max_points * 0.1  # Excessive runtime penalty
    elif runtime_hours > 24:
        return max_points * 0.3  # Long runtime warning

    last_failure_at = metrics.get('last_failure_at')
    current_time = time.time()

    if last_failure_at is None:
        time_score = max_points * 0.6
    else:
        time_since_failure = current_time - last_failure_at
        hours_since = time_since_failure / 3600

        if hours_since >= 4:
            time_score = max_points * 0.6
        elif hours_since >= 1:
            time_score = max_points * 0.6 * (hours_since / 4)
        else:
            time_score = max_points * 0.3 * hours_since

    repeated_failures = metrics.get('repeated_failures', 0)
    repeated_penalty = min(5.0, repeated_failures * 2.0)

    exhausted_incidents = metrics.get('exhausted_incidents', 0)
    exhausted_penalty = min(5.0, exhausted_incidents * 2.5)

    score = time_score - repeated_penalty - exhausted_penalty

    return max(0.0, score)


def _observer_score(metrics: dict) -> float:
    """Calculate observer agreement component (0-10 points).

    Based on:
    - Average observer confidence
    - Penalty for open findings
    """
    max_points = 10.0

    confidence_avg = metrics.get('observer_confidence_avg', 0.5)
    findings_open = metrics.get('observer_findings_open', 0)

    confidence_points = confidence_avg * max_points * 0.7

    findings_penalty = min(3.0, findings_open * 0.5)

    score = confidence_points + (max_points * 0.3) - findings_penalty

    return max(0.0, score)
