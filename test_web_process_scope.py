"""Real process lifecycle regressions; no ports or user processes are targeted."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import web_process_scope as scope


def eventually(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.05)
    return False


class WebProcessScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_normal_shutdown_cleans_worker_detached_descendant_and_preserves_external(self):
        owner = scope.Scope(self.root / 'scopes')
        self.addCleanup(owner.close)
        external = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        self.addCleanup(external.wait, 10)
        self.addCleanup(lambda: external.poll() is None and external.kill())
        pidfile = self.root / 'detached'
        leaf = 'import time;time.sleep(60)'
        program = ('import subprocess,sys,pathlib,time;'
                   f'p=subprocess.Popen([sys.executable,"-c",{leaf!r}],'
                   + ('start_new_session=True);' if os.name != 'nt' else 'creationflags=subprocess.CREATE_NEW_PROCESS_GROUP);')
                   + f'pathlib.Path({str(pidfile)!r}).write_text(str(p.pid));time.sleep(60)')
        worker = owner.launch([sys.executable, '-c', program])
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        self.assertTrue(eventually(pidfile.exists))
        pid = int(pidfile.read_text())
        born = scope.identity(pid)
        self.assertIsNotNone(born)
        owner.close()
        worker.wait(timeout=10)
        self.assertFalse(scope.live({'pid': pid, 'birth': born}))
        self.assertIsNone(external.poll())
        self.assertTrue((owner.folder / 'cleaned.json').exists())

    def test_previous_birth_record_never_kills_reused_pid(self):
        value = {'pid': 12345, 'birth': 'old-birth'}
        with patch.object(scope, 'identity', return_value='new-birth'), patch.object(scope.os, 'kill') as kill:
            scope.terminate(value, force=True)
        kill.assert_not_called()

    def test_native_birth_identity_is_stable_and_differs_between_processes(self):
        current = scope.identity(os.getpid())
        self.assertIsNotNone(current)
        self.assertEqual(current, scope.identity(os.getpid()))
        child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        try:
            self.assertIsNotNone(scope.identity(child.pid))
            self.assertNotEqual(current, scope.identity(child.pid))
        finally:
            child.kill()
            child.wait(timeout=10)

    def test_second_healthy_web_instance_does_not_clean_first(self):
        first = scope.Scope(self.root / 'scopes')
        self.addCleanup(first.close)
        child = first.launch([sys.executable, '-c', 'import time;time.sleep(60)'])
        second = scope.Scope(self.root / 'scopes')
        self.addCleanup(second.close)
        second.close()
        self.assertIsNone(child.poll())
        self.assertFalse((first.folder / 'closing.json').exists())

    def test_restart_reconciles_abandoned_scope_and_preserves_history(self):
        old = self.root / 'scopes/old'
        (old / 'members').mkdir(parents=True)
        scope.write(old / 'owner.json', {'pid': 2147483647, 'birth': 'gone'})
        child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        scope.register(old, child.pid)
        owner = scope.Scope(self.root / 'scopes')
        self.addCleanup(owner.close)
        self.assertTrue(eventually(lambda: child.poll() is not None))
        self.assertTrue((old / 'cleaned.json').exists())
        self.assertTrue((old / 'members' / (str(child.pid) + '.json')).exists())

    def test_http_owner_kill_triggers_independent_cleanup(self):
        ready = self.root / 'ready.json'
        program = ('import json,pathlib,sys,time;from web_process_scope import Scope;'
                   f's=Scope({str(self.root / "scopes")!r});'
                   'p=s.launch([sys.executable,"-c","import time;time.sleep(60)"]);'
                   f'pathlib.Path({str(ready)!r}).write_text(json.dumps({{"folder":str(s.folder),"pid":p.pid}}));'
                   'time.sleep(60)')
        parent = subprocess.Popen([sys.executable, '-c', program])
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        self.assertTrue(eventually(ready.exists))
        value = json.loads(ready.read_text())
        folder = Path(value['folder'])
        self.assertTrue(eventually(lambda: bool(scope.members(folder))))
        identities = scope.members(folder)
        parent.kill()
        parent.wait(timeout=10)
        self.assertTrue(eventually(lambda: (folder / 'cleaned.json').exists()))
        self.assertFalse(any(scope.live(v) for v in identities))

    @unittest.skipUnless(sys.platform.startswith('linux') or sys.platform == 'darwin', 'POSIX double fork')
    def test_immediate_parent_exit_does_not_hide_detached_child(self):
        owner = scope.Scope(self.root / 'scopes')
        self.addCleanup(owner.close)
        pidfile = self.root / 'orphan'
        leaf = f'import pathlib,os,time;pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()));time.sleep(60)'
        program = f'import subprocess,sys;subprocess.Popen([sys.executable,"-c",{leaf!r}],start_new_session=True)'
        worker = owner.launch([sys.executable, '-c', program])
        self.assertTrue(eventually(pidfile.exists))
        worker.wait(timeout=10)
        pid = int(pidfile.read_text())
        value = {'pid': pid, 'birth': scope.identity(pid)}
        self.assertTrue(scope.live(value))
        owner.close()
        self.assertFalse(scope.live(value))
