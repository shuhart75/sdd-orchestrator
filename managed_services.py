"""Controller-owned local services, frozen launch inputs and verified readiness."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import threading
import time
import urllib.request
from urllib.parse import urlsplit, urlunsplit

import operator_questions as oq
from platform_support import launch_process, process_scope_pids, stop_process_scope
from service_inventory import inspect_services
from workspace import clone_snapshot


def discard_service_copy(path):
    def remove_readonly_file(remove, name, error):
        # Git can mark pack files read-only on Windows, even in a private clone.
        if (os.name != 'nt' or remove is not os.unlink or not isinstance(error[1], PermissionError)
                or Path(name).is_symlink()):
            raise error[1]
        mode = os.stat(name).st_mode
        if mode & stat.S_IWRITE:
            raise error[1]
        os.chmod(name, mode | stat.S_IWRITE)
        remove(name)

    shutil.rmtree(path, onerror=remove_readonly_file)


def port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.2):
            return True
    except OSError:
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def healthy(spec):
    try:
        health = spec['health']
        if 'url' not in health:
            return all(port_open(p) for p in spec['ports'])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(health['url'], timeout=2) as response:
            return response.status == health.get('status', 200)
    except (OSError, ValueError):
        return False


def manifest(root, paths):
    from controller import under, digest
    root = Path(root).resolve()
    result = {}
    for name in paths:
        if any(Path(root, *Path(name).parts[:i]).is_symlink() for i in range(1, len(Path(name).parts)+1)):
            raise ValueError('Service artifact path must not traverse symlinks')
        target = under(root, name)
        if not target.exists():
            # More detailed error for missing artifacts
            raise ValueError(f'Service artifact is missing: {name} (expected at {target})')
        if target.is_symlink():
            # Check if symlink points inside workspace (potentially safe)
            try:
                resolved = target.resolve()
                if resolved.is_relative_to(Path(root).resolve()):
                    # Symlink points inside workspace - could be safe but still reject for consistency
                    raise ValueError(f'Service artifact is a symlink (points to {resolved}): {name}. '
                                   'Build output must be real files/directories, not symlinks.')
                else:
                    raise ValueError(f'Service artifact is a symlink pointing outside workspace: {name} -> {resolved}')
            except (OSError, ValueError) as exc:
                raise ValueError(f'Service artifact is a broken or invalid symlink: {name}') from exc
        files = [target] if target.is_file() else list(target.rglob('*'))
        for path in files:
            if path.is_symlink():
                raise ValueError('Service artifacts must not contain symlinks')
            if path.is_file():
                result[path.relative_to(root).as_posix()] = digest(path)
    if not result:
        raise ValueError('Service launch needs nonempty frozen artifacts')
    return result


class InvalidArtifactPath(ValueError):
    """The service request was rejected before preparing any artifacts."""


def validate_artifact_path(name):
    from controller import Blocked, relative
    try:
        relative(name)
    except Blocked as exc:
        raise InvalidArtifactPath(f'Invalid service artifact {name!r}. List canonical paths relative to the '
                                  'repository root, even when cwd is a subdirectory. Resubmit the corrected request.') from exc
    if name == '.' or any(p in ('.git', '.gigacode', '.codex') for p in Path(name).parts):
        raise ValueError('Invalid service artifact path')


def validate(spec, work):
    from controller import under
    if not isinstance(spec, dict) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', str(spec.get('id', ''))):
        raise ValueError('Invalid service id')
    argv = spec.get('argv')
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a and '\0' not in a for a in argv):
        raise ValueError('Service argv must be an argument list')
    if not under(work, spec.get('cwd', '.')).is_dir():
        raise ValueError('Service cwd does not exist')
    ports = spec.get('ports')
    if not isinstance(ports, list) or not ports or any(type(p) is not int or not 1024 <= p <= 65535 for p in ports):
        raise ValueError('Service needs explicit unprivileged local ports')
    health = spec.get('health')
    if not isinstance(health, dict):
        raise ValueError('Service needs a health check')
    if 'url' in health:
        url = urlsplit(health['url'])
        if (url.scheme != 'http' or url.hostname not in ('127.0.0.1', 'localhost', '::1')
                or url.port not in ports or url.username or url.password):
            raise ValueError('Health URL must target a declared loopback port')
        if type(health.get('status', 200)) is not int or not 200 <= health.get('status', 200) <= 299:
            raise ValueError('Health check must expect a successful HTTP status')
    elif health != {'tcp': True}:
        raise ValueError('Health check must specify local HTTP or tcp=true')
    artifacts = spec.get('artifacts')
    if not isinstance(artifacts, list) or not artifacts:
        raise ValueError('Declare frozen service artifacts')
    for name in artifacts:
        validate_artifact_path(name)
    if not isinstance(spec.get('reason'), str) or not spec['reason'].strip():
        raise ValueError('Service needs its purpose and data scope')
    fields = ('id', 'cwd', 'argv', 'ports', 'health', 'artifacts', 'reason')
    validated = {k: spec[k] for k in fields}
    if 'postgresql' in spec:
        dependency = spec['postgresql']
        if (not isinstance(dependency, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', dependency)
                or dependency == spec['id']):
            raise ValueError('Invalid PostgreSQL service dependency')
        validated['postgresql'] = dependency
    return validated


def spring_environment(spec, env, database_port):
    """Bind the approved local JDBC connection without modifying project settings."""
    result = dict(env)
    port_args = [arg.split('=', 1)[1] for arg in spec['argv']
                 if arg.startswith(('--server.port=', '-Dserver.port='))]
    if any(port != str(spec['ports'][0]) for port in port_args):
        raise ValueError('Spring launch argument conflicts with the declared listener port')
    result['SERVER_PORT'] = str(spec['ports'][0])
    if database_port is None:
        return result
    config_arg = '--spring.config.additional-location=file:'
    configs = [Path(arg[len(config_arg):]) for arg in spec['argv'] if arg.startswith(config_arg)]
    if len(configs) != 1 or not configs[0].is_absolute() or configs[0].suffix != '.properties':
        raise ValueError('PostgreSQL binding requires one approved absolute Spring properties file')
    if any(arg.startswith(('--spring.datasource.url=', '-Dspring.datasource.url=')) for arg in spec['argv']):
        raise ValueError('PostgreSQL binding conflicts with an explicit JDBC launch argument')
    try:
        with configs[0].open(encoding='utf-8') as stream:
            raw = stream.read(65537)
    except (OSError, UnicodeError):
        raise ValueError('Approved Spring properties could not be read') from None
    urls = re.findall(r'^\s*spring\.datasource\.url\s*[=:]\s*(jdbc:postgresql://[^\s]+)\s*$', raw, re.M)
    if len(raw) > 65536 or len(urls) != 1:
        raise ValueError('PostgreSQL binding requires one concrete local JDBC URL')
    parsed = urlsplit(urls[0][len('jdbc:'):])
    if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or parsed.username or parsed.password or not parsed.path.strip('/'):
        raise ValueError('PostgreSQL binding requires a loopback JDBC URL with a database name')
    if parsed.port is None or parsed.fragment:
        raise ValueError('PostgreSQL binding requires a concrete JDBC host and port')
    host = '[::1]' if parsed.hostname == '::1' else parsed.hostname
    result['SPRING_DATASOURCE_URL'] = 'jdbc:' + urlunsplit(parsed._replace(netloc=f'{host}:{database_port}'))
    return result


class Manager:
    def __init__(self, runner):
        self.runner = runner
        self.lock = threading.RLock()
        self.active = {}

    @property
    def folder(self):
        return self.runner.root / 'managed-services'

    def ready_service(self, name, task=None, ports=None):
        """Return the run's selected, approved, healthy service and verify its listener."""
        from controller import read
        with self.lock:
            identity = self._selection().get(name)
            if not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{64}', identity):
                return None
            path = self.folder / identity / 'service.json'
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError('Service registry must not contain symlinks')
            value = read(path)
            spec = value['spec']
            if (value['status'] != 'ready' or spec['id'] != name
                    or identity != oq.fingerprint({'spec': spec, 'files': value['files']})
                    or (task is not None and task != value['task'])
                    or (ports is not None and ports != spec['ports'])):
                return None
            frozen = Path(value['workspace'])
            if (frozen.is_symlink() or not frozen.resolve().is_relative_to(path.parent.resolve())
                    or manifest(frozen, spec['artifacts']) != value['files']):
                return None
            if not healthy(spec):
                return None
            inventory = inspect_services()
            listeners = {(p['pid'], p.get('started'), port) for p in inventory.get('services', [])
                         for port in p.get('ports', [])}
            owned = {port for p in value.get('listener_identities', []) for port in p['ports']
                     if (p['pid'], p.get('started'), port) in listeners}
            return value if inventory.get('complete') and set(spec['ports']) <= owned else None

    def recovery(self, identity, task, error=None):
        from controller import read
        from prior_context import redact
        with self.lock:
            slot = self.folder / identity
            record = slot / 'service.json'
            if not re.fullmatch(r'[a-f0-9]{64}', identity) or slot.is_symlink() or record.is_symlink():
                raise ValueError('Invalid pending service record')
            value = read(record)
            spec = value['spec']
            if value['task'] != task:
                raise ValueError('Pending service belongs to another task')
            ready = self.ready_service(spec['id'], ports=spec['ports'])
            if ready:
                return {'service': ready['spec']['id'], 'status': 'ready',
                        'health': ready['spec']['health'], 'ports': ready['spec']['ports'],
                        'artifacts_sha256': ready['files'],
                        'instruction': 'Reuse this running service if it serves the required artifacts. Compare the hashes before collecting evidence.'}
            result = {'service': spec['id'], 'status': 'failed', 'health': spec['health'],
                      'reason': redact(str(error or value.get('error', 'unknown')))[0],
                      'readiness': value.get('readiness_probe')}
            log = Path(value.get('log', ''))
            if log.parent.resolve() == slot.resolve() and not log.is_symlink():
                try:
                    with log.open('rb') as stream:
                        stream.seek(max(0, log.stat().st_size - 32768))
                        lines = stream.read(32768).decode('utf-8', 'replace').splitlines()
                    result['launch_evidence'] = redact('\n'.join(
                        line[:800] for line in lines if re.search(
                            r'error|exception|refused|started on port|initialized with port|failed', line, re.I))[-6000:])[0]
                except OSError:
                    pass
            result['instruction'] = ('Investigate this startup failure using the recorded evidence. Preserve completed work. '
                'Reuse a ready controller service when suitable. Request a corrected launch only if needed; '
                'request an operator decision only for an unresolved external prerequisite.')
            return result

    def postgresql_dependency(self, spec):
        if 'postgresql' in spec:
            return spec['postgresql']
        # Older saved stands used these names before service dependencies
        # could be declared.
        if spec['id'] == 'stand-app-8082' and 'stand-postgresql-5434' in self._selection():
            return 'stand-postgresql-5434'
        return None

    def launch_environment(self, value):
        spec = value['spec']
        argv = spec['argv']
        spring = (Path(argv[0]).stem.lower() == 'java' and '-jar' in argv
                  and any(arg.startswith('--spring.') for arg in argv))
        if not spring or len(spec['ports']) != 1:
            if 'postgresql' in spec:
                raise ValueError('PostgreSQL binding requires a Spring Java service with one declared port')
            return self.runner.env
        dependency = self.postgresql_dependency(spec)
        db_port = None
        if dependency:
            database = self.ready_service(dependency, value['task'] if 'postgresql' not in spec else None)
            if (not database or database['spec']['health'] != {'tcp': True}
                    or Path(database['spec']['argv'][0]).stem.lower() != 'postgres'
                    or len(database['spec']['ports']) != 1):
                raise ValueError('Approved PostgreSQL service is not ready: ' + dependency)
            db_port = database['spec']['ports'][0]
        return spring_environment(spec, self.runner.env, db_port)

    def prepare(self, spec, work, task):
        from controller import read, save, under
        spec = validate(spec, Path(work))
        self.runner.audit(Path(work), operations=[spec])

        # NOTE: manifest() will be called AFTER dereferencing symlinks in frozen workspace
        # to avoid rejecting symlinks that build tools create automatically

        identity_temp = oq.fingerprint({'spec': spec, 'artifacts': spec['artifacts']})
        slot = self.folder / identity_temp
        with self.lock:
            frozen = slot / 'work'
            if frozen.exists():
                # An incomplete preparation is never used as a frozen launch.
                frozen = slot / ('work-' + str(time.time_ns()))

            slot.mkdir(parents=True, exist_ok=True)
            clone_snapshot(work, frozen, include_dirty=True)

            # Dereference symlinks in artifacts before freezing
            for name in spec['artifacts']:
                source = Path(work) / name
                # Keep the lexical destination: under() resolves the final link.
                dest = frozen / name
                under(frozen, str(Path(name).parent))

                if not source.exists():
                    raise ValueError(f'Service artifact does not exist in work: {name}')

                # If artifact is a symlink, dereference it
                if source.is_symlink():
                    self.runner.logger.warning('Service artifact is symlink, dereferencing: %s', name)
                    resolved = source.resolve()
                    if not resolved.is_relative_to(Path(work).resolve()):
                        raise ValueError('Service artifact symlink escapes workspace: ' + name)
                    self._check_links(source, Path(work))
                    if not resolved.exists():
                        raise ValueError(f'Service artifact is broken symlink: {name}')

                    # Remove symlink and copy real content
                    if dest.is_symlink():
                        dest.unlink()
                    elif dest.exists():
                        if dest.is_dir():
                            shutil.rmtree(dest)
                        else:
                            dest.unlink()

                    if resolved.is_dir():
                        shutil.copytree(resolved, dest, symlinks=False)
                        self.runner.progress(f'Стенд: разыменован symlink-каталог {name}')
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(resolved, dest, follow_symlinks=True)
                        self.runner.progress(f'Стенд: разыменован symlink-файл {name}')
                    continue

                # Normal copy for non-symlinks
                self._check_links(source, Path(work))
                dest.parent.mkdir(parents=True, exist_ok=True)
                if source.is_dir():
                    if dest.exists():
                        shutil.rmtree(dest)
                    self._check_links(source, Path(work))
                    shutil.copytree(source, dest, symlinks=False)
                else:
                    shutil.copy2(source, dest)

            # NOW calculate manifest from dereferenced frozen workspace
            files = manifest(frozen, spec['artifacts'])
            identity = oq.fingerprint({'spec': spec, 'files': files})
            running = self.ready_service(spec['id'], ports=spec['ports'])
            launch = {k: v for k, v in spec.items() if k != 'reason'}
            if (running and running['files'] == files
                    and {k: v for k, v in running['spec'].items() if k != 'reason'} == launch):
                discard_service_copy(frozen)
                return running

            # Check if identity changed after dereferencing
            if identity != identity_temp:
                # Need to move to correct slot
                correct_slot = self.folder / identity
                if correct_slot.exists():
                    record = correct_slot / 'service.json'
                    if record.exists():
                        value = read(record)
                        if value['identity'] != identity:
                            raise ValueError('Service identity mismatch')
                        discard_service_copy(frozen)
                        return value
                correct_slot.mkdir(parents=True, exist_ok=True)
                target = correct_slot / ('work-' + str(time.time_ns()))
                shutil.move(str(frozen), str(target))
                slot, frozen = correct_slot, target

            record = slot / 'service.json'
            if record.exists():
                value = read(record)
                if value['identity'] != identity:
                    raise ValueError('Service identity mismatch')
                return value

            if manifest(frozen, spec['artifacts']) != files:
                raise ValueError('Artifacts changed while freezing service inputs')
            value = {'identity': identity, 'spec': spec, 'files': files, 'workspace': str(frozen),
                     'status': 'prepared', 'task': task}
            save(record, value)
            return value

    def ensure(self, identity, stop):
        from controller import Interrupted, read, save
        if not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{64}', identity):
            raise ValueError('Invalid service identity')
        with self.lock:
            path = self.folder / identity / 'service.json'
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError('Service registry must not contain symlinks')
            value = read(path)
            spec = value['spec']
            frozen = Path(value['workspace'])
            if (value['identity'] != identity or oq.fingerprint({'spec': spec, 'files': value['files']}) != identity
                    or frozen.is_symlink() or not frozen.resolve().is_relative_to(path.parent.resolve())):
                raise ValueError('Approved service definition or workspace changed')
            validate(spec, frozen)
            if manifest(Path(value['workspace']), spec['artifacts']) != value['files']:
                raise ValueError('Frozen service artifacts changed; submit a new service request')
            if identity in self.active:
                proc = self.active[identity]
                if proc.poll() is not None or not healthy(spec):
                    raise RuntimeError('Managed service lost readiness: ' + spec['id'])
                return value

            if value['status'] == 'ready':
                ready = self.ready_service(spec['id'], ports=spec['ports'])
                if ready and ready['identity'] == identity:
                    return ready

            # Rules cannot alter a frozen workspace or signal processes.
            if hasattr(self.runner, 'rule_integration') and self.runner.rule_integration:
                rule_result = self.runner.rule_integration.apply_before_service_start(
                        task=value.get('task', 'unknown'),
                        workspace=str(frozen),
                        service_spec=spec)
                if rule_result.get('blocked'):
                    raise RuntimeError(f"Service startup blocked by rule: {rule_result.get('block_reason')}")
                if manifest(frozen, spec['artifacts']) != value['files']:
                    raise ValueError('Rule changed frozen service artifacts')

            # A persisted PID/port/cwd is not authority to terminate a process.
            occupied_ports = [p for p in spec['ports'] if port_open(p)]
            if occupied_ports:
                raise RuntimeError('Service port is occupied; existing listener preserved: ' + str(occupied_ports))

            if stop.is_set():
                raise Interrupted('Managed service startup cancelled')
            log = path.parent / ('launch-' + str(time.time_ns()) + '.log')
            env = self.launch_environment(value)
            value.update(status='starting', log=str(log))
            save(path, value)
            self.runner.progress('Стенд: запускаю ' + spec['id'] + '; проверяю готовность; журнал: ' + str(log))
            with log.open('wb') as output:
                proc = launch_process(spec['argv'], cwd=Path(value['workspace']) / spec['cwd'],
                    env=env, stdin=-3, stdout=output, stderr=-2)
            self.active[identity] = proc
            value.update(pid=proc.pid, status='starting')
            save(path, value)
            timeout = self.runner.cfg.get('service_startup_timeout', 120)
            if not isinstance(timeout, (int, float)) or not 0 < timeout <= 120:
                raise ValueError('service_startup_timeout must be in (0, 120] seconds')
            deadline = time.monotonic() + timeout
            probe = {'reason': 'health-not-ready', 'probes': 0}
            while not stop.is_set() and proc.poll() is None and time.monotonic() < deadline:
                probe.update(probes=probe['probes']+1, observed_at=time.time())
                if healthy(spec):
                    inventory = inspect_services()
                    members = set(process_scope_pids(proc.pid) or [proc.pid])
                    if os.name != 'nt' and proc.poll() is None:
                        # The owned session may contain a registration helper,
                        # npm launcher and the actual listener at distinct PIDs.
                        members.update(p['pid'] for p in inventory.get('processes', [])
                                       if p.get('pgid') == proc.pid)
                    listeners = [p for p in inventory.get('services', []) if p['pid'] in members]
                    owned_ports = {port for p in listeners for port in p.get('ports', [])}
                    probe.update(health_ok=True, inventory_complete=inventory.get('complete'),
                                 limitations=inventory.get('limitations', []), members=sorted(members),
                                 listeners=[{k: p.get(k) for k in ('pid', 'pgid', 'ports', 'started')}
                                            for p in inventory.get('services', [])],
                                 missing_owned_ports=sorted(set(spec['ports'])-owned_ports),
                                 inventory_elapsed_seconds=inventory.get('collection_elapsed_seconds'),
                                 query_diagnostics=inventory.get('query_diagnostics', []))
                    if not inventory.get('complete') or not set(spec['ports']) <= owned_ports:
                        probe['reason'] = ('inventory-incomplete' if not inventory.get('complete')
                                           else 'listener-ownership-unconfirmed')
                        value['readiness_probe'] = probe
                        save(path, value)
                        stop.wait(.25)
                        continue
                    value['listener_identities'] = [{'pid': p['pid'], 'started': p.get('started'),
                                                    'ports': p['ports']} for p in listeners]
                    probe['reason'] = 'ready'
                    value.update(status='ready', ready_at=time.time(), readiness_probe=probe)
                    value.pop('error', None)
                    save(path, value)
                    selected = self._selection()
                    selected[spec['id']] = identity
                    save(self.folder / 'selected.json', selected)
                    self.runner.progress('Стенд: ' + spec['id'] + ' готов; ' +
                        str(spec['health'].get('url', spec['ports'])) + '; журнал: ' + str(log))
                    return value
                probe.update(health_ok=False, reason='health-not-ready')
                stop.wait(.25)
            reason = ('cancelled' if stop.is_set() else 'process-exited' if proc.poll() is not None
                      else probe['reason'])
            probe.update(returncode=proc.poll(), observed_at=time.time(), reason=reason)
            value.update(status='failed', error=reason, readiness_probe=probe)
            save(path, value)
            if proc.poll() is None:
                stop_process_scope(proc)
            proc.wait(timeout=10)
            self.active.pop(identity, None)
            raise RuntimeError('Service did not become ready (' + reason + '); inspect ' + str(log)
                               + '; readiness: ' + json.dumps(probe, ensure_ascii=False))

    def context(self):
        from controller import read
        with self.lock:
            result = []
            for identity, proc in self.active.items():
                value = read(self.folder / identity / 'service.json')
                if proc.poll() is None and value['status'] == 'ready':
                    result.append({'id': value['spec']['id'], 'health': value['spec']['health'],
                                   'ports': value['spec']['ports'], 'artifacts_sha256': value['files'],
                                   'log': value['log']})
            return result

    @staticmethod
    def _check_links(source, root):
        """Never copy external/broken/cyclic links into an approved snapshot."""
        from artifact_snapshot import check_tree
        check_tree(source, root)

    def _selection(self):
        from controller import read
        path = self.folder / 'selected.json'
        if path.is_symlink():
            raise ValueError('Service selection must not be a symlink')
        return read(path) if path.exists() else {}

    def _selected_records(self, include_released=False):
        from controller import read, save
        selected = self._selection()
        groups = {}
        for path in sorted(self.folder.glob('*/service.json')):
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError('Service registry must not contain symlinks')
            value = read(path)
            groups.setdefault(value['spec']['id'], []).append(value)
        result = []
        for name, values in groups.items():
            if name in selected:
                matches = [v for v in values if v['identity'] == selected[name]]
                if len(matches) != 1:
                    raise ValueError('Selected service version is missing: ' + name)
                value = matches[0]
            else:
                candidates = [v for v in values if v['status'] in ('ready', 'stopped', 'starting')]
                if not candidates:
                    continue
                # Older runs may lack a selection. Prefer the last version
                # that passed readiness, with a stable fallback for older records.
                value = max(candidates, key=lambda v: (
                    bool(v.get('ready_at')), v.get('ready_at', 0),
                    v.get('stopped_at', 0), v['identity']))
                selected[name] = value['identity']
            if value['status'] in ('ready', 'stopped', 'starting') or (include_released and value['status'] == 'released'):
                result.append(value)
        save(self.folder / 'selected.json', selected)
        self._require_distinct_ports(result)
        return result

    @staticmethod
    def _require_distinct_ports(records):
        ports = set()
        for value in records:
            for port in value['spec']['ports']:
                if port in ports:
                    raise ValueError('Selected services conflict on port ' + str(port))
                ports.add(port)

    def restart(self, name, stop):
        from controller import read, save
        with self.lock:
            matches = [v for v in self._selected_records(include_released=True) if v['spec']['id'] == name]
            if len(matches) != 1:
                raise ValueError('Restart requires one previously selected service')
            value = matches[0]
            path = self.folder / value['identity'] / 'service.json'
            identity = value['identity']
            if identity in self.active:
                proc = self.active[identity]
                if proc.poll() is None:
                    stop_process_scope(proc)
                proc.wait(timeout=10)
                self.active.pop(identity)
                value.update(status='stopped', stopped_at=time.time())
                save(path, value)
            return self.ensure(identity, stop)

    def release(self, name):
        """Explicitly release our service before a replacement launch."""
        from controller import read, save
        with self.lock:
            matches = [(identity, proc) for identity, proc in self.active.items()
                       if read(self.folder / identity / 'service.json')['spec']['id'] == name]
            if len(matches) != 1:
                raise ValueError('Stop requires one service owned by this controller')
            identity, proc = matches[0]
            if proc.poll() is None:
                stop_process_scope(proc)
            proc.wait(timeout=10)
            path = self.folder / identity / 'service.json'
            value = read(path)
            value.update(status='released', stopped_at=time.time())
            save(path, value)
            del self.active[identity]
            self.runner.progress('Стенд: ' + name + ' остановлен; файлы и журнал сохранены')
            return value

    def restore(self, stop, *, preview=()):
        from controller import read
        import service_handoff
        if not self.folder.exists():
            return
        inventory = None
        records = self._selected_records()
        if preview:
            chosen = {value['spec']['id']: value for value in records}
            for identity in preview:
                if not re.fullmatch(r'[a-f0-9]{64}', identity):
                    raise ValueError('Invalid saved preview service')
                path = self.folder / identity / 'service.json'
                if path.is_symlink() or path.parent.is_symlink():
                    raise ValueError('Service registry must not contain symlinks')
                value = read(path)
                chosen[value['spec']['id']] = value
            records = list(chosen.values())
            self._require_distinct_ports(records)
        # PostgreSQL has no service dependencies, so restore its listener first.
        for value in sorted(records, key=lambda item: self.postgresql_dependency(item['spec']) is not None):
            path = self.folder / value['identity'] / 'service.json'
            if value['status'] in ('ready', 'stopped', 'starting') or value['identity'] in preview:
                if value.get('pid') and value['status'] in ('ready', 'starting'):
                    inventory = inventory if inventory is not None else inspect_services()
                    listener = next((item for item in inventory.get('services', [])
                                     if item.get('pid') == value['pid']), None)
                    if inventory.get('complete') and listener and service_handoff.accepted(self.runner, listener):
                        frozen = Path(value['workspace'])
                        if (value['identity'] != path.parent.name
                                or oq.fingerprint({'spec': value['spec'], 'files': value['files']}) != value['identity']
                                or frozen.is_symlink() or not frozen.resolve().is_relative_to(path.parent.resolve())):
                            raise ValueError('Approved service definition or workspace changed')
                        validate(value['spec'], frozen)
                        if manifest(frozen, value['spec']['artifacts']) != value['files']:
                            raise ValueError('Frozen service artifacts changed; preserved process cannot be reused')
                        # A restored observation is not a process handle. Keep
                        # it externally owned, including during close/restart.
                        continue
                self.ensure(value['identity'], stop)

    def close(self):
        from controller import read, save
        with self.lock:
            for identity, proc in list(self.active.items()):
                # Only process handles launched by this controller may be stopped.
                if proc.poll() is None:
                    stop_process_scope(proc)
                proc.wait(timeout=10)
                path = self.folder / identity / 'service.json'
                value = read(path)
                value.update(status='stopped', stopped_at=time.time())
                save(path, value)
                del self.active[identity]
