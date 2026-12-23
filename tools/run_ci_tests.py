"""Run full unittest discovery on one CI host, in isolated Python processes."""

from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import redirect_stderr, redirect_stdout
import multiprocessing
from pathlib import Path
import sys
import tempfile
import unittest


WORKERS = 3


def cases(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from cases(case)
        else:
            yield case


def discover():
    return list(cases(unittest.defaultTestLoader.discover('.')))


def run_part(index, expected, log):
    # Never share mocks, process ownership or temporary directories across interpreters.
    with log.open('w', encoding='utf-8') as output, redirect_stdout(output), redirect_stderr(output):
        tests = discover()[index::WORKERS]
        if [t.id() for t in tests] != expected:
            raise RuntimeError('Test discovery changed between the parent and the worker')
        options = {'durations': 10} if sys.version_info >= (3, 12) else {}
        result = unittest.TextTestRunner(verbosity=2, **options).run(unittest.TestSuite(tests))
        return result.wasSuccessful() and result.testsRun == len(expected)


def main():
    names = [case.id() for case in discover()]
    if not names or len(set(names)) != len(names):
        raise RuntimeError('Empty suite or duplicate unittest identifiers')
    print(f'Discovered {len(names)} tests', flush=True)
    passed = True
    with tempfile.TemporaryDirectory() as tmp, ProcessPoolExecutor(
        max_workers=WORKERS, mp_context=multiprocessing.get_context('spawn')
    ) as pool:
        jobs = {}
        for index in range(min(WORKERS, len(names))):
            part = names[index::WORKERS]
            log = Path(tmp) / f'part-{index + 1}.log'
            print(f'Part {index + 1}: {len(part)} tests', flush=True)
            jobs[pool.submit(run_part, index, part, log)] = log
        for job in as_completed(jobs):
            log = jobs[job]
            if log.is_file():
                print(f'::group::{log.stem}', flush=True)
                print(log.read_text(encoding='utf-8'), end='')
                print('::endgroup::', flush=True)
            if not job.result():
                print(f'Failed or incomplete: {log.stem}', flush=True)
                passed = False
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
