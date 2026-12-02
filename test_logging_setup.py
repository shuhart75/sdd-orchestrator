import logging
from pathlib import Path
import tempfile
import unittest

from logging_setup import setup_logger


class LoggerLifecycleTests(unittest.TestCase):
    def test_parallel_setup_does_not_duplicate_handlers(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as tmp:
            with ThreadPoolExecutor(max_workers=4) as pool:
                loggers = list(pool.map(lambda _: setup_logger('parallel.fixture', Path(tmp)), range(8)))
            self.assertTrue(all(logger is loggers[0] for logger in loggers))
            self.assertEqual(len(loggers[0].handlers), 1)

    def test_runs_do_not_share_files_or_hold_deleted_directory_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first = setup_logger('fixture.module', base/'one')
            second = setup_logger('fixture.module', base/'two')
            self.assertIsNot(first, second)
            first.info('only first')
            second.info('only second')
            self.assertEqual(len(first.handlers), 1)
            self.assertIs(first, setup_logger('fixture.module', base/'one'))
            self.assertNotIn('only second', (base/'one/module.log').read_text())
            self.assertNotIn('only first', (base/'two/module.log').read_text())
            # Windows disallows this if a handler keeps an open stream.
            (base/'one/module.log').unlink()
            (base/'one').rmdir()
        for logger in (first, second):
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
                handler.close()
