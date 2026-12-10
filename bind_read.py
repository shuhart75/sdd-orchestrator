"""Replace a stopped technical read step with an operator-selected registered read."""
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


def bind_locked(folder, project, selector, operation, arguments, config):
    paths = {name: folder/(name + '.json') for name in ('request', 'state', 'general-plan')}
    if any(path.is_symlink() for path in paths.values()):
        raise ValueError('Файлы поручения недоступны.')
    request, state, plan = (read(path) for path in paths.values())
    if (request['action'] != 'new' or request['workspace']['source_mode'] != 'folder'
            or request['intent']['brief']['project'] != str(project) or plan.get('procedure')
            or state['status'] not in ('waiting', 'stopped', 'failed')):
        raise ValueError('Требуется остановленное обычное поручение этого проекта.')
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
    if (step['mode'] != 'read' or step['status'] != 'question' or step.get('resume_phase') != 'read'
            or step.get('operation') or step.get('attached_evidence')
            or not step.get('question') or step.get('recovery_note') != step['question']):
        raise ValueError('Замена доступна для обычного шага чтения, остановленного технической ошибкой.')
    validate_question(state, step)
    replacement = dict(step=step.copy(), operation=operation, at=time.time())
    plan.setdefault('read_replacements', []).append(replacement)
    index = plan['steps'].index(step)
    plan['steps'][index] = dict(id=step['id'], title=config['title'], check=config['check'],
                               depends_on=step['depends_on'], mode='read', status='pending',
                               operation=operation, operation_revision=config['revision'],
                               arguments=arguments)
    save(paths['general-plan'], plan)
    finish_binding(paths['state'], state, step)
    return step['id']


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
    parser.add_argument('--project-read-operations', required=True, type=Path)
    parser.add_argument('--assignment', required=True)
    parser.add_argument('--step', required=True)
    parser.add_argument('--operation', required=True)
    parser.add_argument('--arguments', required=True)
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[a-f0-9]{32}', args.assignment):
        parser.error('Некорректный идентификатор поручения.')
    try:
        step = bind(app_root()/'operator-control'/args.assignment, args.checks_project, args.step,
                    args.operation, json.loads(args.arguments), args.project_read_operations)
    except (OSError, SyntaxError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(f'Шаг {step} связан с {args.operation}. Продолжите поручение с сохранённого шага.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
