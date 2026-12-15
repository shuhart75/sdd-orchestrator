"""Read-only bridge from a verified tracker release preview to delegated evidence review."""
import argparse
from functools import partial
import json
from pathlib import Path
import re
import subprocess
import sys

from bootstrap import app_root
from controller import digest, read, save
import delegation
from mcp_recovery import Deferred
from managed_reads import checked
from mcp_batch import Batch, check, unpack, MAX_RAW
from platform_support import FileLock
from read_contract import InvalidEvidence, request_for, sha, unique_fields
from read_discovery import MCP_NAME

KEY = re.compile(r'[A-Z][A-Z0-9_]{0,48}-[0-9]{1,12}')
FIELDS = ['key', 'summary', 'status', 'suit', 'assignee', 'labels', 'priority',
          'attributes', 'created_at', 'updated_at']
FILTER = ['workflow_status', 'assigned_to']
GOAL = (
    'Сверь свежие статусы и исполнителей карточек с прежним снимком и строками реестра '
    'по каждому ключу. Назови расхождения и ограничения. Проверь охват источников истории, '
    'отдельно укажи пропуски, QA и полноту состава релиза. Считай отдельно карточки и строки. '
    'Это предварительная сверка. Без history-review запрещено предлагать даты, применение '
    'и объявлять актуализацию завершённой. Не считай выборку известных ключей полным релизом.'
)


def command(project, script, *args):
    entry = project / 'scripts' / script
    check(entry.is_file() and entry.resolve() == entry, 'missing_project_command')
    run = subprocess.run([sys.executable, '-B', str(entry), *args], cwd=project, timeout=180,
                         capture_output=True, stdin=subprocess.DEVNULL)
    if script == 'workspace.py':
        check(not run.returncode and run.stdout.strip(), 'project_root')
        return run.stdout.decode().strip()
    try:
        data = json.loads(run.stdout, object_pairs_hook=unique_fields)
    except ValueError as exc:
        raise InvalidEvidence(args[0] + '_invalid_output') from exc
    if run.returncode or data.get('must_stop'):
        delegation.emit({k: data[k] for k in ('status', 'response_contract', 'next_action', 'gaps', 'error')
                         if k in data})
        raise InvalidEvidence(args[0] + '_stopped')
    return data


def preview(project, release, run_id):
    ctl = partial(command, project, 'trackerctl.py')
    gate = ctl('config-status')
    check(gate.get('status') == 'tracker-config-ready' and gate.get('must_stop') is False, 'configuration')
    run = ctl('resume', '--scope-kind', 'release', '--scope-provider', 'sbertrek', '--scope-id',
              release, '--intent', 'update-planning', '--run-id', run_id)
    scope = run['scope']
    check(run['run_id'] == run_id and scope['ids'] == [release] and scope['kind'] == 'release'
          and scope['intent'] == 'update-planning' and scope['provider'] == 'sbertrek'
          and run['status'] == 'tracker-read-reconciled' and run['planning_application_allowed'] is True
          and run['application_state']['state'] == 'pending'
          and run['next_action']['type'] == 'release-preview', 'run_not_pending')
    project_root = command(project, 'workspace.py', 'project-root')
    data = ctl('release-preview', '--run-id', run_id, '--project-root', project_root)
    action = data['next_action']
    if (data.get('writes_performed') is not False or action.get('same_run') is not True
            or action.get('provider') != 'sbertrek'
            or action['type'] not in ('collect-feature-remainder', 'collect-history')):
        delegation.emit(dict(status='paused', next_action=action))
        raise InvalidEvidence('preview_blocked')
    check(not (run.get('history_status') or {}).get('reports'), 'inspect_existing_history_review')
    return run, data


def scope_for(data, release):
    execution = data['execution']
    scope = execution['application_scope']
    check(scope['release'] == release and execution['ownership_ready'] is True, 'ownership')
    members = set(scope['member_keys'])
    extra = {key for proposal in execution['feature_qa_proposals'] for key in proposal['missing_card_keys']}
    histories = {}
    for item in execution['items']:
        key = item.get('sbertrek_key')
        for row in item['targets']:
            if key and row['role'] in ('FE', 'BE'):
                histories.setdefault(key, set()).add(row['role'])
    check(members and not members & extra and len(members | extra | set(histories)) <= 500
          and all(KEY.fullmatch(k) for k in members | extra | set(histories)), 'invalid_keys')
    action = data['next_action']
    check(action['type'] == ('collect-feature-remainder' if extra else 'collect-history')
          and set(action['keys']) == (extra or set(histories)), 'selection_changed')
    return sorted(members), extra, histories


def query(keys):
    return ' or '.join(f'unit = "{k}"' for k in keys)


def cards(text, keys=None):
    rows = json.loads(text, object_pairs_hook=unique_fields)
    check(isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get('key'), str)
          and KEY.fullmatch(r['key']) and r.get('status') for r in rows), 'invalid_cards')
    found = {r['key'] for r in rows}
    check(len(found) == len(rows) and (keys is None or found == set(keys)), 'incomplete_cards')
    return [{k: row.get(k) for k in ('key', 'status', 'assignee', 'updated_at')} for row in rows]


def history(text, page):
    header = re.fullmatch(r'History \((\d+) entr(?:y|ies), page (\d+), has_next: (True|False)\)',
                          text.splitlines()[0].strip())
    check(header and int(header[2]) == page, 'history_page')
    count = len(re.findall(r'^- ', text, re.M))
    check(count == int(header[1]) and (count or header[3] == 'False'), 'history_count')
    return dict(page=page, entries=count, more=header[3] == 'True')


def entry(call, stamp, path, source):
    return dict(response_file=str(path), sha256=digest(path),
                call=dict(provider='sbertrek', tool=call['name'], arguments=call['arguments'],
                          capability_source=source, operation='read-only', captured_at=stamp))


def saved_entry(folder, receipt):
    decision = receipt.get('recovery') or {}
    origin = decision['source_attempt'] if decision.get('action') == 'use_saved' else receipt['attempt']
    return entry(receipt['call'], receipt['captured_at'], folder / receipt['attempt'] / 'response',
                 'Explicitly selected MCP read, verified tool_use in ' + origin + '/stdout.jsonl')


def previous_exports(journal, session, project, tool, required, responses, folder):
    """Link existing spilled exports to their actual tool calls, not guessed query parameters."""
    files = {}
    for path in responses.glob('*.json'):
        if path.is_file() and path.resolve() == path and path.stat().st_size <= MAX_RAW:
            files[digest(path)] = path
    calls, covered, exports = {}, set(), []
    with journal.open(encoding='utf-8') as stream:
        for line in stream:
            event = json.loads(line)
            if event.get('sessionId') != session or event.get('cwd') != str(project):
                continue
            for part in (event.get('message') or {}).get('parts', []):
                call = part.get('functionCall', {})
                if call.get('name') == 'tool_call' and call.get('args', {}).get('name') == tool:
                    calls[call['id']] = call['args']
                result = part.get('functionResponse', {})
                if result.get('id') not in calls or result.get('name') != 'tool_call':
                    continue
                call = calls.pop(result['id'])
                args = call['arguments']
                selection = args.get('query', '')
                keys = re.findall(r'unit = "([A-Z0-9_-]+)"', selection)
                if (not keys or query(keys) != selection or set(keys) - required or covered.intersection(keys)
                        or set(args) - {'query', 'fields', 'max_results', 'attributes'}):
                    continue
                output = result.get('response', {}).get('output', '')
                match = re.search(r'Full output sha256: ([a-f0-9]{64})\b', output)
                if not match or match[1] not in files:
                    continue
                raw = files[match[1]].read_bytes()
                check(sha(raw) == match[1], 'export_changed')
                text = unpack(raw)
                cards(text, keys)
                path = folder / ('supplement-' + match[1] + '.json')
                pin(path, text.encode())
                item = entry(call, event['timestamp'], path, f'GigaCode {session} / {result["id"]}')
                item['call']['selection'] = selection
                exports.append(dict(item, keys=keys, raw_sha256=match[1]))
                covered.update(keys)
    return exports


def pin(path, data):
    if checked(path).exists():
        check(path.read_bytes() == data, 'snapshot_changed')
    else:
        with path.open('xb') as out:
            out.write(data)


def collect_history(batch, tool, roles):
    pages = {k: [] for k in roles}
    pending = sorted(roles)
    for page in range(20):
        if not pending:
            break
        requests = []
        for key in pending:
            args = dict(key=key, filter_attributes=FILTER, sort='ASC', page_size=1000)
            if page:
                args['page'] = page
            requests.append((f'history-{key}-{page}', dict(name=tool, arguments=args),
                             partial(history, page=page)))
        results = batch.collect(requests)
        for key in pending:
            receipt, header = results[f'history-{key}-{page}']
            mapping = dict(request_fields='/filter_attributes', assignment_field='assigned_to',
                           status_field='workflow_status')
            pages[key].append(dict(saved_entry(batch.folder, receipt), mapping=mapping, **header))
        pending = [k for k in pending if pages[k][-1]['more']]
    check(not pending, 'page_limit')
    return [dict(key=k, roles=sorted(roles[k]), pages=pages[k]) for k in sorted(pages)]


def retrieve(batch, args, members, extra, histories):
    supplements = []
    imported = checked(batch.folder / 'imports.json')
    if imported.exists():
        supplements = read(imported)
        for item in supplements:
            path = Path(item['response_file'])
            check(path.parent == batch.folder and digest(checked(path)) == item['sha256']
                  and set(item['keys']) <= extra and item['call']['selection'] == query(item['keys']),
                  'import_changed')
            cards(path.read_text(encoding='utf-8'), item['keys'])
    elif args.reuse and extra:
        source = batch.project / '.workspace-state' / 'tracker-responses' / args.reuse
        root = Path.home() / '.gigacode'
        matches = [p for p in root.rglob(args.session + '.jsonl') if p.is_file() and p.resolve() == p]
        if len(matches) == 1 and source.resolve() == source and source.is_dir():
            supplements = previous_exports(matches[0], args.session, batch.project, args.cards_read,
                                           extra, source, batch.folder)
    if not imported.exists():
        save(imported, supplements)
    remaining = sorted(extra - {k for item in supplements for k in item['keys']})
    delegation.emit(dict(status='collecting', members=len(members), history_tasks=len(histories),
                         reused_supplemental=len(extra) - len(remaining), remaining_supplemental=len(remaining)))
    fresh, snapshots = [], []
    membership = None
    missing = members
    if args.relation:
        selection = f'''unit IN linkedUnitsOf("unit = '{args.release}'", "{args.relation}")'''
        call = dict(name=args.cards_read, arguments=dict(query=selection, fields=FIELDS, max_results=50))
        if histories:
            batch.independent['members'] = dict(action='collect_history', approved_keys=sorted(histories))
        try:
            receipt, rows = batch.collect([('members', call, cards)])['members']
        except Deferred:
            delegation.emit(dict(status='deferred', task='members', continuing='history'))
            collect_history(batch, args.history_read, histories)
            raise InvalidEvidence('membership_pending')
        observed = {row['key'] for row in rows}
        missing = sorted(set(members) - observed)
        membership = dict(saved_entry(batch.folder, receipt), observed=sorted(observed),
                          new_keys=sorted(observed - set(members)), not_returned=missing,
                          limit_reached=len(rows) >= 50, completeness_proven=False)
        fresh.extend(rows)
        delegation.emit(dict(status='membership_observed', observed=len(rows),
                             new_keys=membership['new_keys'], not_returned=missing,
                             limit_reached=membership['limit_reached']))
    for prefix, keys in (('current', missing), ('extra', remaining)):
        for pos in range(0, len(keys), 25):
            group = keys[pos:pos + 25]
            selection = query(group)
            call = dict(name=args.cards_read, arguments=dict(query=selection, fields=FIELDS, max_results=50))
            label = f'{prefix}-{pos}'
            receipt, rows = batch.collect([(label, call, partial(cards, keys=group))])[label]
            item = dict(saved_entry(batch.folder, receipt), keys=group)
            item['call']['selection'] = selection
            if prefix == 'current':
                fresh.extend(rows)
                snapshots.append(item)
            else:
                supplements.append(item)
    history_sources = collect_history(batch, args.history_read, histories)
    return fresh, dict(release=args.release, run_id=args.run_id, provider='sbertrek',
                       current_snapshots=snapshots, membership_check=membership, supplemental_responses=supplements,
                       history_sources=history_sources, history_reviewed=False, writes_performed=False)


def review_inputs(data, run, fresh, manifest):
    rows = []
    for item in data['execution']['items']:
        for target in item['targets']:
            facts = target.get('saved_facts') or {}
            registry = target.get('registry_fields', {})
            rows.append(dict(key=item.get('sbertrek_key'), snapshot=item.get('source_status'),
                             source=target.get('registry'), row=target.get('row'),
                             assignee=registry.get('Executor') or registry.get('Assignee') or registry.get('Исполнитель'),
                             task=target['task_id'], role=target['role'], feature=target['feature'],
                             registry={k: facts.get(k) for k in ('Status', 'Progress %', 'Actual Start',
                                                                'Actual Finish')}))
    membership = manifest['membership_check'] or {}
    evidence = [dict(observed_membership={k: membership[k] for k in
                     ('new_keys', 'not_returned', 'limit_reached', 'completeness_proven') if k in membership},
                     release=manifest['release'], run_id=manifest['run_id'],
                     membership=data.get('release_membership_evidence'), limitations=run.get('limitations'),
                     analytics_write_ready=data['analytics_write_gate']['ready'],
                     history_reviewed=False, qa=[(p['feature'], p.get('action')) for p in
                                                data['execution']['feature_qa_proposals']],
                     supplemental_cards=sum(len(s['keys']) for s in manifest['supplemental_responses']))]
    for item in manifest['history_sources']:
        evidence.append(dict(key=item['key'], roles=item['roles'], pages=[
            dict(page=p['page'], entries=p['entries'], sha256=p['sha256']) for p in item['pages']]))
    return {'current.jsonl': fresh, 'registry.jsonl': rows, 'coverage.jsonl': evidence}


def compare(folder, inputs, args):
    project = checked(folder / 'comparison')
    project.mkdir(mode=0o700, exist_ok=True)
    for name, rows in inputs.items():
        pin(project / name, ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows).encode())
    key = 'comparison'
    request = request_for(project, key, GOAL, list(inputs), 2, 900, 'default', [])
    target = delegation.folder_for(project, key)
    state = delegation.enqueue(project, request)
    if args.resume_review is not None:
        check(state['status'] == 'paused', 'review_not_paused')
        delegation.resume(project, key, args.resume_review)
    if state['status'] in ('running', 'queued') or args.resume_review is not None:
        delegation.watch(target, project, key, len(state['events']))
    report = delegation.report_for(target, project, key)
    if report['status'] == 'finished':
        brief = delegation.report_for(target, project, key, brief=True)
        check(brief['review_passed'] and brief['summary'] == report['review']['summary'], 'review_changed')
    return report


def execute(project, args):
    check(KEY.fullmatch(args.release) and re.fullmatch(r'\d{8}T\d{6}Z-[a-f0-9]{8}', args.run_id)
          and re.fullmatch(r'[a-zA-Z0-9_-]{1,48}', args.key)
          and MCP_NAME.fullmatch(args.history_read) and MCP_NAME.fullmatch(args.cards_read)
          and args.cards_read != args.history_read and 1 <= args.timeout <= 3600, 'arguments')
    if args.relation:
        check(re.fullmatch(r'[\w -]{1,96}', args.relation) and args.relation.strip(), 'relation')
    if args.reuse or args.session:
        check(args.reuse and re.fullmatch(r'[A-Za-z0-9_-]{1,96}', args.reuse)
              and args.session and re.fullmatch('[0-9a-f-]{36}', args.session), 'reuse_arguments')
    root = checked(app_root() / 'release-reads')
    folder = checked(root / sha((str(project) + '\0' + args.key).encode()))
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(checked(folder / 'owner.lock')):
        run, data = preview(project, args.release, args.run_id)
        members, extra, histories = scope_for(data, args.release)
        binding = dict(version=1, project=str(project), release=args.release, run_id=args.run_id,
                       digest=run['reconciled_sha256'], members=members, extra=sorted(extra),
                       history={key: sorted(values) for key, values in histories.items()},
                       cards_read=args.cards_read, history_read=args.history_read,
                       reuse=args.reuse, session=args.session, relation=args.relation)
        pin(folder / 'request.json', json.dumps(binding, sort_keys=True).encode())
        batch = Batch(project, folder, delegation.emit, args.jobs, args.timeout, controller=args.controller)
        fresh, manifest = retrieve(batch, args, members, extra, histories)
        covered = [k for item in manifest['supplemental_responses'] for k in item['keys']]
        check(set(covered) == extra and len(covered) == len(extra), 'incomplete_supplements')
        manifest['binding'] = digest(folder / 'request.json')
        pin(folder / 'sources.json', json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False).encode())
        inputs = review_inputs(data, run, fresh, manifest)
        delegation.emit(dict(status='comparing', evidence=str(folder / 'sources.json'),
                             analytics_write_ready=data['analytics_write_gate']['ready']))
        report = compare(folder, inputs, args)
        current_run, current_preview = preview(project, args.release, args.run_id)
        check(current_run['reconciled_sha256'] == binding['digest']
              and scope_for(current_preview, args.release) == (members, extra, histories)
              and review_inputs(current_preview, current_run, fresh, manifest) == inputs, 'preview_changed')
        membership = manifest['membership_check']
        sources = [membership] if membership else []
        for item in [*sources, *manifest['current_snapshots'], *manifest['supplemental_responses'],
                     *(page for source in manifest['history_sources'] for page in source['pages'])]:
            check(digest(checked(Path(item['response_file']))) == item['sha256'], 'response_changed')
        save(folder / 'comparison.json', report)
        verified = report['status'] == 'finished'
        needs_scope_check = membership and (membership['limit_reached'] or membership['new_keys']
                                             or membership['not_returned'])
        next_action = 'verify-membership' if needs_scope_check else 'prepare-history-review'
        delegation.emit(dict(status='comparison_reviewed' if verified else 'comparison_' + report['status'],
                             last_seq=report['last_seq'], problems=report['problems'],
                             summary=report['review']['summary'] if verified else None,
                             result=str(folder / 'comparison.json'), history_reviewed=False,
                             next_action=next_action if verified else 'inspect-comparison',
                             writes_performed=False))
        return 0 if verified else 2


def restore_options(project, args):
    fields = ('release', 'run_id', 'cards_read', 'history_read', 'relation', 'session', 'reuse')
    if not args.resume:
        check(all(getattr(args, field) for field in fields[:4]), 'missing_release_options')
        return
    check(not any(getattr(args, field) is not None for field in fields), 'resume_scope_override')
    root = checked(app_root() / 'release-reads')
    folder = checked(root / sha((str(project) + '\0' + args.key).encode()))
    path = checked(folder / 'request.json')
    check(path.is_file(), 'unknown_release_read')
    saved = read(path)
    check(saved['version'] == 1 and saved['project'] == str(project), 'wrong_project')
    for field in fields:
        setattr(args, field, saved[field])


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='Сбор и сверка данных существующего релиза без записи в аналитику')
    parser.add_argument('key')
    parser.add_argument('--resume', action='store_true', help='Взять исходные параметры чтения по ключу')
    parser.add_argument('--controller', action='store_true',
                        help='Поручить GigaCode планирование очереди чтений и разбор попыток')
    parser.add_argument('--release')
    parser.add_argument('--run-id')
    parser.add_argument('--cards-read')
    parser.add_argument('--history-read')
    parser.add_argument('--relation', help='Проверенная связь участников для linkedUnitsOf')
    parser.add_argument('--reuse')
    parser.add_argument('--session')
    parser.add_argument('--resume-review', type=int)
    parser.add_argument('--jobs', type=int, default=2, choices=(1, 2, 3))
    parser.add_argument('--timeout', type=int, default=420, help='Срок одного чтения MCP в секундах')
    args = parser.parse_args()
    try:
        project = Path.cwd().resolve()
        restore_options(project, args)
        return execute(project, args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.TimeoutExpired) as exc:
        if str(exc) != 'batch_paused':
            reason = str(exc) if isinstance(exc, InvalidEvidence) else type(exc).__name__
            delegation.emit(dict(status='paused', reason=reason, writes_performed=False))
        return 2


if __name__ == '__main__':
    sys.exit(main())
