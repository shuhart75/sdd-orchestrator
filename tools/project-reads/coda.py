"""Read operations for a trusted coda-analyst-harness checkout."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys


PROJECT = Path.cwd().resolve()
RELEASE = r'[A-Z][A-Z0-9_]{0,40}-[1-9][0-9]{0,17}'
ID = r'[a-f0-9]{32}'
RUN = r'[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}'
SHA256 = r'[a-f0-9]{64}'
QA_FIELDS = ('state', 'started_at', 'started_by', 'finished_at', 'finished_on', 'completed_by',
             'progress_percent', 'completed_tasks', 'total_tasks')
REGISTRY_QA_FIELDS = ('Status', 'Actual Start', 'Actual Finish', 'Completed By', 'Progress %',
                      'Estimate (дн)', 'Estimate')


def local_path(path, root):
    if path.resolve(strict=True) != path or not path.is_relative_to(root):
        raise ValueError('Путь к источнику выходит за пределы ожидаемого каталога.')
    return path


def load(path, root):
    return json.loads(local_path(path, root).read_text(encoding='utf-8'))


def command(script, *args):
    entry = local_path(PROJECT/'scripts'/script, PROJECT)
    result = subprocess.run([sys.executable, '-E', '-s', '-B', '-X', 'utf8', str(entry), *args],
                            stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8', timeout=40)
    if result.returncode:
        raise ValueError(f'{script} {args[0]} завершилась с кодом {result.returncode}. '
                         + (result.stderr or result.stdout).strip()[:500])
    return result.stdout.strip()


def require(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError('Некорректный идентификатор источника.')
    return value


def analytics_root():
    path = Path(command('workspace.py', 'project-root'))
    local_path(path, PROJECT)
    if path == PROJECT or not path.is_dir():
        raise ValueError('Штатная команда не подтвердила корень аналитики.')
    return path


def require_release(scope, release):
    if (scope['kind'] != 'release' or scope['ids'] != [release] or scope['provider'] != 'sbertrek'):
        raise ValueError('Сохранённый запуск относится к другой области.')


def tracker_result(run_id, release):
    require(run_id, RUN)
    require(release, RELEASE)
    state = Path(os.environ.get('ANALYST_HARNESS_STATE_ROOT') or PROJECT/'.workspace-state').expanduser().resolve()
    scope_file = state/'tracker-runs'/run_id/'scope.json'
    scope = load(scope_file, state)
    selected = scope['scope']
    if scope['run_id'] != run_id:
        raise ValueError('Идентификатор сохранённого запуска изменился.')
    require_release(selected, release)
    result = json.loads(command('trackerctl.py', 'result-status', '--run-id', run_id))
    if result.get('run_id') != run_id or result.get('collection_complete') is not True:
        raise ValueError('Штатная команда не подтвердила результат указанного запуска.')
    application = result['planning_update']
    result_dir = scope_file.parent
    return f'Результат {run_id} для {release} подтверждён. Применение: {application["state"]}.', dict(
        release=release, run_id=run_id, state=application['state'],
        actualization_complete=application['actualization_complete'], scope=selected,
        scope_file=str(scope_file), reconciled_file=str(result_dir/'reconciled.json'),
        reconciled_sha256=result['reconciled_sha256'], history_directory=str(result_dir/'history'))


def layout_entry(project, key, index, layout):
    limitations = []
    quarter = None
    if index is not None:
        if key not in index['deliveries']:
            return dict(delivery_key=key, limitations=['Поставка отсутствует в delivery-index.json.'])
        quarter = index['deliveries'][key]['quarter']
    else:
        limitations.append('Для прежней структуры квартал поставки не указан в реестре.')
    root = layout.feature_root(project, key)
    if index is not None and root.is_dir():
        layout.exchange_binding(project, key)
    quarter_path = layout.quarter_root(project, quarter) if quarter is not None else None
    if quarter_path is not None and not quarter_path.is_dir():
        limitations.append('Каталог квартала отсутствует.')
    if not root.is_dir():
        limitations.append('Каталог поставки отсутствует.')
    paths = {'feature_root': root, 'tasks_file': root/'execution/tasks.md',
             'qa_groups_file': root/'execution/qa-groups.json'}
    if quarter_path is not None:
        paths['quarter_root'] = quarter_path
    for name, path in paths.items():
        if path.resolve() != path or not path.is_relative_to(project):
            raise ValueError('Путь поставки выходит за пределы аналитики.')
        if name.endswith('_file') and not path.is_file():
            limitations.append('Отсутствует ' + path.relative_to(root).as_posix() + '.')
    return dict(delivery_key=key, quarter=quarter, limitations=limitations,
                **{name: path.relative_to(project).as_posix() for name, path in paths.items()})


def release_layout(run_id, release):
    require(run_id, RUN)
    require(release, RELEASE)
    project = analytics_root()
    scripts = local_path(PROJECT/'scripts', PROJECT)
    # These are the same trusted harness modules used by trackerctl release-preview.
    sys.path.insert(0, str(scripts))
    import project_layout
    from tracker_release import release_owners
    from tracker_workflow import verified_result

    completion, result = verified_result(run_id)
    require_release(result['scope'], release)
    owners = release_owners(project, result)
    index = project_layout.layout(project)
    deliveries = [layout_entry(project, key, index, project_layout) for key in owners['selected_features']]
    unresolved = [item['key'] for item in owners['items'] if item['question_required']]
    return f'Сверены пути {len(deliveries)} поставок для {release}.', dict(
        release=release, run_id=run_id, project_root=str(project),
        reconciled_sha256=completion['reconciled_sha256'], deliveries=deliveries,
        ownership_ready=owners['ownership_ready'], ownership_blockers=owners['blockers'],
        unresolved_owners=unresolved, ownership_table=owners['ownership_table'])


def saved_qa_review(root, project, run_id, release, reconciled_sha256, member_keys, digest_object):
    """Select a review of this run, never a report from a different collection."""
    history = root/'history'
    pointer = root/'history-current.json'
    current = Path(load(pointer, root)['file']) if pointer.exists() or pointer.is_symlink() else None
    if current is not None and current.parent not in (history, root/'history-reports'):
        raise ValueError('Некорректный указатель текущего обзора истории.')
    candidates = [current] if current and current.parent == history else sorted(history.glob('*.json'))
    matching = []
    for path in candidates:
        review = load(path, root)
        if (path.suffix != '.json' or digest_object(review) != path.stem or review['run_id'] != run_id
                or review['reconciled_sha256'] != reconciled_sha256):
            raise ValueError('Нарушена целостность сохранённого обзора или его связь со сверкой Tracker.')
        scope = review.get('application_scope') or {}
        if (review.get('project_root') == str(project) and scope.get('kind') == 'release-members-only'
                and scope.get('provider') == 'sbertrek' and scope.get('release') == release
                and (member_keys is None or set(scope['member_keys']) == set(member_keys))
                and review.get('status') in ('history-review-ready', 'history-collection-incomplete')):
            matching.append((path, review))
    if len(matching) == 1:
        return (*matching[0], None)
    reason = ('multiple-qa-reviews' if matching else
              'qa-review-scope-mismatch' if candidates else 'qa-review-not-found')
    return None, None, reason


def qa_estimate(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('Некорректная оценка QA.') from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError('Оценка QA должна быть конечной и неотрицательной.')
    return amount


def qa_document(document):
    if document is None:
        return {}, None
    if document['schema_version'] != 1 or document['provider'] != 'sbertrek':
        raise ValueError('Версия документа QA или провайдер не поддерживаются.')
    groups, members = {}, set()
    for group in document['groups']:
        task_id = group['task_id']
        selected = set(group['members'])
        if task_id in groups or not selected or len(selected) != len(group['members']) or members & selected:
            raise ValueError('В документе QA повторяются ID групп или участники, либо группа пуста.')
        members.update(selected)
        groups[task_id] = dict(release=group['release'], members=sorted(selected), estimate=qa_estimate(group['estimate']))
    total = qa_estimate(document['total_estimate'])
    amount = sum(group['estimate'] for group in groups.values())
    return groups, dict(total_estimate=str(total), group_sum=str(amount), preserves_total=amount == total)


def release_qa_facts(group, reviewed_group, release, evidence, pending, verify_source):
    if group['release'] != release:
        return {'status': 'partition-only'}
    if reviewed_group is None:
        return {'status': 'group-history-not-reviewed'}
    keys = set(group['history_keys'])
    if (keys != set(reviewed_group['history_keys']) or len(keys) != len(group['members'])
            or sorted(group['members']) != sorted(reviewed_group['members'])
            or reviewed_group['release'] != release):
        raise ValueError('Факты QA относятся к другому составу группы.')
    missing = sorted((keys - evidence.keys()) | (keys & pending))
    if missing:
        return {'status': 'group-history-incomplete', 'missing_history': missing}
    captures = []
    for key in sorted(keys):
        for source in evidence[key]:
            try:
                verify_source(source)
            except (OSError, ValueError):
                return {'status': 'group-history-source-unverified', 'key': key, 'source': source['path']}
            captures.append(datetime.fromisoformat(source['call']['captured_at']))
    facts = reviewed_group['qa']
    if facts is None:
        return {'status': 'group-facts-unavailable'}
    return dict(status='saved-history', values={key: facts[key] for key in QA_FIELDS},
                history_keys=sorted(keys), captured_from=min(captures).isoformat(),
                captured_through=max(captures).isoformat(),
                limitations=reviewed_group['limitations'])


def file_snapshot(path, root):
    raw = local_path(path, root).read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


def qa_fact_differences(current_rows, qa_facts):
    if len(current_rows) != 1 or qa_facts['status'] != 'saved-history':
        return []
    history = qa_facts['values']
    expected = {'Status': history['state'], 'Actual Start': history['started_at'],
                'Actual Finish': history['finished_on'] or history['finished_at'],
                'Completed By': history['completed_by'], 'Progress %': history['progress_percent']}
    current = current_rows[0]['fields']
    differences = []
    for name, value in expected.items():
        if value is None or value == 'unknown':
            continue
        saved = current.get(name, '')
        if name == 'Status':
            saved = saved.casefold().strip()
            if saved == 'done':
                saved = 'completed'
        if name == 'Progress %':
            try:
                equal = Decimal(saved.replace(',', '.').rstrip('%')) == Decimal(str(value))
            except InvalidOperation:
                equal = False
        else:
            equal = saved == (value[:10] if name != 'Status' else value)
        if not equal:
            differences.append(name)
    return differences


def compare_qa_delivery(project, delivery, proposal, reviewed, facts_for_group, current_rows):
    path = project/delivery['qa_groups_file']
    raw, checksum = file_snapshot(path, project) if path.exists() or path.is_symlink() else (None, None)
    current, current_total = qa_document(json.loads(raw.decode('utf-8')) if raw is not None else None)
    result = dict(delivery_key=delivery['delivery_key'], qa_groups_file=delivery['qa_groups_file'],
                  current_sha256=checksum, current_total=current_total)
    if not proposal:
        result.update(status='delivery-not-in-qa-review')
    elif proposal.get('qa_not_applicable'):
        result.update(status='qa-not-applicable')
    elif not (proposal.get('partition') or {}).get('ready'):
        partition = proposal.get('partition') or {}
        result.update(status='calculation-blocked', reason=partition.get('reason', 'no-qa-partition'),
                      missing_cards=proposal.get('missing_card_keys', []))
        for field in ('added', 'removed', 'key'):
            if field in partition:
                result[field] = partition[field]
    else:
        partition = proposal['partition']
        computed, total = qa_document(partition['document'])
        if not total['preserves_total']:
            raise ValueError('Штатный расчёт QA не сохраняет общую оценку.')
        if reviewed is None and partition['previous_sha256'] != checksum:
            raise ValueError('Документ QA изменился во время расчёта.')
        same = (current_total is not None and current == computed
                and qa_estimate(current_total['total_estimate']) == qa_estimate(total['total_estimate']))
        result.update(status='matches' if same else 'differs', calculated_total=total,
                      calculation_base_sha256=partition['previous_sha256'])
        if reviewed is not None and partition['path'] != delivery['qa_groups_file']:
            result['reviewed_qa_groups_file'] = partition['path']
        denominator = sum(len(group['members']) for group in computed.values())
        calculated = {group['task_id']: group for group in partition['groups']}
        facts = {group['task_id']: group for group in (reviewed or {}).get('qa_groups', [])}
        rows = []
        for task_id in sorted(current.keys() | computed.keys() | current_rows.keys()):
            before, after = current.get(task_id), computed.get(task_id)
            row = dict(task_id=task_id, current=qa_group_values(before))
            if task_id in current_rows:
                row['registry'] = current_rows[task_id]
            if after is not None:
                row['calculated'] = qa_group_values(after)
                row['member_share'] = [len(after['members']), denominator]
                row['qa_facts'] = facts_for_group(calculated[task_id], facts.get(task_id))
                if before and before['members'] == after['members'] and before['release'] == after['release']:
                    row['fact_differences'] = qa_fact_differences(current_rows.get(task_id, []), row['qa_facts'])
            row['differences'] = (
                ['missing-current-group'] if before is None and after is not None else
                ['not-in-calculation'] if after is None else
                [field for field in after if before[field] != after[field]])
            rows.append(row)
        result['groups'] = rows
        return result
    result['groups'] = [dict(task_id=task_id, current=qa_group_values(current.get(task_id)),
                             registry=current_rows.get(task_id))
                        for task_id in sorted(current.keys() | current_rows.keys())]
    return result


def qa_group_values(group):
    return {**group, 'estimate': str(group['estimate'])} if group is not None else None


def current_qa_rows(project, deliveries, layout, registry_paths, read_registry):
    rows = {key: {} for key in deliveries}
    snapshots = {key: {} for key in deliveries}
    for path in registry_paths(project):
        key = layout.delivery_key(project, path)
        if key not in deliveries:
            continue
        relative = path.relative_to(project).as_posix()
        _, checksum = file_snapshot(path, project)
        tables, _ = read_registry(path)
        if file_snapshot(path, project)[1] != checksum:
            raise ValueError('Реестр изменился во время чтения.')
        snapshots[key][relative] = checksum
        for table in tables:
            for row in table:
                if row.get('Role', '').upper() != 'QA':
                    continue
                task_id = row.get('Task ID') or row['SberTrek']
                rows[key].setdefault(task_id, []).append(dict(
                    file=relative, fields={name: row[name] for name in REGISTRY_QA_FIELDS if row.get(name)}))
    return rows, snapshots


def release_qa(run_id, release, reconciled_sha256):
    require(run_id, RUN)
    require(release, RELEASE)
    require(reconciled_sha256, SHA256)
    project = analytics_root()
    sys.path.insert(0, str(local_path(PROJECT/'scripts', PROJECT)))
    import project_layout
    from tracker_execution import preview_execution, registry_paths
    from tracker_registry import read_registry
    from tracker_release import release_owners
    from tracker_workflow import digest_object, response_file, run_root, verified_result

    completion, result = verified_result(run_id)
    require_release(result['scope'], release)
    if completion['reconciled_sha256'] != reconciled_sha256:
        raise ValueError('Сверка Tracker отличается от принятой ранее.')
    root = run_root(run_id)
    local_path(root, root.parent)
    review_path, review, reason = saved_qa_review(root, project, run_id, release, reconciled_sha256,
                                                result.get('release_member_keys'), digest_object)
    owners = release_owners(project, result)
    index = project_layout.layout(project)
    index_path = project/'delivery-index.json'
    index_sha = file_snapshot(index_path, project)[1] if index is not None else None
    deliveries = {key: layout_entry(project, key, index, project_layout) for key in owners['selected_features']}
    rows, registry_sha = current_qa_rows(project, deliveries, project_layout, registry_paths, read_registry)
    calculation = review if review is not None else preview_execution(project, None, None, result)
    if review is None and any(calculation['registry_sha256'].get(path) != sha
                             for files in registry_sha.values() for path, sha in files.items()):
        raise ValueError('Реестры изменились между чтением и расчётом.')
    proposals = {entry['feature']: entry for entry in calculation['feature_qa_proposals']}
    features = {entry['feature']: entry for entry in (review or {}).get('features', [])}
    evidence = {entry['key'] + '/' + entry['role']: entry['sources']
                for entry in (review or {}).get('evidence', []) if entry['sources']}
    pending = set((review or {}).get('pending_history', []))

    def verify_source(source):
        path, raw, _ = response_file(source['path'], run_id, require_json=False)
        if path != Path(source['path']) or hashlib.sha256(raw).hexdigest() != source['sha256']:
            raise ValueError('Изменился сохранённый источник истории: ' + str(path))

    def facts_for_group(group, reviewed_group):
        return release_qa_facts(group, reviewed_group, release, evidence, pending, verify_source)

    comparisons = []
    for key, delivery in deliveries.items():
        if 'qa_groups_file' not in delivery:
            comparisons.append(dict(delivery_key=key, status='delivery-layout-unavailable',
                                    limitations=delivery['limitations']))
            continue
        comparison = compare_qa_delivery(project, delivery, proposals.get(key), features.get(key, {}) if review else None,
                                         facts_for_group, rows[key])
        comparison['registry_sha256'] = registry_sha[key]
        if review:
            # A difference from the review is a source change, not proof of a bad registry.
            old = review['registry_sha256']
            comparison['registry_changes_since_review'] = [
                path for path, sha in registry_sha[key].items() if old.get(path) != sha]
        comparisons.append(comparison)
    if index_sha is not None and file_snapshot(index_path, project)[1] != index_sha:
        raise ValueError('Реестр поставок изменился во время сверки.')
    blocked = [entry['delivery_key'] for entry in comparisons
               if entry['status'] not in ('matches', 'differs', 'qa-not-applicable')]
    history = (dict(file=str(review_path), sha256=review_path.stem, status=review['status'],
                    head=review['head'], delivery_index_sha256=review['delivery_index_sha256'])
               if review else dict(status=reason))
    message = f'Проверены QA-источники {len(comparisons)} поставок для {release}.'
    if blocked:
        message += f' Расчёт не подтверждён для {len(blocked)} поставок.'
    if not review:
        message += ' Подтверждённого обзора историй для расчёта фактов нет.'
    return message, dict(
        release=release, run_id=run_id, reconciled_sha256=reconciled_sha256, history_review=history,
        calculation_source='saved-history-review' if review else 'current-execution-preview',
        current_delivery_index_sha256=index_sha, deliveries=comparisons, calculation_blocked=blocked,
        ownership_ready=owners['ownership_ready'],
        qa_application_blockers=(review or {}).get('qa_application_blockers', []),
        writes_performed=False)


def release_evidence(assignments, assignment_id, release):
    require(assignment_id, ID)
    require(release, RELEASE)
    root = Path(assignments).resolve(strict=True)
    folder = root/assignment_id
    state = load(folder/'state.json', root)
    plan = load(folder/'general-plan.json', root)
    identity = plan['procedure']
    if (state['status'] != 'succeeded' or identity['id'] != 'coda-release-collection'
            or identity['project'] != str(PROJECT)):
        raise ValueError('Требуется завершённый сбор для этого проекта.')
    script = local_path(PROJECT/'tools/gigacode-sdd/release-collection.py', PROJECT)
    verify = runpy.run_path(str(script))['verified']
    items = {}
    for step in plan['steps']:
        if 'procedure_item' not in step:
            continue
        item = step['procedure_item']['id']
        attempt = require(step['procedure_attempt'], ID)
        receipt = load(folder/'procedure-receipts'/(attempt + '.json'), root)
        work_dir = local_path(folder/'procedure-artifacts'/attempt, root)
        if (step['status'] != 'done' or item in items or receipt['attempt'] != attempt
                or receipt['step'] != step['id'] or receipt['operation'] != step['operation']
                or receipt['procedure'] != identity or receipt['item'] != item
                or receipt['work_dir'] != str(work_dir) or receipt['response']['status'] != 'collected'):
            raise ValueError('Квитанция не подтверждает принятый результат чтения.')
        items[item] = dict(result=receipt['response']['result'], work_dir=str(work_dir))
    keys, _ = verify(items.pop('release-' + release), 'members', release)
    if set(items) != {'history-' + key for key in keys}:
        raise ValueError('Набор историй отличается от состава релиза.')
    for key in keys:
        verify(items['history-' + key], 'history', key)
    return f'Подтверждены состав {release} и {len(keys)} историй.', dict(
        release=release, assignment_id=assignment_id, members=keys, directory=str(folder/'procedure-artifacts'),
        receipts_directory=str(folder/'procedure-receipts'))


def main():
    try:
        request = json.load(sys.stdin)
        args = request['arguments']
        if request['operation'] == 'coda.analytics-root':
            message, data = 'Корень аналитики подтверждён.', {'project_root': str(analytics_root())}
        elif request['operation'] == 'coda.tracker-result':
            message, data = tracker_result(**args)
        elif request['operation'] == 'coda.release-evidence':
            message, data = release_evidence(request['assignments'], **args)
        elif request['operation'] == 'coda.release-layout':
            message, data = release_layout(**args)
        elif request['operation'] == 'coda.release-qa':
            message, data = release_qa(**args)
        else:
            raise ValueError('Неизвестная операция Coda.')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(str(exc)[:1000], file=sys.stderr)
        return 2
    print(json.dumps({'message': message, 'data': data}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
