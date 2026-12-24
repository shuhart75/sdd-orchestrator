"""Project formal returns from immutable receipts. No mutable 'closed' flag."""

import json
from collections import Counter

from . import proposals, tool_guard
from .protocol import fingerprint, require


def _open(req, receipt, plan, decision, number, continued):
    key = f'D{receipt["id"]}.{number}'
    addresses = []
    seen = {}
    for part in plan['fragments'] or [{'id': 'NONE', 'path': None}]:
        if part['path'] is not None and part['id'] not in decision['fragments']:
            continue
        # The net patch and the correction can describe exactly the same current lines.
        # Keep both comparisons, but ask once. Distinct deletions have no current lines.
        start, stop = part.get('after', (0, 0))
        location = (part['path'], start, stop) if start < stop else part['id']
        if location in seen:
            seen[location].setdefault('also_compared', []).append(part)
            continue
        seen[location] = dict(part, address=key + '.' + part['id'], reviews=[])
    for address in seen.values():
        if continued[address['path']]:
            continued[address['path']] -= 1
        else:
            addresses.append(address)
    if addresses:
        return {
            'id': key, 'key': req['key'], 'source': 'review', 'action': 'REVISE',
            'review_id': receipt['id'], 'target': receipt['target'],
            'revision': receipt['revision'], 'cursor': receipt['cursor'],
            'checks': decision['checks'], 'sources': decision['sources'], 'text': decision['text'],
            'source_paths': {k: plan['source_ids'][k] for k in decision['sources'] if k != 'TASK'},
            'addresses': addresses, 'editors': [],
        }


def addresses(cards):
    return {a['address']: a for card in cards for a in card['addresses']}


def _outside_diff(cards, plan):
    paths = {a['path'] for a in addresses(cards).values() if a['path']}
    return sorted(paths.difference(f['path'] for f in plan['fragments']))


def project(req, state, *, before=None):
    """Rebuild the trail in attempt order, even after a restart or an empty edit."""
    receipts = state['receipts']
    cursor = len(state['messages']) if before is None else receipts[str(before)]['cursor']
    cards = []
    draft = None
    for item in sorted(receipts.values(), key=lambda r: r['id']):
        if before is not None and item['id'] >= before:
            break
        if item['role'] == 'edit':
            if item['action'] == 'DRAFT':
                draft = item
            for card in cards:
                card['editors'].append({
                    'id': item['id'], 'planner': item['planner'],
                    'delivery': item.get('finding_delivery', 'unobserved'),
                    'action': item['action'], 'revision': item['revision'],
                    'files': sorted(item.get('outputs', {})),
                })
        if item['action'] not in ('REVISE', 'APPROVE'):
            continue
        require(draft and draft['id'] == item['target'] and draft['revision'] == item['revision'])
        index = addresses(cards)
        for row in item['rechecks']:
            address = index[row['address']]
            address['reviews'].append(dict(row, review_id=item['id'], target=item['target'],
                                           revision=item['revision'], cursor=item['cursor']))
        for number, fix in enumerate((r for r in item['resolutions'] if r['decision'] == 'FIX'), 1):
            # A current FIX may describe the remaining location of an earlier defect.
            # Keep the old addresses. Never collapse extra occurrences in the same file.
            continued = Counter(index[key]['path'] for key in fix.get('continues', ()))
            card = _open(req, item, draft['review_plan'], fix, number, continued)
            if card:
                cards.append(card)
    for card in cards:
        original = receipts[str(card['target'])]['review_plan']['target_hashes']
        current = draft['review_plan']['target_hashes']
        for address in card['addresses']:
            path = address['path']
            address['changed'] = (original != current if path is None
                                  else original[path] != current[path])
            reviews = address['reviews']
            if not reviews or reviews[-1]['decision'] == 'OPEN':
                address['status'] = 'open'
            elif reviews[-1]['target'] != draft['id'] or reviews[-1]['cursor'] != cursor:
                address['status'] = 'recheck'
            else:
                address['status'] = 'fixed' if reviews[-1]['decision'] == 'FIXED' else 'dismissed'
    return cards


def _packet(cards):
    # Avoid quadratic prompt growth. Older reviews and editor replies are available by id.
    result = []
    for card in cards:
        row = {k: v for k, v in card.items() if k not in ('addresses', 'editors')}
        row['addresses'] = []
        for a in card['addresses']:
            part = {k: v for k, v in a.items() if k != 'reviews'}
            if a['reviews']:
                part['last_review'] = a['reviews'][-1]
            row['addresses'].append(part)
        result.append(row)
    return result


def attach(req, state, entry, files, proposal, plan):
    if entry['role'] not in ('control', 'edit', 'review'):
        return
    cards = project(req, state)
    if not cards:
        return
    rows = _packet(cards)
    entry['finding_ids'] = [row['id'] for row in rows]
    entry['finding_digest'] = fingerprint(rows)
    data = '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)
    if entry['role'] == 'review' or len(data.encode()) > req['batch_bytes']:
        name = proposals.attachment(files, 'returns', data)
        entry['findings_file'] = proposal['findings_file'] = name
    else:
        proposal['returned'] = rows
    if entry['role'] == 'review':
        # A reverted passage can disappear from both diffs on a later pass.
        absent = _outside_diff(cards, plan)
        if absent:
            proposal['recheck_files'] = absent
            entry['required_files'].extend(absent)


def delivery(item):
    name = item.get('findings_file')
    if name:
        return 'file' if item.get('read_returns', {}).get(name) else 'unobserved'
    return 'prompt' if item.get('session') else 'unobserved'


def verify_delivery(item, cards):
    if cards:
        require(item.get('finding_ids') == [card['id'] for card in cards]
                and (item['role'] != 'review' or item.get('findings_file'))
                and item.get('finding_digest') == fingerprint(_packet(cards))
                and item.get('finding_delivery') == delivery(item) != 'unobserved',
                'Не подтверждена передача замечаний для этой редакции.')


def verify_round(req, state, draft, review):
    """Replay the exact packet at each handoff, before and after the edit."""
    planner = state['receipts'][str(draft['planner'])]
    require(planner['action'] == 'BRIEF' and draft['action'] == 'DRAFT'
            and planner['id'] < draft['id'] < review['id']
            and planner['revision'] == draft['input_revision']
            and review['cursor'] == draft['cursor'] == planner['cursor']
            and review['planner'] == planner['id']
            and len({r['session'] for r in (planner, draft, review)}) == 3)
    for item, role in ((planner, 'control'), (draft, 'edit'), (review, 'review')):
        require(item['role'] == role and item['node'] == 0 and item['complete']
                and item['session'] and tool_guard.confirmed(req, item)
                and not item.get('superseded') and not item.get('reused')
                and all(item.get('read_returns', {}).get(f) for f in item.get('required_files', ())))
        cards = project(req, state, before=item['id'])
        verify_delivery(item, cards)
    require(all(review.get('read_returns', {}).get(name)
                for name in _outside_diff(cards, draft['review_plan'])))
    return addresses(cards)


def describe(req, state, info, report):
    cards = project(req, state)
    summary = info['batch_review']
    summary['schema'] = req['schema']
    if info['status'] == 'stale' or info.get('proposal', {}).get('sources_current') is False:
        for a in addresses(cards).values():
            if a['status'] != 'open':
                a['status'] = 'recheck'
    pending = summary['open_findings'] = []
    for card in cards:
        for a in card['addresses']:
            if a['status'] not in ('open', 'recheck'):
                continue
            row = {k: a[k] for k in ('address', 'path', 'after', 'status') if k in a}
            row['review_id'] = card['review_id']
            if card['editors']:
                last = card['editors'][-1]
                row.update(editor_id=last['id'], delivery=last['delivery'])
            pending.append(row)
    if report:
        summary['finding_history'] = cards
