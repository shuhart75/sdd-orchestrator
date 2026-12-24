"""Facts about v2 work. Model-authored text is never a source of session counts."""

from collections import Counter


def _observed_peak(reads):
    # Only compare monotonic times within a single owner process. Two generations
    # can be on opposite sides of a reboot. Ties do not establish overlap.
    points = []
    for item in reads:
        if 'live_ns' in item:
            start, end = item['live_ns']
            points.extend(((item['generation'], start, 1), (item['generation'], end, -1)))
    if reads and not points:
        return None
    current = peak = 0
    for _, _, delta in sorted(points):
        current += delta
        peak = max(peak, current)
    return peak


def execution(req, state, *, details=False):
    """Dispatched attempts, CLI sessions and usable results are different counts."""
    receipts = [r for r in state['receipts'].values() if r['id'] != 0]
    observed = [r for r in receipts if r.get('session') and not r.get('reused')]
    reads = [r for r in observed if r['role'] == 'read']
    edits = [r for r in observed if r['role'] == 'edit']
    summary = {
        'jobs_limit': req['jobs'],
        'initial_reads': len(req.get('read_tasks', ())),
        'dispatched': state['count'],
        'received': len(receipts),
        'sessions_by_role': dict(Counter(r['role'] for r in observed)),
        'read_sessions': len(reads),
        'read_attempts': sum(r['role'] == 'read' for r in receipts),
        'usable_reads': sum(r['complete'] and not r.get('superseded') for r in reads),
        'timed_reads': sum('live_ns' in r for r in reads),
        'observed_read_peak': _observed_peak(reads),
        # Include successes, even when this attempt has no incidents. Old
        # receipts only have aggregate calls, never infer their outcomes.
        'tool_activity': [
            {
                'id': r['id'],
                'role': r['role'],
                **({'outcomes': r['tool_outcomes']} if 'tool_outcomes' in r else
                   {'calls_only': r.get('tools')}),
                **({'gaps': r['tool_gaps']} if r.get('tool_gaps') else {}),
                **({'nested_events': r['nested_tool_events']} if r.get('nested_tool_events') else {}),
            }
            for r in receipts
            if r.get('tools') or r.get('tool_outcomes') or r.get('tool_gaps')
            or r.get('nested_tool_events')
        ],
        'incidents': [
            {
                'id': r['id'],
                'role': r['role'],
                'tools': r.get('tools'),
                'denied': sorted({d.get('tool_name', 'unknown') for d in r.get('denials', [])}),
                'errors': len(r.get('errors', [])),
                'pending': r.get('pending', []),
                **({'read_failures': r['read_failures']} if r.get('read_failures') else {}),
            }
            for r in receipts
            if r.get('errors') or r.get('denials') or r.get('pending')
        ],
        'child_controllers': len(
            {r['node'] for r in observed if r['node'] and r['role'] == 'control'}
        ),
    }
    if req.get('native'):
        # Never add notifications to the number of external sessions or OS processes.
        groups = [r['native'] for r in observed if 'native' in r]
        children = [c for group in groups for c in group['children']]
        summary['native'] = {
            'attempted': sum(g['attempted'] for g in groups),
            'started': sum(g['started'] for g in groups),
            'launch_errors': sum(g['launch_errors'] for g in groups),
            'outstanding_at_exit': sum(g['outstanding'] for g in groups),
            'peak_outstanding': max((g['peak_outstanding'] for g in groups), default=0),
            'notifications': dict(Counter(c['status'] for c in children if 'status' in c)),
            'saved_journals': sum(c.get('journal') == 'saved' for c in children),
            'missing_journals': sum(c.get('journal') == 'unavailable' for c in children),
        }
    if 'proposal' in req:
        summary.update(edit_sessions=len(edits), observed_edit_peak=_observed_peak(edits))
        # Preserve the per-file attempt index even after a controller checkpoint.
        summary['edit_history'] = {}
        for r in sorted(receipts, key=lambda item: item['id']):
            if r['role'] == 'edit' and r.get('file'):
                summary['edit_history'].setdefault(r['file'], []).append(
                    {'id': r['id'], 'planner': r['planner'], 'action': r.get('action')}
                )
            for name in r.get('outputs', {}):
                summary['edit_history'].setdefault(name, []).append(
                    {'id': r['id'], 'planner': r['planner'], 'action': r['action']}
                )
    if details:
        summary['attempts'] = [
            {
                'id': r['id'],
                'node': r['node'],
                'parent': state['nodes'][r['node']]['parent'],
                'role': r['role'],
                'action': r.get('action'),
                'target': r.get('target'),
                'session_seen': bool(r.get('session')),
                'reused': r.get('reused', False),
                'complete': r['complete'],
                'superseded': r.get('superseded', False),
                'task': r['task'] if r['node'] else None,
                'generation': r.get('generation'),
                'live_ns': r.get('live_ns'),
                'tools': r.get('tools'),
                **{
                    key: r[key]
                    for key in (
                        'model_requested',
                        'model',
                        'model_identity',
                        'client_version',
                        'permission_mode',
                        'usage',
                        'started_at',
                        'elapsed_s',
                        'tool_events',
                        'tool_gaps',
                        'nested_tool_events',
                        'exit_code',
                        'terminal',
                        'cancelled',
                        'timed_out',
                        'idle_timeout',
                        'stop_reason',
                        'tool_guard',
                        'tool_check',
                        'revision',
                        'input_revision',
                        'input_hashes',
                        'outputs',
                        'edit_calls',
                        'file_check',
                        'finding_ids',
                        'finding_delivery',
                        'outside_editor_scope',
                        'editor_settings',
                        'rejected_copy',
                        'conflicting_targets',
                        'planner',
                        'file',
                        'input_sha256',
                        'output_sha256',
                        'read_file_paths',
                        'read_returns',
                        'shared',
                        'prompt_bytes',
                        'diff_chars',
                        'full_diff_chars',
                        'diff_attachment',
                        'diff_read_observed',
                        'summary_delivery',
                        'brief_delivery',
                        'undelivered_summary',
                        'undelivered_brief',
                        'batch',
                        'fragments',
                        'links',
                        'inspections',
                        'retry_of',
                        'missing_files',
                        'reserve_s',
                        'recovery',
                        'native',
                    )
                    if key in r
                },
            }
            for r in sorted(receipts, key=lambda x: x['id'])
        ]
    return summary


def boundaries(req, role=None):
    writing = 'native_edit' in req
    editor = writing and role == 'edit'
    modes = {'control': 'plan', 'edit': 'default', 'review': 'plan'}
    if req.get('review_batches'):
        modes['inspect'] = 'plan'
    if 'preflight' in req:
        modes['preflight'] = 'plan'
    return {
        **({'guarded_tools': req['guarded_tools']} if 'guarded_tools' in req else {}),
        **(
            {'approval_modes': modes}
            if writing and role is None
            else {'approval_mode': 'default' if editor else 'plan'}
        ),
        'writes_authorized': editor,
        **(
            {
                'editor_mode': 'default',
                'copy_edit_targets': req['native_edit'],
                'project_writes_authorized': False,
            }
            if writing
            else {}
        ),
        **(
            {
                'native': True,
                'temporary_agent': req.get('allow_agent', False)
                and (not writing or role in (None, 'control')),
                'references': req.get('native_inputs', req.get('proposal', {})).get(
                    'references', []
                ),
            }
            if req.get('native')
            else {}
        ),
        **({'proposal': req['proposal']} if 'proposal' in req else {}),
        **({'references_from': req['references_from']} if 'references_from' in req else {}),
        'restrictions': req.get('restrictions', []),
        'facts': req.get('facts', []),
    }
