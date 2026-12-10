"""Recover a stopped technical read step in an ordinary assignment."""
import argparse
import json
from pathlib import Path
import re
import sys
import tempfile
import time

from bootstrap import app_root
from controller import read, save
from platform_support import FileLock
from project_checks import MODES
from project_reads import register_reads, validate_arguments


def bind(folder, project, selector, operation, arguments, manifest):
    project = project.resolve(strict=True)
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError('Поручение не найдено.')
    with tempfile.TemporaryDirectory(prefix='sdd-bind-read-') as directory:
        reads = register_reads(Path(directory), manifest, MODES)
    if operation not in reads:
        raise ValueError('Операция отсутствует в подключённом манифесте.')
    config = reads[operation]
    validate_arguments(config['parameters'], arguments)
    try:
        with FileLock(folder/'worker.lock'):
            return bind_locked(folder, project, selector, operation, arguments, config)
    except BlockingIOError as exc:
        raise ValueError('Сначала остановите поручение и дождитесь завершения процесса.') from exc


def paused_assignment(folder, project):
    paths = {name: folder/(name + '.json') for name in ('request', 'state', 'general-plan')}
    if any(path.is_symlink() for path in paths.values()):
        raise ValueError('Файлы поручения недоступны.')
    request, state, plan = (read(path) for path in paths.values())
    if (request['action'] != 'new' or request['workspace']['source_mode'] != 'folder'
            or request['intent']['brief']['project'] != str(project) or plan.get('procedure')
            or state['status'] not in ('waiting', 'stopped', 'failed')):
        raise ValueError('Требуется остановленное обычное поручение этого проекта.')
    return paths, state, plan


def technical_read(step):
    if (step['mode'] != 'read' or step['status'] != 'question' or step.get('resume_phase') != 'read'
            or step.get('operation') or step.get('attached_evidence')
            or not step.get('question') or step.get('recovery_note') != step['question']):
        raise ValueError('Требуется обычный шаг чтения, остановленный технической ошибкой.')


def bind_locked(folder, project, selector, operation, arguments, config):
    paths, state, plan = paused_assignment(folder, project)
    matches = [step for step in plan['steps'] if selector in (step['id'], step['title'])]
    if len(matches) != 1:
        previous = [item['step']['id'] for item in plan.get('read_replacements', [])
                    if item['step']['title'] == selector]
        matches = [step for step in plan['steps'] if step['id'] in previous]
        if len(matches) != 1:
            raise ValueError('Укажите точный ID или уникальное название шага.')
    step = matches[0]
    if (step['status'] == 'pending' and step.get('operation') == operation
            and step.get('arguments') == arguments and step.get('operation_revision') == config['revision']):
        old = next((item['step'] for item in plan.get('read_replacements', [])
                    if item['step']['id'] == step['id']), None)
        if old is not None:
            finish_binding(paths['state'], state, old)
            return step['id']
    technical_read(step)
    validate_question(state, step)
    replacement = dict(step=step.copy(), operation=operation, at=time.time())
    plan.setdefault('read_replacements', []).append(replacement)
    index = plan['steps'].index(step)
    plan['steps'][index] = dict(id=step['id'], title=config['title'], check=config['check'],
                               depends_on=step['depends_on'], mode='read', status='pending',
                               operation=operation, operation_revision=config['revision'],
                               arguments=arguments)
    for key in ('parent_step', 'substep_ids'):
        if key in step:
            plan['steps'][index][key] = step[key]
    save(paths['general-plan'], plan)
    finish_binding(paths['state'], state, step)
    return step['id']


def retry_read(folder, project, selector):
    project = project.resolve(strict=True)
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError('Поручение не найдено.')
    try:
        with FileLock(folder/'worker.lock'):
            paths, state, plan = paused_assignment(folder, project)
            matches = [step for step in plan['steps'] if selector in (step['id'], step['title'])]
            if len(matches) != 1:
                raise ValueError('Укажите точный ID или уникальное название шага.')
            step, = matches
            if step['status'] == 'pending' and step.get('read_retry_decision'):
                finish_binding(paths['state'], state, {'decision': step['read_retry_decision']})
                return step['id']
            technical_read(step)
            validate_question(state, step)
            decision = step['decision']
            if not re.fullmatch(r'[a-f0-9]{32}', decision) or (folder/('reply-' + decision + '.json')).exists():
                raise ValueError('Проверьте текущий вопрос и сохранённый ответ перед повтором.')
            step['read_retry_decision'] = decision
            step.update(status='pending', updated_at=time.time())
            step.get('recovery', {}).pop('read', None)
            for key in ('decision', 'question', 'resume_phase', 'recovery_note'):
                step.pop(key, None)
            save(paths['general-plan'], plan)
            finish_binding(paths['state'], state, {'decision': decision})
            return step['id']
    except BlockingIOError as exc:
        raise ValueError('Сначала остановите поручение и дождитесь завершения процесса.') from exc


def validate_question(state, step):
    question = state.get('question')
    if question and question['id'] != step.get('decision'):
        raise ValueError('В поручении открыт вопрос другого шага.')


def finish_binding(path, state, step):
    validate_question(state, step)
    save(path, {**state, 'status':'stopped', 'question':None, 'updated_at':time.time()})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checks-project', required=True, type=Path)
    parser.add_argument('--project-read-operations', type=Path)
    parser.add_argument('--assignment', required=True)
    parser.add_argument('--step', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--operation')
    mode.add_argument('--retry', action='store_true')
    parser.add_argument('--arguments')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[a-f0-9]{32}', args.assignment):
        parser.error('Некорректный идентификатор поручения.')
    if args.retry and (args.arguments is not None or args.project_read_operations is not None):
        parser.error('Для --retry не нужны --arguments и --project-read-operations.')
    if args.operation is not None and (args.arguments is None or args.project_read_operations is None):
        parser.error('Для --operation укажите --arguments и --project-read-operations.')
    try:
        folder = app_root()/'operator-control'/args.assignment
        if args.retry:
            step = retry_read(folder, args.checks_project, args.step)
        else:
            step = bind(folder, args.checks_project, args.step, args.operation,
                        json.loads(args.arguments), args.project_read_operations)
    except (OSError, SyntaxError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    detail = 'готов к повтору' if args.retry else f'связан с {args.operation}'
    print(f'Шаг {step} {detail}. Продолжите поручение с сохранённого шага.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
