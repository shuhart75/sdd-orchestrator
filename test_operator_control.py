import threading
import time
from pathlib import Path
import tempfile
import unittest

from controller import read
from platform_support import FileLock
from operator_control import ControllerControl, status, request_stop


def until(predicate, timeout=3):
    end = time.monotonic()+timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError('Condition not reached')


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_request_is_bound_to_exact_instance_and_does_not_signal(self):
        stop = threading.Event()
        with FileLock(self.root/'run.lock'):
            control = ControllerControl(self.root, stop)
            control.start()
            try:
                self.assertTrue(status(self.root)['controllable'])
                with self.assertRaises(ValueError):
                    request_stop(self.root, 'old-instance', 'a'*32)
                self.assertFalse(stop.is_set())
                request_stop(self.root, control.instance, 'b'*32)
                until(stop.is_set)
                until(lambda: (self.root/'controller-stop-receipt.json').exists())
                self.assertTrue(read(self.root/'controller-stop-receipt.json')['accepted'])
            finally:
                control.close()
        self.assertFalse(status(self.root)['active'])
        other = ControllerControl(self.root, threading.Event())
        with FileLock(self.root/'run.lock'):
            other.start()
            try:
                time.sleep(.3)
                self.assertFalse(other.stop.is_set())
            finally:
                other.close()
