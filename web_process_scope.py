"""Durable ownership of web-launched processes; never infer it from ports.

The independent guardian outlives an abruptly killed HTTP process. Instrumented
launches register a gated helper before it may execute user/project commands.
Observed descendants are retained by birth identity, even after reparenting.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import uuid

ENV = 'SDD_WEB_PROCESS_SCOPE'


def inherited_scope(pid, folder):
    """Recover detached POSIX descendants by a private inherited launch token."""
    marker = (ENV + '=' + str(folder)).encode()
    try:
        if sys.platform.startswith('linux'):
            path = Path('/proc', str(pid))
            if path.stat().st_uid != os.getuid():
                return False
            data = (path / 'environ').read_bytes()
        elif sys.platform == 'darwin':
            lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
            mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
            size = ctypes.c_size_t(1024 * 1024)
            buffer = ctypes.create_string_buffer(size.value)
            if lib.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0):
                return False
            data = buffer.raw[:size.value]
        else:
            return False  # Windows descendants are contained by kernel Jobs.
        return marker in data.split(b'\0')
    except (OSError, PermissionError):
        return False


def identity(pid):
    """Kernel birth identity (not PID, command, username or wall-clock guess)."""
    try:
        if sys.platform.startswith('linux'):
            raw = Path('/proc', str(pid), 'stat').read_text()
            fields = raw[raw.rfind(')') + 2:].split()
            if fields[0] == 'Z':
                return None
            return Path('/proc/sys/kernel/random/boot_id').read_text().strip() + ':' + fields[19]
        if sys.platform == 'darwin':
            class Info(ctypes.Structure):
                _fields_ = [('ids', ctypes.c_uint32 * 12), ('comm', ctypes.c_char * 16),
                            ('name', ctypes.c_char * 32), ('more', ctypes.c_uint32 * 6),
                            ('start_sec', ctypes.c_uint64), ('start_usec', ctypes.c_uint64)]
            lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                        ctypes.c_void_p, ctypes.c_int]
            info = Info()
            size = lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
            if size != ctypes.sizeof(info):
                return None
            if info.ids[1] == 5:  # SZOMB
                return None
            return f'{info.start_sec}:{info.start_usec}'
        from windows_inventory import NativeWindows
        api = NativeWindows()
        value = api.describe(pid, api.own_sid())
        from platform_support import process_exists
        if not process_exists(pid):
            return None
        return str(value['started']) if value['same_user'] and value['started'] else None
    except (OSError, ValueError, IndexError):
        return None


def process_tree():
    if os.name == 'nt':
        from windows_inventory import NativeWindows
        return {p['pid']: p['ppid'] for p in NativeWindows().processes()}
    result = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True, timeout=5)
    result.check_returncode()
    return {int(a): int(b) for a, b in (line.split() for line in result.stdout.splitlines())}


def write(path, value):
    from controller import save
    save(path, value)


def register(folder, pid):
    born = identity(pid)
    if not born:
        raise OSError('Cannot establish web process birth identity')
    write(Path(folder) / 'members' / (str(pid) + '.json'), {'pid': pid, 'birth': born})


def members(folder):
    values = []
    for path in (Path(folder) / 'members').glob('*.json'):
        if path.is_symlink():
            raise OSError('Process ownership record cannot be a symlink')
        values.append(json.loads(path.read_text(encoding='utf-8')))
    return values


def live(value):
    return value.get('birth') is not None and identity(value['pid']) == value['birth']


def capture(folder):
    records = {v['pid']: v for v in members(folder) if live(v)}
    owned = set(records)
    parents = process_tree()
    # An immediate double-fork can disappear between ancestry samples. The
    # private scope token survives setsid/reparenting; ports/cwd do not qualify.
    for pid in parents:
        if pid not in owned and inherited_scope(pid, folder):
            try:
                register(folder, pid)
                owned.add(pid)
                records[pid] = {'pid': pid, 'birth': identity(pid)}
            except OSError:
                pass
    changed = True
    while changed:
        changed = False
        for pid, parent in parents.items():
            if parent in owned and pid not in owned:
                if not live(records[parent]):
                    continue
                try:
                    register(folder, pid)
                except OSError:
                    continue  # A short-lived descendant may already have exited.
                owned.add(pid)
                records[pid] = {'pid': pid, 'birth': identity(pid)}
                changed = True
    return owned


def terminate(value, force=False):
    # Never signal a group by a historical PGID: it may have been reused.
    if not live(value):
        return
    pid = value['pid']
    if pid == os.getpid():
        raise OSError('Refusing to terminate scope supervisor')
    if os.name != 'nt':
        if hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'):
            try:
                handle = os.pidfd_open(pid)
            except ProcessLookupError:
                return
            try:
                if live(value):
                    signal.pidfd_send_signal(handle, signal.SIGKILL if force else signal.SIGTERM)
            finally:
                os.close(handle)
            return
        try:
            if not live(value):
                return
            os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass
    else:
        from ctypes import wintypes as w
        from platform_support import _kernel32
        api = _kernel32()
        api.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
        api.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
        handle = api.OpenProcess(0x1001, False, pid)
        if not handle:
            if live(value):
                raise OSError('Cannot open owned process for cleanup')
            return
        try:
            times = [w.FILETIME() for _ in range(4)]
            if not api.GetProcessTimes(handle, *(ctypes.byref(v) for v in times)):
                raise OSError('Cannot verify owned process handle')
            born = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            if born == value['birth'] and not api.TerminateProcess(handle, 1):
                raise OSError('Cannot terminate owned process')
        finally:
            api.CloseHandle(handle)


def cleanup(folder):
    from platform_support import FileLock
    folder = Path(folder)
    deadline = time.monotonic() + 10
    while True:
        lock = FileLock(folder / 'cleanup.lock')
        try:
            lock.__enter__()
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise OSError('Web process cleanup is still in progress')
            time.sleep(.05)
    try:
        return _cleanup(folder)
    finally:
        lock.__exit__(None, None, None)


def _cleanup(folder):
    write(folder / 'closing.json', {'at': time.time()})
    # Repeat discovery during shutdown; a cooperative controller gets time to
    # save state before force escalation. Birth identities are rechecked.
    for force, seconds in ((False, 3), (True, 2)):
        deadline = time.monotonic() + seconds
        while True:
            capture(folder)
            remaining = [v for v in members(folder) if live(v)]
            if not remaining:
                write(folder / 'cleaned.json', {'at': time.time()})
                return
            for value in reversed(remaining):
                terminate(value, force)
            if time.monotonic() >= deadline:
                break
            time.sleep(.2)
    raise OSError('Web process cleanup incomplete; owned processes remain')


def guardian(folder):
    folder = Path(folder)
    owner = json.loads((folder / 'owner.json').read_text())
    write(folder / 'guardian.json', {'pid': os.getpid(), 'birth': identity(os.getpid())})
    try:
        while live(owner) and not (folder / 'closing.json').exists():
            capture(folder)
            time.sleep(.25)
        cleanup(folder)
    except Exception as exc:
        write(folder / 'error.json', {'error': str(exc), 'at': time.time()})
        return 1
    return 0


class Scope:
    def __init__(self, base):
        self.base = Path(base)
        self.base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.closed = False
        self.children = []
        # Only abandoned scopes, never another healthy HTTP instance.
        for folder in self.base.iterdir():
            if not folder.is_dir() or folder.is_symlink() or not (folder / 'owner.json').is_file():
                continue
            owner = json.loads((folder / 'owner.json').read_text())
            if not live(owner) and not (folder / 'cleaned.json').exists():
                cleanup(folder)
        self.folder = self.base / uuid.uuid4().hex
        (self.folder / 'members').mkdir(parents=True, mode=0o700)
        birth = identity(os.getpid())
        if birth is None:
            raise OSError('Cannot establish HTTP process identity; process cleanup unavailable')
        write(self.folder / 'owner.json', {'pid': os.getpid(), 'birth': birth})
        options = {'start_new_session': True} if os.name != 'nt' else {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP}
        self.process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--guardian', str(self.folder)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        deadline = time.monotonic() + 5
        while not (self.folder / 'guardian.json').exists():
            if self.process.poll() is not None or time.monotonic() >= deadline:
                self.close()
                raise OSError('Web process guardian failed to start')
            time.sleep(.02)

    def launch(self, argv, **kwargs):
        from platform_support import launch_process
        with self.lock:
            if self.closed:
                raise OSError('Web process scope is closing')
            if self.process.poll() is not None:
                raise OSError('Web process guardian stopped; restart the web server before launching work')
            env = dict(kwargs.pop('env', os.environ))
            env[ENV] = str(self.folder)
            process = launch_process(argv, env=env, **kwargs)
            self.children.append(process)
            return process

    def close(self):
        with self.lock:
            if self.closed:
                return
            write(self.folder / 'closing.json', {'at': time.time()})
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                pass
            if not (self.folder / 'cleaned.json').exists():
                cleanup(self.folder)
            if os.name == 'nt':
                from platform_support import stop_process_scope
                for child in self.children:
                    stop_process_scope(child)
            for child in self.children:
                child.wait(timeout=5)
            self.closed = True


def gated(folder, argv):
    register(folder, os.getpid())
    if (Path(folder) / 'closing.json').exists():
        return 130
    # A registered helper is a stable ancestor even when the requested program
    # immediately forks, exits or creates another session.
    if os.name != 'nt':
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    child = None
    try:
        child = subprocess.Popen(argv)
        if identity(child.pid):
            register(folder, child.pid)
        return child.wait()
    except KeyboardInterrupt:
        if child and child.poll() is None:
            child.terminate()
        return 130


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--guardian')
    parser.add_argument('--gate')
    parser.add_argument('argv', nargs='?')
    args = parser.parse_args()
    raise SystemExit(guardian(args.guardian) if args.guardian else gated(args.gate, json.loads(args.argv)))
