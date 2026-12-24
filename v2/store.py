"""Private, project-bound checkpoints. A single owner runs models, clients use a short lock."""

import os
import time
from contextlib import contextmanager

from bootstrap import app_root
from controller import digest, read, save
from managed_reads import checked
from platform_support import FileLock
from read_advice import NAME

from . import proposals, review_batches, rule_review, sources
from . import findings as returns
from .execution import boundaries, execution
from .native import archive_path
from .protocol import fingerprint, require


def scope(project):
    return checked(checked(app_root() / 'v2') / fingerprint(os.path.normcase(str(project))))


def folder(project, key):
    require(isinstance(key, str) and NAME.fullmatch(key), 'Проверьте ключ группы.')
    return checked(scope(project) / fingerprint(key))


@contextmanager
def lock(path, name='update.lock'):
    mutex = FileLock(checked(path / name))
    until = time.monotonic() + 15
    while True:
        try:
            mutex.__enter__()
            break
        except BlockingIOError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.03)
    try:
        yield
    finally:
        mutex.__exit__(None, None, None)


def owner_live(path):
    try:
        with FileLock(checked(path / 'owner.lock')):
            return False
    except BlockingIOError:
        return True


def checkpoint(path, state, event, **detail):
    state['events'].append(
        dict(seq=len(state['events']) + 1, at=time.time(), event=event, **detail)
    )
    save(checked(path / 'state.json'), {'data': state, 'checksum': fingerprint(state)})


def load(path):
    packet = read(checked(path / 'state.json'))
    state = packet['data']
    require(packet['checksum'] == fingerprint(state))
    req = read(checked(path / 'request.json'))
    require(state['binding'] == fingerprint(req) and path == folder(req['project'], req['key']))
    if req.get('review_batches'):
        # Versions 1–3 always required the OS guard. Never infer a weaker
        # mode from a missing flag, including on a resumed assignment.
        require(req['schema'] == 1 or rule_review.enabled(req))
        require(req.get('native_edit') and not req.get('allow_agent'))
        require(req.get('guarded_tools') is True or (
            req['schema'] == rule_review.SCHEMA and req.get('guarded_tools') is False
        ))
    else:
        require(req['schema'] == 1)
    return req, state


def attempts(path, number):
    require(type(number) is int and number > 0)
    return checked(path / ('turn-' + str(number)))


def verify(path, item):
    if item.get('outputs'):
        proposals.batch(path, item)
    if item.get('id') and item.get('stream'):
        directory = attempts(path, item['id'])
        require(
            digest(checked(directory / 'stdout.jsonl')) == item['stream']
            and digest(checked(directory / 'prompt.txt')) == item['prompt']
        )
        for child in item.get('native', {}).get('children', ()):
            if child.get('archive'):
                require(
                    digest(archive_path(directory, child['number'])) == child['archive'],
                    'Изменился сохранённый ответ исполнителя.',
                )
    return item


def remaining(req):
    return max(0, req['started'] + req['budget'] - time.time())


def phase(path, req, state):
    status = state['status']
    if status == 'cancelling' and not owner_live(path):
        return 'cancelled'
    if status == 'running' and not owner_live(path):
        return 'interrupted'
    if status == 'queued' and time.time() - state['events'][-1]['at'] > 30 and not owner_live(path):
        return 'interrupted'
    if status in ('question', 'paused', 'queued') and remaining(req) <= 0:
        return 'budget_exhausted'
    return status


def findings(req, state):
    return [
        dict(item, source='review', action='REVISE')
        for item in req.get('previous', {}).get('findings', [])
    ] + [
        {
            'key': req['key'],
            'id': r['id'],
            'target': r['target'],
            'text': r['text'],
            'source': 'review',
            'action': 'REVISE',
            'revision': r.get('revision'),
        }
        for r in state['receipts'].values()
        if r['action'] == 'REVISE' and r['role'] == 'review' and r['node'] == 0
    ]


def approved(state, *, path=None, req=None):
    """Validate the decision on the saved revision, independently of live file freshness."""
    require(state['status'] == 'reviewed', 'Нужна завершённая проверенная группа v2.')
    receipts = state['receipts']
    node = state['nodes'][0]
    review = receipts[str(node['final'])]
    candidate = receipts[str(node['candidate'])]
    if (req or {}).get('review_batches') or 'review_plan' in candidate or 'inspections' in review:
        require(req and req.get('review_batches') and path is not None)
        review_batches.validate(path, req, state, review)
    if 'native_base' in state:
        require(candidate['revision'] == review['revision'] == state['native_base'])
    if 'outputs' in candidate:
        planner = receipts[str(candidate['planner'])]
        require(
            planner['role'] == 'control'
            and planner['action'] == 'BRIEF'
            and planner['complete']
            and candidate['complete']
            and planner['session'] not in (candidate['session'], review['session'])
            and planner['revision'] == candidate['input_revision']
            and planner['cursor'] == candidate['cursor'] == review['cursor']
            and candidate['revision'] == review['revision']
        )
    require(
        review['action'] == 'APPROVE'
        and review['role'] == 'review'
        and review['complete']
        and review['session']
        and review['session'] != candidate['session']
        and candidate['role'] == ('edit' if 'outputs' in candidate else 'control')
        and candidate['action'] == 'DRAFT'
        and review['target'] == candidate['id']
        and review['node'] == candidate['node'] == 0
        and review['cursor'] == len(state['messages'])
        and not state['active']
    )
    return candidate, review


def snapshot(project, key, *, report=False, after=0):
    path = folder(project, key)
    req, state = load(path)
    return describe(path, req, state, report=report, after=after)


def describe(path, req, state, *, report=False, after=None):
    """Use a single revision for the active nodes, result and review linkage."""
    status = phase(path, req, state)
    active = []
    started = False
    if status == 'running':
        for entry in state['active']:
            item = dict(entry)
            activity = checked(attempts(path, item['id']) / 'activity.json')
            if activity.is_file():
                data = read(activity)
                started |= bool(data.get('root_started_at'))
                if 'native' in data:
                    item['native'] = data['native']
                item.update(
                    calls=data['tool_calls'],
                    results=data['tool_results'],
                    pending=data.get('pending_tools', []),
                    idle_s=int(
                        data['idle_seconds'] + max(0, time.time() - activity.stat().st_mtime)
                    ),
                )
            active.append(item)
    events = state['events']
    receipts = state['receipts']
    warnings = [
        {
            'id': r['id'],
            'role': r['role'],
            'errors': r.get('errors', []),
            'denials': r.get('denials', []),
            'pending': r.get('pending', []),
        }
        for r in receipts.values()
        if r.get('errors') or r.get('denials') or r.get('pending')
    ]
    info = {
        'key': req['key'],
        'execution': execution(req, state, details=report),
        'status': status,
        'last_seq': len(events),
        'active': active,
        'remaining_s': int(remaining(req)),
        'sessions': state['count'],
        'warnings': warnings,
        'message_count': len(state['messages']),
        'dispatched_through': state['sent'],
        'pause_requested': state['pause'],
        'review_passed': False,
    }
    if 'revision_of' in req:
        info['revision_of'] = req['revision_of']
    if 'seed_proposal' in req:
        info['seed_proposal'] = req['seed_proposal']
    if 'combined_from' in req:
        info['combined_from'] = (
            req['combined_from']
            if report
            else [
                {'key': item['key'], 'revision': item['revision']} for item in req['combined_from']
            ]
        )
    info['phase'] = (
        'autonomous'
        if status == 'running' and (started or state['started'])
        else 'preparing'
        if status in ('queued', 'running')
        else 'finished'
        if status in ('reviewed', 'cancelled')
        else 'attention'
    )
    if status == 'reviewed' and not report:
        info.pop('review_passed')
    if req.get('review_batches'):
        if status == 'reviewed' and not report:
            approved(state, path=path, req=req)
        info['batch_review'] = review_batches.describe(req, state, report)
    if status == 'question':
        info['question'] = state['question']
        info['waiting_s'] = max(0, int(time.time() - events[-1]['at']))
    if after is not None:
        info['events'] = events[after:]
    if 'proposal' in req:
        proposals.describe(path, req, state, info, report)
        status = info['status']
    if rule_review.tracks_findings(req):
        returns.describe(req, state, info, report)
        if report and state.get('late_results'):
            info['late_results'] = state['late_results']
    if report:
        if 'role_models' in req:
            info['role_models'] = req['role_models']
        if 'native_base' in state:
            req = sources.context(req, state)
            sources.inputs(path, state, verify_history=True)
            info['source_snapshot'] = state['native_base']
            if 'source_updates' in state:
                info['source_updates'] = state['source_updates']
        info.update(
            boundaries=boundaries(req),
            preflight=req.get('preflight'),
            preflight_id=state.get('preflight_id'),
        )
        if 'preflight_id' in state:
            info['preflight_result'] = receipts[str(state['preflight_id'])]['text']
        info.update(goal=req['goal'], criteria=req['criteria'], messages=state['messages'])
        info['findings'] = findings(req, state)
        if 'previous' in req:
            info['feedback'] = [dict(f, source='lead') for f in req['previous']['feedback']]
            info['prior_messages'] = req.get('prior_messages', [])
        for item in receipts.values():
            verify(path, item)
        if receipts:
            info['last_response'] = next(reversed(receipts.values()))['text']
        if status == 'reviewed':
            candidate, review = approved(state, path=path, req=req)
            info.update(answer=candidate['text'], review=review['text'], review_passed=True)
            info.pop('last_response', None)
    return info


def inbox(project):
    root = scope(project)
    if not root.exists():
        return []
    output = []
    for path in root.iterdir():
        if path.is_symlink() or not path.is_dir() or not (path / 'state.json').is_file():
            continue
        try:
            req, state = load(path)
            status = phase(path, req, state)
            if 'proposal' in req and status == 'reviewed':
                status = describe(path, req, state)['status']
            output.append(
                {
                    'key': req['key'],
                    'status': status,
                    'last_seq': len(state['events']),
                }
            )
        except (OSError, ValueError, KeyError, TypeError):
            output.append({'status': 'unreadable'})
    return output
