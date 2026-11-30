"""New runtime code gets a bounded retry budget without erasing saved work."""
import hashlib
import json
import logging
import re
from pathlib import Path
from logging_setup import get_logger

logger = None  # Initialized on first use


def runtime_revision():
    root = Path(__file__).parent
    digest = hashlib.sha256()
    for path in sorted(root.glob('*.py')):
        if path.name.startswith('test_'):
            continue
        digest.update(path.name.encode('utf-8') + b'\0')
        digest.update(path.read_bytes())
    actual = digest.hexdigest()
    # Extraction may relocate modules and add launch adapters without changing
    # execution semantics. Only the exact packaged bytes can retain that one
    # source revision; any later runtime change gets its ordinary new budget.
    mapping = root/'runtime-compatibility.json'
    try:
        if mapping.is_symlink():
            return actual
        with mapping.open('rb') as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return actual
        value = json.loads(raw)
        if (not isinstance(value, dict) or type(value.get('schema')) is not int
                or value['schema'] != 1
                or set(value) != {'schema', 'extracted_revision', 'packaged_revision'}):
            return actual
        for key in ('extracted_revision', 'packaged_revision'):
            if not isinstance(value[key], str) or not re.fullmatch('[0-9a-f]{64}', value[key]):
                return actual
        if actual == value['packaged_revision']:
            return value['extracted_revision']
    except (OSError, ValueError, TypeError, RecursionError):
        pass  # Missing/invalid migration metadata is never execution authority.
    return actual


def renew(state, defaults, revision):
    """Archive counters only; callers keep safety/external gates and receipts."""
    global logger
    if logger is None:
        logger = get_logger(__name__)

    if state.get('runtime_revision') == revision:
        return False

    old_revision = state.get('runtime_revision', 'legacy')
    counters_changed = any(state.get(key, default) != default for key, default in defaults.items())

    if counters_changed:
        state.setdefault('budget_history', []).append({
            'runtime_revision': old_revision,
            'counters': {key: state.get(key) for key in defaults}})
        logger.info('Budget renewed: old_revision=%s new_revision=%s counters_archived=%s',
                   old_revision[:12], revision[:12], list(defaults.keys()))
    else:
        logger.debug('Budget revision updated: old_revision=%s new_revision=%s no_counter_changes',
                    old_revision[:12], revision[:12])

    state.update(defaults)
    state['runtime_revision'] = revision
    return True
