"""User and private worker commands for the second runtime."""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from . import model_notes
from .engine import combine, revise, send, start, worker
from .handoff import brief, handoff, note, page
from .store import folder, inbox, load, snapshot, verify

LAUNCH = {'run': start, 'continue': start, 'revise': revise, 'combine': combine}


def output(data):
    print(json.dumps(data, ensure_ascii=False, separators=(',', ':')), flush=True)


def download(info):
    if os.environ.get('SDD_LEAD_CHILD'):
        raise ValueError('Экспорт доступен только ведущему.')
    directory = Path.home() / 'Downloads'
    directory.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode='w',
        encoding='utf-8',
        dir=directory,
        prefix='sdd-v2-',
        suffix='.json',
        delete=False,
    ) as stream:
        json.dump(info, stream, ensure_ascii=False, indent=2)
    result = {
        'key': info['key'],
        'status': info['status'],
        'last_seq': info['last_seq'],
        'read_sessions': info['execution']['read_sessions'],
        'observed_read_peak': info['execution']['observed_read_peak'],
        'review_passed': info['review_passed'],
        'report': stream.name,
    }
    if 'native' in info['execution']:
        result['native'] = info['execution']['native']
    if 'proposal' in info:
        result.update(
            proposal_status=info['proposal']['status'],
            edit_sessions=info['execution']['edit_sessions'],
            observed_edit_peak=info['execution']['observed_edit_peak'],
        )
        if info['review_passed'] and info['proposal'].get('diff'):
            target = Path(stream.name).with_suffix('.patch')
            with target.open('xb') as patch:
                os.chmod(target, 0o600)
                patch.write(info['proposal']['diff'].encode('utf-8'))
            result['patch'] = str(target)
    return result


def watch(project, key, after, compact=False, downloads=False):
    pulse = 0
    shown = None
    while True:
        info = snapshot(project, key, after=after)
        if compact or downloads:
            brief(info)
        events = info.pop('events')
        for event in events:
            if not downloads:
                output(event)
            after = event['seq']
        if info['status'] not in ('queued', 'running', 'cancelling'):
            if downloads:
                report = snapshot(project, key, report=True)
                if report['status'] in ('queued', 'running', 'cancelling'):
                    continue
                output(download(report))
            else:
                output(info)
            return
        if time.monotonic() >= pulse:
            if downloads:
                current = [a['native'] for a in info['active'] if 'native' in a]
                change = info['status'], info['last_seq'], current
                if shown != change:
                    message = {
                        k: info[k] for k in ('key', 'status', 'last_seq', 'sessions', 'remaining_s')
                    }
                    if current:
                        message['native'] = current
                    output(message)
                    shown = change
            else:
                output(info)
            pulse = time.monotonic() + 45
        time.sleep(0.5)


def main(args):
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(
        prog='sdd v2', description='Автономное чтение и подготовка предложений в копиях'
    )
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('inbox')
    models = commands.add_parser('models', help='Наблюдения по выбранным моделям в этом проекте.')
    models.add_argument('--role', required=True,
                        choices=('control', 'review', 'inspect', 'edit', 'read', 'preflight'))
    models.add_argument('--model', dest='models', action='append', required=True)
    models.add_argument('--client-version', help='Сопоставить наблюдения с указанной версией клиента.')
    models.add_argument('--limit', type=int, default=5)
    annotation = commands.add_parser('model-note', help='Локальная заметка о модели в этой попытке.')
    annotation.add_argument('key')
    annotation.add_argument('id', type=int)
    annotation.add_argument('text')
    for name in (
        *LAUNCH,
        'status',
        'watch',
        'report',
        'result',
        'handoff',
        'note',
        'message',
        'answer',
        'pause',
        'cancel',
        'resume',
        '_worker',
    ):
        cmd = commands.add_parser(name)
        cmd.add_argument('key')
        if name in LAUNCH:
            if name in ('run', 'revise'):
                cmd.add_argument(
                    '--review-batches',
                    action='store_true',
                    help='Проверить изменения по частям перед общим ревью. '
                    'Требует --native-edit без --allow-agent. По умолчанию GigaCode запускается '
                    'без системной изоляции.',
                )
                cmd.add_argument(
                    '--guarded-tools',
                    action='store_true',
                    help='Проверить ограничения процессов и файлов до каждого запуска '
                    'в --native-edit на macOS. Делегирование отключено.',
                )
                cmd.add_argument(
                    '--role-model',
                    metavar='ROLE=MODEL',
                    action='append',
                    help='Выбрать модель для control, edit, review или preflight при '
                    '--native-edit. Для inspect нужен --review-batches. Повторите для другой роли.',
                )
                cmd.add_argument(
                    '--native-edit',
                    metavar='FILE',
                    action='append',
                    help='Разрешить штатный edit только для этого файла в одноразовой копии. '
                    'Повторите для каждого файла.',
                )
                cmd.add_argument(
                    '--analysis-from',
                    metavar='KEY',
                    help='Передать проверенный разбор этой группы для сверки при --native-edit.',
                )
                cmd.add_argument(
                    '--allow-agent',
                    action='store_true',
                    help='Временно разрешить Agent в копии ведущего --native или --native-edit.',
                )
                cmd.add_argument(
                    '--references-from',
                    metavar='KEY',
                    help='Взять только список исходных файлов проверенной группы.',
                )
            if name == 'run':
                cmd.add_argument(
                    '--from-proposal',
                    metavar='KEY',
                    help='Взять проверенное предложение целиком за основу нового --native-edit.',
                )
                cmd.add_argument(
                    '--native',
                    action='store_true',
                    help='Доверить чтение и выдачу заданий встроенным агентам GigaCode.',
                )
                cmd.add_argument('--goal', required=True)
                cmd.add_argument('--criterion', dest='criteria', required=True, action='append')
                cmd.add_argument('--review')
                cmd.add_argument('--read', dest='read_tasks', action='append')
                cmd.add_argument('--restriction', dest='restrictions', action='append')
                cmd.add_argument('--fact', dest='facts', action='append')
                cmd.add_argument('--preflight')
                cmd.add_argument(
                    '--propose',
                    action='append',
                    metavar='FILE',
                    help='Предложить правки файла в отдельной копии без применения.',
                )
            elif name in ('revise', 'combine'):
                if name == 'combine':
                    cmd.add_argument(
                        '--from',
                        dest='sources',
                        action='append',
                        required=True,
                        metavar='KEY',
                        help='Ключ проверенной группы с предложениями. Повторите для каждой группы.',
                    )
                else:
                    cmd.add_argument(
                        '--from',
                        dest='source',
                        required=True,
                        help='Ключ проверенной группы v2.',
                    )
                cmd.add_argument(
                    '--feedback',
                    required=True,
                    help='Что проверить и доработать в новой редакции.',
                )
            else:
                cmd.add_argument('--from-lead', dest='source', required=True)
                cmd.add_argument('--task', dest='label', required=True)
            cmd.add_argument('--jobs', type=int, default=3)
            cmd.add_argument('--budget', type=int, default=5400)
            cmd.add_argument('--turns', type=int, default=64)
            if name in ('run', 'continue'):
                cmd.add_argument('--profile', default='default')
                cmd.add_argument('--advice', default=[], action='append')
            cmd.add_argument('--wait-ready', type=int, default=0)
            cmd.add_argument('--follow', action='store_true')
        elif name == '_worker':
            cmd.add_argument('binding')
            cmd.add_argument('generation', type=int)
        elif name == 'result':
            cmd.add_argument('id', type=int)
            cmd.add_argument(
                '--child', type=int, help='Номер встроенного исполнителя в этой сессии.'
            )
            cmd.add_argument('--offset', type=int)
            cmd.add_argument('--limit', type=int)
        elif name == 'note':
            cmd.add_argument('--after', type=int, required=True)
            cmd.add_argument('--revision', type=int, required=True)
            cmd.add_argument('text')
        elif name not in ('report', 'handoff'):
            cmd.add_argument(
                '--after', type=int, default=0, required=name not in ('watch', 'status')
            )
            if name in ('message', 'answer'):
                cmd.add_argument('text')
            if name == 'message':
                cmd.add_argument('--priority', action='store_true')
        if name in ('run', 'revise', 'answer'):
            cmd.add_argument(
                '--reference',
                dest='references',
                action='append',
                default=[],
                metavar='FILE',
                help='Включить файл в копию для чтения. При ответе доступно только для --native.',
            )
        if name in LAUNCH or name in ('status', 'watch'):
            cmd.add_argument('--brief', dest='compact', action='store_true')
        if name in LAUNCH or name in ('watch', 'report', 'answer'):
            cmd.add_argument(
                '--downloads',
                action='store_true',
                help='Сохранить полный отчёт в Downloads. При запуске включает наблюдение.',
            )
    values = vars(parser.parse_args(args))
    action = values.pop('action')
    project = Path.cwd().resolve()
    if action == 'inbox':
        return output(inbox(project))
    if action == 'models':
        return output(model_notes.history(project, **values))
    if action == 'model-note':
        return output(model_notes.add(project, **values))
    key = values.pop('key')
    if action == '_worker':
        return worker(project, key, **values)
    if action == 'watch':
        return watch(project, key, **values)
    if action == 'handoff':
        return output(handoff(project, key))
    if action == 'note':
        return output(note(project, key, **values))
    compact = values.pop('compact', False)
    downloads = values.pop('downloads', False)
    if action in LAUNCH:
        follow = values.pop('follow')
        info = LAUNCH[action](project, key, **values)
        if not downloads:
            output(brief(info) if compact else info)
        if follow or downloads:
            watch(project, key, 0, compact, downloads)
    elif action == 'result':
        if any(values[k] is not None for k in ('child', 'offset', 'limit')):
            return output(page(project, key, **{k: v for k, v in values.items() if v is not None}))
        path = folder(project, key)
        _, state = load(path)
        output(verify(path, state['receipts'][str(values['id'])]))
    elif action in ('report', 'status'):
        if compact and not values['after']:
            values['after'] = None
        info = snapshot(project, key, report=action == 'report', **values)
        if downloads:
            return output(download(info))
        output(brief(info) if compact else info)
    else:
        info = send(project, key, action, **values)
        output(info)
        if downloads:
            watch(project, key, values['after'], downloads=True)


def entry(args):
    try:
        return main(args)
    except KeyboardInterrupt:
        return 130
    except (ValueError, KeyError, OSError, TypeError) as exc:
        output({'error': str(exc) if type(exc) is ValueError else type(exc).__name__})
        return 2
