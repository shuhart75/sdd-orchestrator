"""Run an explicitly registered project procedure through its JSON protocol."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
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
MAX_BATCH_ITEMS = 256
DEFAULT_WORKERS = 2
DEFAULT_READ_TIMEOUT = 150
TIMEOUT_DELAY = 15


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
    if (not isinstance(manifest, dict) or set(manifest) - {'workers', 'read_timeout'} != required
            or type(manifest['version']) is not int
            or manifest['version'] != 1 or not isinstance(manifest['id'], str)
            or not IDENTIFIER.fullmatch(manifest['id'])):
        raise ValueError('Некорректный манифест процедуры проекта.')
    workers = manifest.get('workers', DEFAULT_WORKERS)
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError('Число исполнителей процедуры должно быть от 1 до 8.')
    timeout = manifest.get('read_timeout', DEFAULT_READ_TIMEOUT)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError('Время ожидания операции чтения должно быть от 1 до 300 секунд.')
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

    def append(self, operation, *, depends_on=None, **fields):
        steps = self.state['steps']
        if depends_on is None:
            depends_on = [steps[-1]['id']] if steps else []
        step = dict(id=uuid.uuid4().hex, operation=operation, **self.operations[operation],
                    check='Получить и сохранить результат зарегистрированной операции.',
                    depends_on=depends_on, status='pending', **fields)
        steps.append(step)
        return step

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
            if 'procedure_batch' in self.state:
                self.run_batch()
                continue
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
                or receipt.get('item') != step.get('procedure_item', {}).get('id')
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
        request, attempt = self.prepare(step, method)
        receipt = self.execute(step, request, attempt)
        self.check_cancel()
        if receipt.get('reason'):
            self.block(step, receipt['reason'])
        self.accept(step, receipt['response'])

    def prepare(self, step, method):
        if (self.snapshot.is_symlink() or not self.snapshot.is_file() or
                fingerprint(self.manifest, self.snapshot.read_bytes()) != self.state['procedure']['fingerprint']):
            raise Blocked('Зарегистрированный адаптер процедуры изменился.')
        if self.directory.is_symlink():
            raise Blocked('Каталог квитанций процедуры недоступен.')
        self.check_cancel()
        attempt = uuid.uuid4().hex
        request = {'version': 1, 'procedure': self.manifest['id'], 'operation': step['operation'],
                   'method': method, 'mode': 'read' if method == 'reconcile' else step['mode'],
                   'operation_id': step['id'], 'assignment': self.brief, 'cursor': self.state['procedure_cursor'],
                   'answer': self.state.get('procedure_answer')}
        if 'procedure_item' in step:
            item = step['procedure_item']
            root = self.path.parent/'procedure-artifacts'
            if root.is_symlink():
                raise Blocked('Каталог результатов процедуры недоступен.')
            work_dir = root/attempt
            root.mkdir(mode=0o700, exist_ok=True)
            work_dir.mkdir(mode=0o700)
            request.update(item=item['id'], cursor=item['cursor'], work_dir=str(work_dir.resolve()))
        if 'procedure_items' in step:
            by_id = {item['id']: item for item in self.state['steps']}
            request['items'] = [self.item_result(by_id[key]) for key in step['procedure_items']]
        step.update(status='running', procedure_attempt=attempt)
        step.pop('recovery_note', None)
        self.persist()
        return request, attempt

    def execute(self, step, request, attempt):
        from project_checks import run_command

        method = request['method']
        timeout = self.manifest.get('read_timeout', DEFAULT_READ_TIMEOUT) if 'item' in request else 300
        receipt = run_command([sys.executable, '-I', '-S', '-B', '-X', 'utf8', str(self.snapshot)],
                              self.project, self.cancel, request=request, timeout=timeout)
        receipt.update(attempt=attempt, step=step['id'], operation=step['operation'],
                       procedure=self.state['procedure'], method=method, finished_at=time.time())
        if 'item' in request:
            receipt.update(item=request['item'], work_dir=request['work_dir'])
        if not receipt.get('reason'):
            if receipt['exit_code'] == 0:
                try:
                    receipt['response'] = self.response(receipt['stdout'], method, item='item' in request)
                except (ValueError, RecursionError) as exc:
                    receipt['reason'] = str(exc)
            else:
                receipt['reason'] = 'ненулевой код выхода ' + str(receipt['exit_code'])
        save(self.directory/(attempt + '.json'), receipt)
        return receipt

    def response(self, output, method, *, item=False):
        response = json.loads(output)
        if not isinstance(response, dict) or not message(response.get('message')):
            raise ValueError('Ожидался JSON-ответ операции с пояснением.')
        status = response.get('status')
        common = {'status', 'message'}
        if item:
            fields = self.item_fields(response)
        elif status in ('advance', 'question', 'parallel'):
            operation = response.get('next')
            if not isinstance(operation, str) or operation not in self.operations:
                raise ValueError('Процедура указала незарегистрированную операцию.')
            fields = common | {'next', 'cursor'}
            if status == 'parallel':
                fields.add('items')
                self.validate_items(response.get('items'))
        elif status in ('complete', 'blocked') or (status == 'retry' and method == 'reconcile'):
            fields = common
        else:
            raise ValueError('Неизвестный результат операции процедуры.')
        if set(response) != fields:
            raise ValueError('Ответ операции не соответствует протоколу.')
        return response

    def validate_items(self, items):
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH_ITEMS:
            raise ValueError('Нужен список операций чтения для параллельного выполнения.')
        keys = set()
        for item in items:
            if not isinstance(item, dict) or set(item) != {'id', 'operation', 'cursor'}:
                raise ValueError('Некорректное описание операции чтения.')
            key, operation = item['id'], item['operation']
            if (not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,80}', key)
                    or key in keys or not isinstance(operation, str)
                    or self.operations.get(operation, {}).get('mode') != 'read'):
                raise ValueError('Пачка требует уникальных идентификаторов и зарегистрированных операций чтения.')
            keys.add(key)

    @staticmethod
    def item_fields(response):
        status = response['status']
        common = {'status', 'message'}
        if status == 'collected':
            return common | {'result'}
        if status == 'blocked':
            return common
        delay = response.get('retry_after')
        if status == 'deferred' and type(delay) is int and 0 <= delay <= 3600:
            return common | {'retry_after'}
        raise ValueError('Операция чтения должна вернуть collected, deferred или blocked.')

    def item_result(self, step):
        receipt = self.receipt(step)
        if step['status'] != 'done' or not receipt or receipt.get('response', {}).get('status') != 'collected':
            raise Blocked('Не подтверждён результат операции чтения «' + step['title'] + '».')
        attempt = receipt['attempt']
        work_dir = self.path.parent/'procedure-artifacts'/attempt
        if (work_dir.resolve() != work_dir.absolute() or not work_dir.is_dir()
                or receipt.get('work_dir') != str(work_dir)):
            raise Blocked('Недоступен каталог результата операции чтения «' + step['title'] + '».')
        return {'id': step['procedure_item']['id'], 'result': receipt['response']['result'],
                'work_dir': str(work_dir)}

    def start_batch(self, step, response):
        step.update(status='done', result=response['message'])
        children = [self.append(item['operation'], depends_on=[step['id']],
                                procedure_item={'id': item['id'], 'cursor': item['cursor']})
                    for item in response['items']]
        for child in children:
            child['title'] += ' · ' + child['procedure_item']['id']
        ids = [child['id'] for child in children]
        self.append(response['next'], depends_on=ids, procedure_items=ids)
        self.state['procedure_batch'] = {'items': ids}

    def settle_item(self, step, receipt, batch):
        response = receipt.get('response', {})
        status, reason = response.get('status'), receipt.get('reason')
        if status == 'collected':
            step.update(status='done', result=response['message'])
            if batch.get('probe') == step['id']:
                batch.pop('probe')
                batch.pop('retry_at', None)
        elif status == 'deferred' or reason == 'timeout':
            delay = response.get('retry_after', TIMEOUT_DELAY)
            batch['retry_at'] = max(batch.get('retry_at', 0), receipt['finished_at'] + delay)
            detail = response.get('message', 'Истекло время ожидания ответа источника.')
            step.setdefault('recovery_history', []).append({'at': receipt['finished_at'], 'detail': detail})
            if step.get('automatic_retry'):
                step.update(status='pending', recovery_note='Источник не ответил после повторной попытки.')
                self.persist()
                raise Blocked(step['recovery_note'] + ' ' + detail)
            step.update(status='pending', automatic_retry=True, recovery_note=detail)
            if not batch.get('probe'):
                batch['probe'] = step['id']
                self.persist()
                self.ui.notify(f'{detail} Следующая попытка после паузы в {delay} с.')
                return
        else:
            if reason not in ('cleanup-unconfirmed', 'cancelled'):
                step['status'] = 'pending'
            self.block(step, reason or response['message'])
        self.persist()

    def run_batch(self):
        batch = self.state['procedure_batch']
        by_id = {step['id']: step for step in self.state['steps']}
        items = [by_id[key] for key in batch['items']]
        failures = []
        for step in items:
            if step['status'] == 'running':
                receipt = self.receipt(step)
                if not receipt or receipt.get('reason') == 'cancelled':
                    step['status'] = 'pending'
                else:
                    try:
                        self.settle_item(step, receipt, batch)
                    except Blocked as exc:
                        failures.append(exc)
        if failures:
            raise failures[0]
        self.persist()

        workers = self.manifest.get('workers', DEFAULT_WORKERS)
        running = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while True:
                if not failures:
                    self.check_cancel()
                    probe = batch.get('probe')
                    if time.time() >= batch.get('retry_at', 0) and (not probe or not running):
                        ready = [step for step in items if step['status'] == 'pending'
                                 and (not probe or step['id'] == probe)]
                        for step in ready[:workers - len(running)]:
                            request, attempt = self.prepare(step, 'execute')
                            running[pool.submit(self.execute, step, request, attempt)] = step
                if not running:
                    if failures:
                        raise failures[0]
                    if all(step['status'] == 'done' for step in items):
                        del self.state['procedure_batch']
                        self.persist()
                        return
                    time.sleep(.2)
                    continue
                finished, _ = wait(running, return_when=FIRST_COMPLETED, timeout=.2)
                for future in finished:
                    step = running.pop(future)
                    try:
                        self.settle_item(step, future.result(), batch)
                    except (Blocked, OSError) as exc:
                        failures.append(exc)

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
            elif status == 'parallel':
                self.start_batch(step, response)
            else:
                step.update(status='done', result=detail)
                self.append(response['next'])
        self.persist()
        if status != 'question':
            self.ui.notify(detail)
