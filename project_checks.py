"""Fixed project checks registered by the local controller operator."""
import ast
import hashlib
import http.client
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from controller import Blocked, Interrupted, read, save
from platform_support import launch_process
import project_reads
from transport import finish_process


TRACKER = 'tracker.config-status'
STAND = 'stand.readiness'
TRACKER_ENTRY = 'trackerctl.py'
MAX_OUTPUT = 32_768
MODES = {TRACKER: 'write', STAND: 'read'}
TITLES = {TRACKER: 'Проверить конфигурацию Tracker', STAND: 'Проверить готовность стенда'}
CRITERIA = {
    TRACKER: 'Фактический вывод config-status содержит must_stop=false и gaps=[], код выхода 0.',
    STAND: 'Настроенный локальный адрес проверки готовности отвечает HTTP 200.',
}
# Explicit aliases for local operations that can replace a refused model call.
RECOVERABLE_COMMANDS = {TRACKER: ('python3', 'scripts/trackerctl.py', 'config-status')}


def snapshot_tracker(directory, scripts):
    pending = {TRACKER_ENTRY, 'tracker_workflow.py'}
    captured = set()
    while pending:
        name = pending.pop()
        if name in captured:
            continue
        source = scripts/name
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError('Недоступен штатный модуль Tracker ' + name)
        content = source.read_bytes()
        for node in ast.walk(ast.parse(content, filename=str(source))):
            modules = []
            if isinstance(node, ast.Import):
                modules = [alias.name.partition('.')[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module.partition('.')[0]]
            for module in modules:
                dependency = module + '.py'
                if module not in sys.stdlib_module_names and (scripts/dependency).exists():
                    pending.add(dependency)
        (directory/name).write_bytes(content)
        captured.add(name)
    return sorted(captured)


def register(directory, project, *, tracker=False, stand_url=None, procedure=None, read_operations=None):
    project = project.expanduser().resolve(strict=True)
    if not project.is_dir():
        raise ValueError('Укажите папку проекта для штатных проверок.')
    registry = {'project': str(project), 'checks': {}}
    if tracker:
        # Snapshot trusted, explicitly registered code before any model session runs.
        # Isolate Python imports from the writable project and user site packages.
        modules = snapshot_tracker(directory, project/'scripts')
        override = os.environ.get('ANALYST_HARNESS_STATE_ROOT')
        root = Path(override).expanduser() if override else project/'.workspace-state'
        if not root.is_absolute():
            root = project/root
        registry['checks'][TRACKER] = {'state_root': str(root.resolve()), 'modules': modules}
    if stand_url:
        url = urlsplit(stand_url)
        if (url.scheme != 'http' or url.hostname not in ('127.0.0.1', '::1')
                or not url.port or url.username is not None or url.password is not None
                or not url.path or url.query or url.fragment):
            raise ValueError('Для стенда укажите HTTP-адрес проверки на 127.0.0.1 или [::1] с явным портом.')
        registry['checks'][STAND] = {'url': stand_url}
    if procedure:
        from project_procedure import register_procedure
        registry['procedure'] = register_procedure(directory, procedure)
    if read_operations:
        registry['reads'] = project_reads.register_reads(directory, read_operations, MODES)
    path = directory/'checks.json'
    save(path, registry)
    return path


class ProjectChecks:
    def __init__(self, registry, project):
        self.registry = registry
        self.project = project
        value = read(registry) if registry else {}
        matched = value.get('project') == str(project)
        self.checks = value.get('checks', {}) if matched else {}
        self.reads = value.get('reads', {}) if matched else {}

    def available(self):
        return ([{'id': name, 'title': TITLES[name], 'mode': MODES[name]} for name in self.checks]
                + [dict(id=name, **{key: config[key] for key in ('title', 'mode', 'parameters')})
                   for name, config in self.reads.items()])

    def plan_operations(self):
        return {**dict.fromkeys(self.checks), **self.reads}

    def recovery_operation(self, criterion, call):
        command = call.get('command')
        if not isinstance(command, str) or call.get('is_background', False) is not False:
            return None
        for key in ('directory', 'dir_path', 'cwd', 'workdir'):
            if key in call:
                directory = call[key]
                if not isinstance(directory, str) or Path(directory) not in (self.project, Path('.')):
                    return None
        try:
            argv = tuple(shlex.split(command))
        except ValueError:
            return None
        if argv[:3] == ('cd', str(self.project), '&&'):
            argv = argv[3:]
        for operation, registered in RECOVERABLE_COMMANDS.items():
            if (operation in self.checks and argv == registered
                    and ('`' + ' '.join(registered) + '`') in criterion):
                return operation

    def read_config(self, name, revision):
        config = self.reads.get(name)
        if not config or config['revision'] != revision:
            raise Blocked('Для операции «' + name + '» нужна исходная версия реестра чтения.')
        return config

    def require(self, name):
        if name not in self.checks:
            raise Blocked('Штатная проверка недоступна для этого проекта: ' + name)
        return self.checks[name]

    def fingerprint(self, name):
        config = self.require(name)
        key = hashlib.sha256(json.dumps([str(self.project), name, config], sort_keys=True).encode())
        if name == TRACKER:
            files = [self.registry.parent/file for file in config['modules']]
            files.append(Path(config['state_root'])/'tracker-config.json')
            for path in files:
                try:
                    with path.open('rb') as stream:
                        file_digest = hashlib.sha256()
                        for chunk in iter(lambda: stream.read(65536), b''):
                            file_digest.update(chunk)
                        key.update(file_digest.digest())
                except FileNotFoundError:
                    key.update(b'missing')
        return key.hexdigest()

    def run(self, name, cancel):
        config = self.require(name)
        if name == TRACKER:
            return tracker_status(self.project, self.registry.parent/TRACKER_ENTRY, config, cancel)
        return stand_status(config['url'], cancel)


def check_cancel(cancel):
    if cancel.is_set():
        raise Interrupted('Поручение остановлено.')


def tracker_status(project, script, config, cancel):
    # The launcher imports the registered sibling module from its private snapshot.
    entry = 'import runpy, sys; sys.path.insert(0, sys.argv[1]); sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name="__main__")'
    argv = [sys.executable, '-I', '-S', '-B', '-X', 'utf8', '-c', entry,
            str(script.parent), str(script), 'config-status']
    env = {**os.environ, 'ANALYST_HARNESS_STATE_ROOT': config['state_root']}
    data = run_command(argv, project, cancel, env=env)
    if data.get('reason'):
        return {**data, 'status': 'error'}
    try:
        report = json.loads(data['stdout'])
    except (ValueError, RecursionError):
        report = None
    if isinstance(report, dict) and report.get('path') == str(Path(config['state_root'])/'tracker-config.json'):
        if (data['exit_code'] == 0 and report.get('must_stop') is False and report.get('gaps') == []
                and report.get('status') == 'tracker-config-ready' and report.get('allowed_next_action') == 'begin'):
            return {**data, 'status': 'passed',
                    'result': 'Tracker готов. config-status: EXIT=0, must_stop=false, gaps=[], следующий шаг begin.'}
        question = report.get('next_question')
        contract = report.get('response_contract')
        if (data['exit_code'] == 3 and report.get('must_stop') is True and isinstance(question, str)
                and 0 < len(question) <= 4000 and report.get('allowed_next_action') == 'ask-user'
                and isinstance(contract, dict) and contract.get('type') == 'exact-single-question'
                and contract.get('text') == question and contract.get('additional_text_forbidden') is True):
            return {**data, 'status': 'needs-input', 'question': question}
    return {**data, 'status': 'error', 'reason': 'config-status-contract'}


def run_command(argv, cwd, cancel, *, env=None, request=None, timeout=15):
    """Capture a registered command inside the controller's process scope."""
    with (tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr,
          tempfile.TemporaryFile() as stdin):
        if request is not None:
            stdin.write(json.dumps(request, ensure_ascii=False).encode('utf-8'))
            stdin.seek(0)
        process, reason = None, None
        limit = time.monotonic() + timeout
        try:
            check_cancel(cancel)
            process = launch_process(argv, cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr, env=env)
            while process.poll() is None:
                check_cancel(cancel)
                if time.monotonic() >= limit:
                    reason = 'timeout'
                    break
                if any(os.fstat(file.fileno()).st_size > MAX_OUTPUT for file in (stdout, stderr)):
                    reason = 'output-limit'
                    break
                time.sleep(.05)
        except Interrupted:
            reason = 'cancelled'
        except OSError as exc:
            reason = type(exc).__name__
        finally:
            if process is not None and finish_process(process).get('preserved'):
                reason = 'cleanup-unconfirmed'
        data = {'exit_code': process.returncode if process is not None else None}
        for name, file in (('stdout', stdout), ('stderr', stderr)):
            file.seek(0)
            raw = file.read(MAX_OUTPUT + 1)
            if len(raw) > MAX_OUTPUT:
                reason = reason or 'output-limit'
            data[name] = raw[:MAX_OUTPUT].decode('utf-8', 'replace')
    return {**data, 'reason': reason} if reason else data


def stand_status(url, cancel):
    target = urlsplit(url)
    probes = []
    for delay in (0, .25, 1):
        check_cancel(cancel)
        if delay:
            time.sleep(delay)
        check_cancel(cancel)
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=2)
        try:
            connection.request('GET', target.path)
            with connection.getresponse() as response:
                probes.append({'http_status': response.status, 'at': time.time()})
                if response.status == 200:
                    return {'status': 'passed', 'probes': probes,
                            'result': f'Стенд ответил HTTP 200 на проверку {url}.'}
        except (OSError, http.client.HTTPException) as exc:
            probes.append({'error': type(exc).__name__, 'at': time.time()})
        finally:
            connection.close()
    return {'status': 'needs-input', 'probes': probes,
            'question': f'Стенд {url} не подтвердил готовность за три проверки. Сообщите, когда он будет доступен.'}
