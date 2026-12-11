"""Detached worker for fixed web actions and the existing bootstrap wizard."""
import argparse
import json
from pathlib import Path
from threading import RLock
import time
import uuid

from controller import Blocked, Interrupted, Runner, digest, read, save
from general_recovery import AuditBlocked
from platform_support import FileLock
import bootstrap
import operator_control


class WizardCancelled(Blocked):
    pass


class WebUI:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.lock = RLock()
        self.state = {'status': 'running', 'phase': 'preparation', 'messages': []}
        saved = self.folder/'state.json'
        if saved.is_file():
            launched_at = read(saved).get('launched_at')
            if launched_at is not None:
                self.state['launched_at'] = launched_at
        self.write()

    def write(self, **values):
        with self.lock:
            self.state.update(values)
            if values.get('artifact'):
                self.state['artifact_sha256'] = digest(values['artifact'])
            self.state['updated_at'] = time.time()
            save(self.folder/'state.json', self.state)

    def notify(self, message):
        with self.lock:
            self.write(messages=(self.state['messages'] + [str(message)])[-12:])

    def ask(self, kind, title, options=None, *, question_id=None):
        key = question_id or uuid.uuid4().hex
        while True:
            answer = self.poll_answer(key, kind, title, options)
            if answer is not None:
                return answer
            time.sleep(.2)

    def poll_answer(self, key, kind, title, options=None):
        if (self.folder/'cancel.json').exists():
            raise WizardCancelled('Мастер отменён. Работающий запуск не останавливался.')
        path = self.folder/('reply-' + key + '.json')
        if path.is_file():
            response = read(path)
            self.write(status='running', question=None)
            return response['value']
        if (self.state.get('question') or {}).get('id') != key:
            self.write(status='waiting', question={'id':key, 'kind':kind, 'title':title,
                                                  'options':options or [], 'created_at':time.time()})
        return None

    def choose(self, title, items):
        if not items:
            raise ValueError('Empty chooser')
        return self.ask('choose', title, [str(i) for i in items])

    def confirm(self, message, action='Запустить'):
        if self.ask('confirm', message, [action, 'Отмена']) != 0:
            raise WizardCancelled('Запуск отменён. Ничего не остановлено.')

    def path(self, title, directory):
        while True:
            value = self.ask('folder' if directory else 'file', title)
            path = Path(value.strip().strip('"').strip("'")).expanduser()
            if path.is_absolute() and (path.is_dir() if directory else path.is_file()):
                return path.resolve()
            self.notify('Нужен полный путь к существующей ' + ('папке.' if directory else 'файлу.'))

    def folder(self, title):
        return self.path(title, True)

    def file(self, title):
        return self.path(title, False)

    def on_config(self, config):
        self.write(config=str(config), phase='execution', question=None)


def perform(folder, *, check_registry=None):
    folder = Path(folder)
    command = read(folder/'request.json')
    ui = WebUI(folder)
    try:
        action = command['action']
        config = Path(command['config']) if command.get('config') else None
        if config and digest(config) != command['config_sha256']:
            raise Blocked('Конфигурация изменилась после выбора действия.')
        if action == 'new' and (command.get('workspace') or {}).get('source_mode') == 'folder':
            import general_assignment
            general_assignment.run(ui, command['intent']['brief'], command['workspace'],
                                   check_registry=check_registry)
            return 0
        if action == 'restart':
            ui.write(phase='stopping')
            operator_control.request_stop(config.parent, command['instance'], folder.name)
            deadline = time.monotonic() + 120
            while operator_control.active(config.parent):
                if time.monotonic() >= deadline:
                    raise Blocked('Остановка ещё не подтверждена. Новый контроллер не запущен; проверьте состояние.')
                time.sleep(.25)
            if digest(config) != command['config_sha256']:
                raise Blocked('Конфигурация изменилась во время остановки.')
        if action in ('resume', 'restart'):
            code = bootstrap.resume(ui, config, on_config=ui.on_config)
            ui.write(status='stopped' if code == 130 else 'succeeded', phase='finished')
        elif action == 'new':
            brief = command.get('intent', {}).get('brief')
            if brief:
                from operator_task import packet, approve_plan
                binding = command.get('workspace')
                if binding and binding['source_mode'] != 'git':
                    from operator_workspace import prepare_source
                    ui.notify('Готовлю отдельную копию проекта.')
                    brief = {**brief, 'project': str(prepare_source(folder, brief['project'], binding['source_mode'], binding.get('commit')))}
                selected = packet(folder, brief)
                code = bootstrap.launch(ui=ui, new=True, repo_arg=brief['project'],
                    task_packet=selected, plan_approval=approve_plan, on_config=ui.on_config)
            else:
                code = bootstrap.launch(ui=ui, new=True, on_config=ui.on_config)
            ui.write(status='stopped' if code == 130 else 'succeeded', phase='finished')
        elif action == 'chat':
            from operator_workspace import agent_reply
            result = agent_reply(folder, command['chat_context'])
            ui.write(status='succeeded', phase='finished', response=result)
        elif action == 'diagnostics':
            import diagnostics
            ui.write(phase='diagnostics')
            if config:
                output = diagnostics.collect(config, destination=folder/'diagnostics.txt')
            else:
                from operator_actions import Actions
                from compact_diagnostics import collect_general
                source = Actions(folder.parent).general_assignment_path(command['workspace'])
                output = collect_general(source, folder/'diagnostics.txt')
            ui.write(status='succeeded', artifact=str(output), phase='finished',
                     notice='Диагностика содержит локальные данные. Перед отправкой другим людям просмотрите файл. '
                            'Во время работы запуска это наблюдения файлов в разные моменты, не атомарный снимок.')
        elif action == 'preview':
            from operator_project import stand_sources
            from operator_workspace import Workspace
            import operator_questions as questions
            ui.write(phase='preview-start')
            runner = Runner(config)
            with runner.locked():
                if not Workspace.ready(runner.root, runner.state):
                    raise Blocked('Стенд для просмотра можно запустить после завершения поручения.')
                sources = stand_sources(runner.root, questions.questions(runner.root), runner.state, completed=True)
                services = [item['service'] for item in sources if item['restartable']]
                if not services:
                    raise Blocked('Для этого поручения нет сохранённого веб-стенда.')
                runner.services.restore(runner.stop, preview=services)
                ui.write(phase='preview-ready')
                while not runner.stop.wait(.5):
                    pass
            ui.write(status='stopped', phase='finished')
        elif action == 'export':
            directory = ui.folder('Выберите папку для результата. Введите полный путь на этом компьютере.')
            output = directory/('sdd-result-' + folder.name + '.patch')
            ui.confirm('Экспортировать проверенный результат?\nФайл: ' + str(output), 'Экспортировать')
            runner = Runner(config)
            with runner.locked():
                artifact = runner.export(output)
            ui.write(status='succeeded', artifact=artifact, phase='finished')
        else:
            raise ValueError('Unsupported operation')
    except (Interrupted, WizardCancelled) as exc:
        ui.write(status='stopped', phase='finished', question=None, notice=str(exc))
        return 130
    except AuditBlocked as exc:
        ui.write(status='blocked', phase='execution', question=None, failure=None, error=str(exc))
        return 2
    except (Exception, KeyboardInterrupt) as exc:
        ui.write(status='failed', phase='finished', question=None, error=str(exc))
        return 2
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--operation', type=Path, required=True)
    parser.add_argument('--check-registry', type=Path)
    args = parser.parse_args()
    folder = args.operation.resolve(strict=True)
    with FileLock(folder/'worker.lock'):
        return perform(folder, check_registry=args.check_registry)


if __name__ == '__main__':
    raise SystemExit(main())
