"""Durable web command receipts. Only fixed actions, never user-supplied commands."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from controller import digest, read, save
from platform_support import FileLock
import operator_control

ACTIONS = {'resume', 'new', 'stop', 'restart', 'diagnostics', 'export', 'preview'}
ID = re.compile(r'[0-9a-f]{32}')


def revision(config):
    state = operator_control.status(Path(config).parent) if config else {'active': False, 'instance': None}
    data = [str(config) if config else None, digest(config) if config else None, state['active'], state['instance']]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


class Actions:
    def __init__(self, folder, scope=None, *, check_registry=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.children = []
        self.scope = scope
        self.check_registry = check_registry

    def path(self, key):
        if not isinstance(key, str) or not ID.fullmatch(key):
            raise ValueError('Некорректный идентификатор операции.')
        folder = self.folder/key
        if folder.is_symlink():
            raise ValueError('Некорректный каталог операции.')
        return folder

    def operations(self, *, history=False):
        self.children = [p for p in self.children if p.poll() is None]
        result = []
        for folder in sorted(self.folder.iterdir(), key=lambda p: p.name):
            if not ID.fullmatch(folder.name) or folder.is_symlink():
                continue
            try:
                request = read(folder/'request.json')
                state = read(folder/'state.json') if (folder/'state.json').exists() else {'status': 'queued'}
                question = state.get('question') or {}
                if (state['status'] == 'waiting' and ID.fullmatch(question.get('id', ''))
                        and (folder/('reply-' + question['id'] + '.json')).is_file()):
                    state = {**state, 'status': 'running', 'question': None}
                if state['status'] in ('queued', 'running', 'waiting') and time.time()-state.get('launched_at', request['created_at']) > 30:
                    try:
                        with FileLock(folder/'worker.lock'):
                            state = {**state, 'status': 'failed', 'question': None, 'worker_missing': True,
                                     'error': 'Процесс операции завершился без квитанции. Проверьте состояние запуска перед повтором.'}
                    except BlockingIOError:
                        pass
                result.append({**state, **({'workspace': request['workspace']} if 'workspace' in request else {}), 'id': folder.name, 'action': request['action'],
                               'created_at': request['created_at'], 'config': state.get('config', request.get('config'))})
            except (OSError, ValueError, KeyError):
                continue
        ordered = sorted(result, key=lambda x: x['created_at'], reverse=True)
        return [op for i, op in enumerate(ordered) if history or i < 30 or op['status'] in ('queued', 'running', 'waiting')]

    def general_assignment_path(self, workspace):
        folder = self.path(workspace['task'])
        path = folder/'request.json'
        if not path.is_file() or path.is_symlink():
            raise ValueError('Обычное поручение не найдено.')
        source = read(path)
        binding = source.get('workspace') or {}
        if (source.get('action') != 'new' or source.get('config') or workspace['source_mode'] != 'folder'
                or any(binding.get(key) != workspace[key] for key in ('project', 'task', 'source_mode'))):
            raise ValueError('Диагностика относится к другому поручению.')
        return folder

    def submit(self, config, payload, *, workspace=None, chat_context=None):
        if (not isinstance(payload, dict) or set(payload) not in ({'id', 'action', 'revision'}, {'id', 'action', 'revision', 'brief'})
                or (payload.get('action') not in ACTIONS and not (workspace and payload.get('action') == 'chat'))):
            raise ValueError('Некорректное действие.')
        folder = self.path(payload['id'])
        with FileLock(self.folder/'submit.lock'):
            if (folder/'request.json').exists():
                previous = read(folder/'request.json')
                if previous['intent'] != payload or previous.get('workspace') != workspace:
                    raise ValueError('Идентификатор уже относится к другой операции.')
                return {'id': folder.name, 'accepted': True}
            if payload.get('action') == 'chat' and (not workspace or 'brief' in payload or not chat_context):
                raise ValueError('Укажите контекст диалога.')
            if 'brief' in payload:
                if payload['action'] != 'new':
                    raise ValueError('Постановка разрешена только для новой работы.')
                from operator_task import validate
                validate(payload['brief'], git_required=not workspace or workspace['source_mode'] == 'git')
            if payload['revision'] != revision(config):
                raise ValueError('Выбранный запуск или контроллер изменился. Обновите страницу.')
            action = payload['action']
            current = operator_control.status(config.parent) if config else {'active': False, 'controllable': False}
            if action == 'diagnostics' and config is None and workspace:
                self.general_assignment_path(workspace)
            elif action not in ('new', 'chat') and config is None:
                raise ValueError('Сначала выберите или создайте запуск.')
            # A stop/diagnostic may run while the lifecycle worker is executing SDD.
            busy = [op for op in self.operations() if op['status'] in ('queued', 'running', 'waiting')
                    and op['action'] in ('new', 'resume', 'restart', 'export', 'preview')]
            if workspace:
                busy = [op for op in busy if (op.get('workspace') or {}).get('task') == workspace['task']
                        or (config and op.get('config') == str(config))]
            if action in ('new', 'resume', 'export', 'preview') and (current['active'] or busy):
                raise ValueError('Уже выполняется запуск или мастер. Завершите текущую операцию.')
            if action == 'restart' and (not current['controllable'] or any(op.get('phase') != 'execution' for op in busy)):
                raise ValueError('Перезапуск сейчас недоступен: нужна управляемая работающая сессия.')
            if action == 'diagnostics' and any(op['action'] == 'diagnostics' and op['status'] in ('queued', 'running', 'waiting') for op in self.operations()):
                raise ValueError('Диагностика уже собирается.')
            if action == 'stop' and not current['controllable']:
                raise ValueError(current.get('reason') or 'Нет управляемого работающего контроллера.')
            request = {'intent': payload, 'action': action, 'created_at': time.time(),
                       'config': str(config) if config else None, 'config_sha256': digest(config) if config else None,
                       'instance': current.get('instance')}
            if workspace:
                request['workspace'] = workspace
            if chat_context is not None:
                request['chat_context'] = chat_context
            folder.mkdir(mode=0o700, exist_ok=True)
            save(folder/'request.json', request)
            if action == 'stop':
                try:
                    operator_control.request_stop(config.parent, current['instance'], folder.name)
                    save(folder/'state.json', {'status': 'succeeded', 'phase': 'stop-requested',
                         'notice': 'Запрос остановки отправлен. Дождитесь освобождения контроллера; сервисы проверяются отдельно.'})
                except (OSError, ValueError) as exc:
                    save(folder/'state.json', {'status': 'failed', 'error': str(exc)})
                    raise
            else:
                save(folder/'state.json', {'status': 'queued'})
                try:
                    self.launch_worker(folder)
                except OSError as exc:
                    save(folder/'state.json', {'status': 'failed', 'error': str(exc)})
                    raise
        return {'id': folder.name, 'accepted': True}

    def launch_worker(self, folder):
        with (folder/'worker.log').open('ab') as log:
            from platform_support import launch_process
            launch = self.scope.launch if self.scope else launch_process
            argv = [sys.executable, str(Path(__file__).with_name('operator_worker.py')), '--operation', str(folder)]
            if self.check_registry:
                argv += ['--check-registry', str(self.check_registry)]
            child = launch(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                           env={**os.environ, 'PYTHONUTF8': '1'})
        self.children.append(child)

    def resume_general(self, workspace, key, *, automatic=False):
        folder = self.general_assignment_path(workspace)
        if not ID.fullmatch(key) or not (folder/'general-plan.json').is_file():
            raise ValueError('Нет сохранённого плана для продолжения.')
        receipt = folder/('resume-' + key + '.json')
        with FileLock(self.folder/'submit.lock'):
            if receipt.exists():
                return {'saved': not automatic}
            with FileLock(folder/'worker.lock'):
                state = read(folder/'state.json')
                abandoned = (state['status'] in ('running','waiting','queued') and
                             time.time()-state.get('launched_at', read(folder/'request.json')['created_at']) > 30)
                if automatic and (not abandoned or (folder/'cancel.json').exists()):
                    return {'saved': False}
                if state['status'] not in ('stopped','failed','blocked') and not abandoned:
                    raise ValueError('Поручение уже выполняется или завершено.')
                (folder/'cancel.json').unlink(missing_ok=True)
                # The child acquires the same worker lock after the launcher releases it.
                launched_at = time.time()
                state.update(status='queued', launched_at=launched_at, updated_at=launched_at,
                             question=None, failure=None, error=None)
                save(folder/'state.json', state)
                save(receipt, {'at':state['launched_at']})
            try:
                self.launch_worker(folder)
            except OSError as exc:
                save(folder/'state.json', {**state,'status':'failed','error':str(exc)})
                receipt.unlink(missing_ok=True)
                raise
        return {'saved': True}

    def reply(self, payload):
        if not isinstance(payload, dict) or set(payload) != {'operation', 'question', 'value'}:
            raise ValueError('Некорректный ответ мастеру.')
        folder = self.path(payload['operation'])
        if not isinstance(payload['question'], str) or not ID.fullmatch(payload['question']):
            raise ValueError('Некорректный вопрос мастера.')
        path = folder/('reply-' + payload['question'] + '.json')
        with FileLock(self.folder/'submit.lock'):
            if path.exists():
                if read(path)['value'] != payload['value']:
                    raise ValueError('Другой ответ уже сохранён.')
                return {'saved': True}
            if (folder/'cancel.json').exists():
                raise ValueError('Мастер уже отменён. Ответ не применён.')
            state = read(folder/'state.json')
            q = state.get('question') or {}
            if state['status'] != 'waiting' or q.get('id') != payload['question']:
                raise ValueError('Вопрос мастера уже изменился.')
            value = payload['value']
            if q['kind'] in ('choose', 'confirm'):
                valid = type(value) is int and 0 <= value < len(q['options'])
            else:
                valid = isinstance(value, str) and 0 < len(value) <= 4096
            if not valid:
                raise ValueError('Выберите вариант или укажите полный путь.')
            save(path, {'value': value, 'title': q.get('title'), 'asked_at': q.get('created_at') or state.get('updated_at'),
                        'text': q['options'][value] if type(value) is int else value, 'answered_at': time.time()})
        return {'saved': True}

    def cancel(self, key):
        folder = self.path(key)
        with FileLock(self.folder/'submit.lock'):
            state = read(folder/'state.json')
            if state.get('general') and state['status'] in ('running', 'waiting'):
                save(folder/'cancel.json', {'cancel': True})
                return {'cancelled': True}
            qid = (state.get('question') or {}).get('id', '')
            if state.get('status') != 'waiting' or (folder/('reply-' + qid + '.json')).exists():
                raise ValueError('Мастер уже продолжен. Для остановки работы используйте отдельное действие.')
            save(folder/'cancel.json', {'cancel': True})
        return {'cancelled': True}

    def artifact(self, key):
        folder = self.path(key)
        state = read(folder/'state.json')
        path = Path(state.get('artifact', ''))
        if state.get('status') != 'succeeded' or not path.is_file() or path.is_symlink():
            raise ValueError('Файл результата ещё не готов.')
        if digest(path) != state.get('artifact_sha256'):
            raise ValueError('Файл результата изменился после создания.')
        return path
