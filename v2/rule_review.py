"""Check links and coverage of model-authored arguments, never their meaning."""

from .protocol import require

SCHEMA = 4


def enabled(req):
    return req.get('schema') in (2, 3, SCHEMA)


def tracks_findings(req):
    return req.get('schema') in (3, SCHEMA)


def _blocks(body, kinds):
    """A short link line introduces each free-form argument."""
    result = []
    for line in body.splitlines():
        fields = line.split()
        if fields and fields[0] == 'SDD':
            require(len(fields) >= 4 and fields[1] in kinds,
                    'Нужны вид вывода, ссылки и основание.')
            refs = fields[2:]
            require(len(set(refs)) == len(refs), 'Повтор ссылки в одном выводе.')
            result.append((fields[1], refs, []))
        elif result:
            result[-1][2].append(line)
        else:
            require(not line.strip(), 'Начните с привязки первого вывода.')
    require(result, 'Нет выводов для проверки.')
    for kind, refs, lines in result:
        text = '\n'.join(lines).strip()
        require(text, 'Нет обоснования для ' + ' '.join(refs))
        yield kind, refs, text


def _links(refs, allowed, plan):
    sources = [k for k in refs if k == 'TASK' or k in plan['source_ids']]
    links = [k for k in refs if k in allowed]
    require(len(links) + len(sources) == len(refs), 'Ссылка вне текущего задания или снимка.')
    require(links and sources, 'Укажите предмет проверки и источник основания.')
    return links, sources


def inspect(plan, item, body):
    assigned = set(item['fragments'] or ['NONE'])
    joint = item.get('links', [])
    # A first pass may discover a related fragment anywhere in the manifest.
    allowed = assigned if joint else {f['id'] for f in plan['fragments']} or {'NONE'}
    rows = []
    for kind, refs, text in _blocks(body, ('RULE', 'ISSUE', 'EDITORIAL')):
        links, sources = _links(refs, allowed, plan)
        require(assigned.intersection(links), 'Вывод не относится к текущей порции.')
        rows.append({
            'id': f'R{item["id"]}.{len(rows) + 1}', 'kind': kind,
            'fragments': links if links != ['NONE'] else [], 'sources': sources, 'text': text,
        })
    missing = set(item['fragments']).difference(k for row in rows for k in row['fragments'])
    require(not missing, 'Без вывода остались ' + ', '.join(sorted(missing)))
    for group in joint:
        require(any(set(group) <= set(row['fragments']) for row in rows),
                'Нет совместной проверки ' + ', '.join(group))
    return rows


def links(plan, done):
    """Deduplicate identical cross-portion requests without guessing related rules."""
    result = {}
    for number, receipt in sorted(done.items()):
        if number > len(plan['batches']):
            continue
        local = set(plan['batches'][number - 1])
        for row in receipt.get('rule_checks', ()):
            group = row['fragments']
            if not local.issuperset(group):
                result.setdefault(frozenset(group), group)
    return list(result.values())


def checks(done):
    return [row for _, r in sorted(done.items()) for row in r['rule_checks']]


def _recheck(decision, refs, text, addresses, index, plan):
    require(refs[0] in addresses, 'Нужен один адрес прежнего замечания.')
    address = addresses[refs[0]]
    path = address['path']
    fragments = {r['id'] for r in plan['fragments'] if r['path'] == path}
    related = {key for key, row in index.items()
               if path is None or fragments.intersection(row['fragments'])}
    ids, sources = _links(refs[1:], related or {'NONE'}, plan)
    if decision == 'FIXED':
        require(address['changed'], 'Файл по адресу ' + refs[0] + ' не изменился после возврата.')
    linked = {f for key in ids if key in index for f in index[key]['fragments']}
    return {'address': refs[0], 'decision': decision, 'checks': ids if related else [],
            'locations': [r for r in plan['fragments'] if r['id'] in linked],
            'sources': sources, 'text': text}


def resolve(plan, done, body, action, addresses=None):
    """Every recorded conclusion needs a disposition, including editorial claims."""
    index = {row['id']: row for row in checks(done)}
    pending = set(index)
    rows, rechecks = [], []
    remaining = dict(addresses or {})
    kinds = ('KEEP', 'FIX') + (('FIXED', 'OPEN', 'DISMISS') if remaining else ())
    for decision, refs, text in _blocks(body, kinds):
        if decision not in ('KEEP', 'FIX'):
            rechecks.append(_recheck(decision, refs, text, remaining, index, plan))
            del remaining[refs[0]]
            continue
        ids, sources = _links(refs, index, plan)
        require(pending.issuperset(ids), 'Повторное решение по одному выводу.')
        if decision == 'KEEP' and any(index[k]['kind'] == 'ISSUE' for k in ids):
            require(len(ids) == 1, 'Отклонённое замечание требует отдельного обоснования.')
        pending.difference_update(ids)
        fragments = list(dict.fromkeys(f for key in ids for f in index[key]['fragments']))
        rows.append({'decision': decision, 'checks': ids, 'fragments': fragments,
                     'sources': sources, 'text': text})
    require(not pending, 'Нет решения по ' + ', '.join(sorted(pending)))
    require(not remaining, 'Нет повторной проверки ' + ', '.join(remaining))
    fixes = [row for row in rows if row['decision'] == 'FIX']
    unresolved = [row for row in rechecks if row['decision'] == 'OPEN']
    for row in unresolved:
        if row['checks']:
            fix = next((r for r in fixes if set(row['checks']) <= set(r['checks'])), None)
            require(fix, 'Для открытого замечания нужно единое решение FIX по его выводам.')
            fix.setdefault('continues', []).append(row['address'])
    require((action == 'REVISE') == bool(fixes or unresolved),
            'Итоговое решение расходится с перечнем необходимых исправлений.')
    return rows, rechecks
