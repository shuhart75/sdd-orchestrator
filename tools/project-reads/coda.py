"""Read operations for a trusted coda-analyst-harness checkout."""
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
        else:
            raise ValueError('Неизвестная операция Coda.')
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(str(exc)[:1000], file=sys.stderr)
        return 2
    print(json.dumps({'message': message, 'data': data}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
