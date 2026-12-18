"""Create a new assignment from a verified v2 result without reopening the parent."""

from pathlib import Path

from controller import read, save
from managed_reads import checked

from . import proposals
from .protocol import fingerprint, require
from .store import approved, findings, folder, load, verify


def archive(path, req):
    if 'previous' not in req:
        return []
    data = read(checked(path / 'archive.json'))
    require(fingerprint(data) == req['previous']['checksum'], 'Изменился архив ответов.')
    return data


def prepare(path, req, source, feedback):
    """A finished source is immutable. Never use an exported report as authority."""
    project = Path(req['project'])
    parent = folder(project, source)
    old, state = load(parent)
    candidate, review = approved(state)
    require(old['key'] == source and old['project'] == req['project'])
    for r in state['receipts'].values():
        verify(parent, r)
    for field in (
        'goal',
        'criteria',
        'review',
        'facts',
        'restrictions',
        'preflight',
        'profile',
        'topics',
        'materials',
        'proposal',
    ):
        if field in old:
            req[field] = old[field]
    req['prior_messages'] = old.get('prior_messages', []) + state['messages']
    origin = req['revision_of'] = {
        'key': source,
        'binding': state['binding'],
        'answer_id': candidate['id'],
        'review_id': review['id'],
        'last_seq': len(state['events']),
    }
    prior = old.get('previous', {})
    previous = req['previous'] = {
        'answer': candidate['text'],
        'feedback': prior.get('feedback', []) + [{'key': req['key'], 'text': feedback}],
        'findings': findings(old, state),
        'sessions': sorted(
            set(prior.get('sessions', []))
            | {r['session'] for r in state['receipts'].values() if r.get('session')}
        ),
    }
    # Only include responses already visible to the root, never the private lead note.
    records = archive(parent, old)
    for number in state['nodes'][0]['history']:
        item = state['receipts'][str(number)]
        records.append(
            {
                'key': source,
                'id': number,
                'role': item['role'],
                'text': item['text'],
                'complete': item['complete'],
                'action': item['action'],
                'superseded': item.get('superseded', False),
                'errors': item.get('errors', []),
                'denials': item.get('denials', []),
                'pending': item.get('pending', []),
            }
        )
    save(checked(path / 'archive.json'), records)
    previous['checksum'] = fingerprint(records)
    previous['index'] = [
        {
            'index': i,
            'key': r['key'],
            'id': r['id'],
            'role': r['role'],
            'length': len(r['text']),
            'complete': r['complete'],
            'superseded': r['superseded'],
        }
        for i, r in enumerate(records, 1)
    ]
    if 'proposal' not in req:
        return None
    result, summary = proposals.view(parent, old, state)
    require(
        not summary['pending']
        and candidate['revision'] == review['revision'] == summary['revision']
    )
    origin['revision'] = summary['revision']
    plan = proposals.freeze(project, path, req['proposal'])
    changes, conflicts = proposals.inherit(path, plan, proposals.originals(parent, state), result)
    origin.update(changed_sources=sorted(changes), conflicting_targets=sorted(conflicts))
    previous.update(source_changes=changes, conflicting_edits=conflicts)
    return plan
