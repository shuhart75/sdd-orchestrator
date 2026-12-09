"""Run an explicitly registered project procedure through its JSON protocol."""
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import uuid

from controller import Blocked, Interrupted, read, save
from platform_support import FileLock


IDENTIFIER = re.compile(r'[a-z][a-z0-9_.-]{0,63}')
ATTEMPT = re.compile(r'[a-f0-9]{32}')
SNAPSHOT = 'procedure-entry.py'
RECEIPTS = 'procedure-receipts'


def message(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 4000


def normalized(text):
    return ' '.join(text.casefold().strip().rstrip('.!').split())


def fingerprint(manifest, source):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode('utf-8') + b'\0' + source).hexdigest()


def register_procedure(directory, manifest_path):
    manifest_path = manifest_path.expanduser().resolve(strict=True)
    manifest = read(manifest_path)
    required = {'version', 'id', 'aliases', 'script', 'start', 'operations'}
    if (not isinstance(manifest, dict) or set(manifest) != required or type(manifest['version']) is not int
            or manifest['version'] != 1 or not isinstance(manifest['id'], str)
            or not IDENTIFIER.fullmatch(manifest['id'])):
        raise ValueError('Некорректный манифест процедуры проекта.')
    aliases = manifest['aliases']
    if (not isinstance(aliases, list) or not aliases or not all(message(alias) and normalized(alias) for alias in aliases)
            or len({normalized(alias) for alias in aliases}) != len(aliases)):
        raise ValueError('Укажите непустые уникальные фразы запуска процедуры.')
    operations = manifest['operations']
    if (not isinstance(operations, dict) or not isinstance(manifest['start'], str)
            or manifest['start'] not in operations):
        raise ValueError('В манифесте отсутствует начальная операция.')
    for name, operation in operations.items():
        if (not IDENTIFIER.fullmatch(name) or not isinstance(operation, dict)
                or set(operation) != {'mode', 'title'} or operation['mode'] not in ('read', 'write')
                or not message(operation['title'])):
            raise ValueError('У каждой операции должны быть название и режим read или write.')
    script = manifest['script']
    if not isinstance(script, str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.py', script):
        raise ValueError('Укажите имя Python-адаптера рядом с манифестом.')
    path = manifest_path.parent/script
    if path.is_symlink() or not path.is_file():
        raise ValueError('Python-адаптер процедуры недоступен.')
    source = path.read_bytes()
    compile(source, str(path), 'exec')
    (directory/SNAPSHOT).write_bytes(source)
    return {'manifest': manifest, 'fingerprint': fingerprint(manifest, source)}


def run_if_selected(ui, brief, binding, registry_path, project, cancel):
    path = ui.folder/'general-plan.json'
    state = read(path) if path.exists() else None
    pinned = state.get('procedure') if state else None
    if state is not None and pinned is None:
        # Existing model plans can contain applied work and questions.
        return False
    registry = read(registry_path) if registry_path else {}
    config = registry.get('procedure') if registry.get('project') == str(project) else None
    if not pinned:
        if not config or normalized(brief['description']) not in {
                normalized(alias) for alias in config['manifest']['aliases']}:
            return False
    if not config:
        raise Blocked('Для продолжения подключите зарегистрированную процедуру этого проекта.')
    manifest = config['manifest']
    snapshot = registry_path.parent/SNAPSHOT
    identity = {'id': manifest['id'], 'project': str(project), 'fingerprint': config['fingerprint']}
    if pinned and pinned != identity:
        raise Blocked('Зарегистрированная процедура изменилась. Для продолжения нужна исходная версия.')
    if (snapshot.is_symlink() or not snapshot.is_file()
            or fingerprint(manifest, snapshot.read_bytes()) != identity['fingerprint']):
        raise Blocked('Зарегистрированный адаптер процедуры изменился.')
    project_lock = path.parent.parent/('general-write-' + binding['project'] + '.lock')
    procedure = ProcedureRun(ui, path, state, identity, manifest, snapshot, brief, project, project_lock, cancel)
    result = procedure.run()
    ui.write(status='succeeded', phase='finished', result=result, failure=None, error=None)
    return True


class ProcedureRun:
    def __init__(self, ui, path, state, identity, manifest, snapshot, brief, project, project_lock, cancel):
        self.ui, self.path, self.cancel = ui, path, cancel
        self.manifest, self.snapshot = manifest, snapshot
        self.project, self.brief = project, brief
        self.operations = manifest['operations']
        self.directory = path.parent/RECEIPTS
        self.project_lock = project_lock
        self.state = state
        if state is None:
            self.state = dict(procedure=identity, steps=[], answers=[], sources=[], procedure_cursor=None)
            self.append(manifest['start'])
            self.persist()

    def append(self, operation):
        steps = self.state['steps']
        steps.append(dict(id=uuid.uuid4().hex, operation=operation, **self.operations[operation],
                          check='Получить и сохранить результат зарегистрированной операции.',
                          depends_on=[steps[-1]['id']] if steps else [], status='pending'))

    def persist(self):
        now = time.time()
        journal = self.state.setdefault('step_journal', {})
        for step in self.state['steps']:
            timeline = journal.setdefault(step['id'], [])
            if not timeline or timeline[-1]['status'] != step['status']:
                timeline.append(dict(at=now, status=step['status']))
                step['updated_at'] = now
        self.state['updated_at'] = now
        save(self.path, self.state)

    def check_cancel(self):
        if self.cancel.is_set():
            raise Interrupted('Поручение остановлено.')

    def ask(self, step):
        answer = self.ui.ask('text', step['question'], question_id=step['decision'])
        self.check_cancel()
        self.state['answers'].append({'question': step['question'], 'operator': answer})
        self.state['procedure_answer'] = answer
        step.update(status='done', result='Ответ сохранён.')
        self.append(step.pop('continuation'))
        self.persist()
        self.ui.write(answers=self.state['answers'])

    def run(self):
        self.ui.write(phase='execution')
        while True:
            self.check_cancel()
            if 'procedure_result' in self.state:
                return self.state['procedure_result']
            step = self.state['steps'][-1]
            if step['status'] == 'question':
                self.ask(step)
            else:
                self.advance(step)

    def receipt(self, step):
        attempt = step.get('procedure_attempt')
        if not isinstance(attempt, str) or not ATTEMPT.fullmatch(attempt):
            raise Blocked('Некорректный номер попытки процедуры.')
        path = self.directory/(attempt + '.json')
        if self.directory.is_symlink() or path.is_symlink():
            raise Blocked('Квитанция процедуры недоступна.')
        if not path.is_file():
            return None
        receipt = read(path)
        if (receipt['attempt'] != attempt or receipt['step'] != step['id']
                or receipt['operation'] != step['operation']
                or receipt['procedure'] != self.state['procedure']):
            raise Blocked('Квитанция относится к другой операции.')
        return receipt

    def advance(self, step):
        if step['status'] == 'running':
            receipt = self.receipt(step)
            if receipt is not None and not receipt.get('reason'):
                self.accept(step, receipt['response'])
                return
            if receipt and receipt['reason'] == 'cleanup-unconfirmed':
                raise Blocked('Завершение процесса операции не подтверждено.')
            # An unknown write must be reconciled by the adapter before any retry.
            method = 'reconcile' if step['mode'] == 'write' else 'execute'
        else:
            method = 'reconcile' if step['status'] == 'reconcile' else 'execute'

        if step['mode'] == 'write':
            while True:
                self.check_cancel()
                lock = FileLock(self.project_lock)
                try:
                    lock.__enter__()
                    break
                except BlockingIOError:
                    time.sleep(.2)
            try:
                self.invoke(step, method)
            finally:
                lock.__exit__(None, None, None)
        else:
            self.invoke(step, method)

    def invoke(self, step, method):
        from project_checks import run_command

        if (self.snapshot.is_symlink() or not self.snapshot.is_file() or
                fingerprint(self.manifest, self.snapshot.read_bytes()) != self.state['procedure']['fingerprint']):
            raise Blocked('Зарегистрированный адаптер процедуры изменился.')
        if self.directory.is_symlink():
            raise Blocked('Каталог квитанций процедуры недоступен.')
        self.check_cancel()
        attempt = uuid.uuid4().hex
        step.update(status='running', procedure_attempt=attempt)
        step.pop('recovery_note', None)
        self.persist()
        request = {'version': 1, 'procedure': self.manifest['id'], 'operation': step['operation'],
                   'method': method, 'mode': 'read' if method == 'reconcile' else step['mode'],
                   'operation_id': step['id'], 'assignment': self.brief, 'cursor': self.state['procedure_cursor'],
                   'answer': self.state.get('procedure_answer')}
        receipt = run_command([sys.executable, '-I', '-S', '-B', '-X', 'utf8', str(self.snapshot)],
                              self.project, self.cancel, request=request, timeout=300)
        receipt.update(attempt=attempt, step=step['id'], operation=step['operation'],
                       procedure=self.state['procedure'], method=method, finished_at=time.time())
        if not receipt.get('reason'):
            if receipt['exit_code'] == 0:
                try:
                    receipt['response'] = self.response(receipt['stdout'], method)
                except (ValueError, RecursionError) as exc:
                    receipt['reason'] = str(exc)
            else:
                receipt['reason'] = 'ненулевой код выхода ' + str(receipt['exit_code'])
        save(self.directory/(attempt + '.json'), receipt)
        self.check_cancel()
        if receipt.get('reason'):
            self.block(step, receipt['reason'])
        self.accept(step, receipt['response'])

    def response(self, output, method):
        response = json.loads(output)
        if not isinstance(response, dict) or not message(response.get('message')):
            raise ValueError('Ожидался JSON-ответ операции с пояснением.')
        status = response.get('status')
        common = {'status', 'message'}
        if status in ('advance', 'question'):
            operation = response.get('next')
            if not isinstance(operation, str) or operation not in self.operations:
                raise ValueError('Процедура указала незарегистрированную операцию.')
            fields = common | {'next', 'cursor'}
        elif status in ('complete', 'blocked') or (status == 'retry' and method == 'reconcile'):
            fields = common
        else:
            raise ValueError('Неизвестный результат операции процедуры.')
        if set(response) != fields:
            raise ValueError('Ответ операции не соответствует протоколу.')
        return response

    def block(self, step, reason):
        step['recovery_note'] = 'Операция «' + step['title'] + '» остановилась. ' + reason
        self.persist()
        raise Blocked(step['recovery_note'])

    def accept(self, step, response):
        status, detail = response['status'], response['message']
        if status == 'blocked':
            step['status'] = 'reconcile' if step['mode'] == 'write' else 'pending'
            self.block(step, detail)
        if status == 'retry':
            step['status'] = 'pending'
            self.persist()
            return

        self.state.pop('procedure_answer', None)
        step.pop('recovery_note', None)
        if status == 'complete':
            self.state['procedure_result'] = detail
            step.update(status='done', result=detail)
        else:
            self.state['procedure_cursor'] = response['cursor']
            if status == 'question':
                step.update(status='question', question=detail, decision=uuid.uuid4().hex,
                            continuation=response['next'])
            else:
                step.update(status='done', result=detail)
                self.append(response['next'])
        self.persist()
        if status != 'question':
            self.ui.notify(detail)
