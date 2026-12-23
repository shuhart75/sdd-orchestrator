"""Review a frozen native draft in bounded portions before its independent verdict."""

import difflib
import json
from itertools import zip_longest

from . import proposals
from .protocol import require

# A limit on inline excerpts, not on files, the full patch or model output.
INLINE_BYTES = 16 * 1024


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def _size(value):
    return len(_json(value).encode())


def _pieces(old, new, limit):
    """Same line matching as unified_diff. Split a large edit only between lines."""
    for op, i, stop, j, end in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if op == 'equal':
            continue
        a, b, size = i, j, 0
        for left, right in zip_longest(old[i:stop], new[j:end]):
            cost = _size(left or '') + _size(right or '')
            if size and size + cost > limit:
                yield i, a, j, b
                i, j, size = a, b, 0
            a += left is not None
            b += right is not None
            size += cost
        yield i, a, j, b


def inventory(original, previous, files, proposal, limit):
    """Return reproducible coordinates separately from the transient excerpt texts."""
    delta = proposal.get('since_review', {})
    net = {c['file'] for c in proposal['changes']}
    changed = set(delta.get('files', []))
    parts, groups, excerpts = [], [[]], {}
    used = 0
    for name in sorted(net | changed):
        start = len(parts)
        comparisons = []
        if name in net:
            comparisons.append((['patch'], original[name]))
        if name in changed:
            if comparisons and previous[name] == original[name]:
                comparisons[0][0].append('since_review')
            else:
                comparisons.append((['since_review'], previous[name]))
        new = proposals._lines(files[name])
        for basis, before in comparisons:
            old = proposals._lines(before)
            for i, a, j, b in _pieces(old, new, limit - 512):
                key = f'F{len(parts) + 1}'
                row = {
                    'id': key, 'path': name, 'basis': basis,
                    'before': [i + 1, a + 1], 'after': [j + 1, b + 1],
                }
                excerpt = dict(row, old=''.join(old[i:a]), new=''.join(new[j:b]))
                parts.append(row)
                excerpts[key] = excerpt
        # Keep a file together if it fits, including its comparison with the last return.
        sizes = [(row['id'], _size(excerpts[row['id']]) + 2) for row in parts[start:]]
        if used and used + sum(size for _, size in sizes) > limit:
            groups.append([])
            used = 0
        for key, size in sizes:
            if used and used + size > limit:
                groups.append([])
                used = 0
            groups[-1].append(key)
            used += size
    # Even a no-op needs a check against the goal and criteria.
    return {
        'revision': proposal['revision'], 'base': proposal['base'],
        'patch_sha256': proposal['patch_sha256'],
        'since_review': {k: v for k, v in delta.items() if k in ('revision', 'files', 'basis')},
        'fragments': parts, 'batches': groups,
    }, excerpts


def rebuild(path, req, state):
    files, proposal = proposals.view(path, req, state)
    history = [state['receipts'][str(i)] for i in state['nodes'][0]['history']]
    previous = proposals.since_review(path, req, state, history, files, proposal)
    plan, _ = inventory(proposals.originals(path, state), previous, files, proposal, req['batch_bytes'])
    return plan


def _draft(state):
    return state['receipts'][str(state['nodes'][0]['candidate'])]


def completed(state, draft):
    """Only a fresh session for this exact assignment can close a portion."""
    result = {}
    groups = draft['review_plan']['batches']
    sessions = {draft['session'], state['receipts'][str(draft['planner'])]['session']}
    for r in state['receipts'].values():
        if r.get('target') != draft['id'] or r['action'] != 'INSPECTED':
            continue
        number = r['batch']
        require(
            r['role'] == 'inspect' and r['node'] == 0 and r['complete'] and r['text'].strip()
            and r['session'] and r['session'] not in sessions and not r.get('reused')
            and r.get('tool_guard') == 'passed' and not r.get('superseded')
            and r['cursor'] == draft['cursor'] and r['revision'] == draft['revision']
            and r['id'] > draft['id']
            and 1 <= number <= len(groups) and number not in result
            and r['fragments'] == groups[number - 1] and not missing_files(r),
            'Проверка не соответствует заданию или редакции.',
        )
        result[number] = r
        sessions.add(r['session'])
    return result


def missing_files(item):
    return [f for f in item.get('required_files', ()) if f not in item.get('read_returns', {})]


def pending(draft, done):
    return [n for n in range(1, len(draft['review_plan']['batches']) + 1) if n not in done]


def all_inspected(state):
    draft = _draft(state)
    return not pending(draft, completed(state, draft))


def validate(path, req, state, review):
    draft = _draft(state)
    plan = rebuild(path, req, state)
    require(draft.get('review_plan') == plan, 'Состав проверки не совпадает с редакцией.')
    done = completed(state, draft)
    require(
        not pending(draft, done)
        and review.get('inspections') == [done[n]['id'] for n in sorted(done)]
        and review['revision'] == draft['revision'] == plan['revision']
        and review.get('tool_guard') == 'passed' and not missing_files(review)
        and all(r['session'] != review['session'] and r['id'] < review['id'] for r in done.values()),
        'Нет независимой проверки всех частей текущей редакции.',
    )


def describe(state, report):
    node = state['nodes'][0]
    info = {'next_role': node['role'] if node['final'] is None else None}
    if 'review_gap' in state:
        info['gap'] = state['review_gap']
    if node['candidate'] is None:
        return info
    draft = _draft(state)
    done = completed(state, draft)
    info.update(
        target=draft['id'], revision=draft['revision'],
        superseded=draft['cursor'] != len(state['messages']) or node['role'] in ('control', 'edit'),
        completed={str(n): r['id'] for n, r in done.items()},
        pending=pending(draft, done),
        final_review=node['final'] if state['status'] == 'reviewed' else None,
    )
    if report:
        info['plan'] = draft['review_plan']
    return info


def schedule(req, state, entry, seconds):
    """Reserve the remaining mandatory calls, including one whole-draft review."""
    role = entry['role']
    required = {'preflight': 5, 'control': 4, 'edit': 3, 'review': 1}.get(role)
    if role in ('inspect', 'review'):
        draft = _draft(state)
        require(draft['cursor'] == entry['cursor'])
        done = completed(state, draft)
        todo = pending(draft, done)
        if role == 'inspect':
            number = todo[0]
            entry.update(batch=number, fragments=draft['review_plan']['batches'][number - 1])
            required = len(todo) + 1
        else:
            require(not todo, 'Остались непроверенные части редакции.')
            entry['inspections'] = [done[n]['id'] for n in sorted(done)]
        last = next((r for r in reversed(state['receipts'].values())
                     if r.get('target') == draft['id'] and r['role'] == role
                     and r.get('batch') == entry.get('batch') and not r.get('superseded')), None)
        if last and 'retry_of' in last and not last['complete']:
            stop(state, entry, 'interrupted_retry')
            return False
        if last and last.get('stop_reason') == 'context-limit':
            # A crash after dispatch must not give the retry another allowance.
            if any(t.get('retry_of') == last['id'] for e in state['events'] for t in e.get('tasks', ())):
                stop(state, entry, 'interrupted_retry')
                return False
            entry['retry_of'] = last['id']
    turns = req['turns'] - state['count']
    if turns < required or seconds <= required - 1:
        reason = 'turns_exhausted' if turns < required else 'budget_exhausted'
        stop(state, entry, reason, required=required, turns_left=turns, seconds_left=int(seconds))
        return False
    entry['reserve_s'] = required - 1
    return True


def stop(state, item, reason, **details):
    state['review_gap'] = dict(role=item['role'], batch=item.get('batch'), reason=reason, **details)
    state['status'] = reason if reason in ('turns_exhausted', 'budget_exhausted') else 'blocked'


def attach(path, req, state, entry, previous, files, proposal):
    """Build only from checked copies. Keep the complete diff and index off stdin."""
    original = proposals.originals(path, state)
    plan, excerpts = inventory(original, previous, files, proposal, req['batch_bytes'])
    proposal['manifest_file'] = proposals.attachment(files, 'manifest', _json(plan))
    if proposal['diff']:
        proposal['full_diff_file'] = proposals.attachment(files, 'changes', proposal['diff'])
        proposal['diff'] = ''
    if entry['role'] not in ('inspect', 'review'):
        return
    draft = _draft(state)
    require(draft['review_plan'] == plan and draft['revision'] == entry['revision'])
    proposal['originals'] = {
        c['file']: proposals.attachment(files, 'original', original[c['file']])
        for c in proposal['changes']
    }
    if previous:
        proposal['previous_files'] = {
            name: proposals.attachment(files, 'previous', previous[name])
            for name in plan['since_review']['files']
        }
    required = entry['required_files'] = []
    if entry['role'] == 'inspect':
        # No prior approval, author, analysis or other inspector in this copy.
        for field in ('analysis', 'prior_approvals', 'changes', 'versions', 'targets'):
            proposal.pop(field, None)
        if 'since_review' in proposal:
            proposal['since_review'] = {k: v for k, v in proposal['since_review'].items()
                                        if k in ('files', 'diff_file', 'revision')}
        proposal['batch'] = entry['batch']
        payload = [excerpts[key] for key in entry['fragments']]
        label = 'excerpts'
    else:
        for name in (proposal.get('full_diff_file'), proposal.get('since_review', {}).get('diff_file')):
            if name:
                required.append(name)
        payload = [
            {'id': n, 'batch': state['receipts'][str(n)]['batch'],
             'text': state['receipts'][str(n)]['text']} for n in entry['inspections']
        ]
        label = 'inspections'
    if payload and ('retry_of' in entry or _size(payload) > req['batch_bytes']):
        name = proposals.attachment(files, label, '\n'.join(_json(row) for row in payload))
        proposal[label + '_file'] = name
        required.append(name)
    else:
        proposal[label] = payload


def compact(req, entry, files, prompt):
    """Keep long histories and secondary evidence available without copying them into stdin."""
    guide, packet = prompt
    extra = {}
    retry = 'retry_of' in entry
    limit = 1024 if retry else req['batch_bytes']
    if retry and entry['role'] == 'inspect':
        for key in ('file_sets', 'inherited', 'patch_sha256', 'base', 'pending'):
            packet['proposal'].pop(key, None)
    used = 0
    for field in (
        'messages', 'feedback', 'findings', 'preflight_result', 'previous_answer',
        'previous_review', 'source_changes', 'conflicting_edits', 'preliminary',
        'execution', 'archive_index', 'history', 'prior_history', 'materials', 'advice',
    ):
        if packet.get(field):
            size = _size(packet[field])
            if used + size > limit:
                extra[field] = packet.pop(field)
            else:
                used += size
    if extra:
        packet['context_fields'] = list(extra)
        packet['context_file'] = proposals.attachment(files, 'context', _json(extra))
        guide += ('Поля из context_fields вынесены в context_file. Прочти их по read_paths '
                  'и учти при проверке и принятии решения.\n')
        if 'required_files' in entry:
            entry['required_files'].append(packet['context_file'])
    return guide, packet
