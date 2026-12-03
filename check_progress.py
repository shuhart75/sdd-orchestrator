"""Durable per-check receipts; reuse is opt-in and never applies to live checks.

Legacy plans keep executing their checks. A resume-safe check explicitly declares
all additional (including ignored/generated) inputs; the complete Git workspace,
environment, executable and declared inputs must still match. Unknown outcomes
are diagnostics, never success. Journals live outside the product workspace.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import time

_publisher = ContextVar('check_progress_publisher', default=None)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@contextmanager
def publishing(value, persist):
    token = _publisher.set((value, persist))
    try:
        yield
    finally:
        _publisher.reset(token)


def file_identity(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('Check resume input must not be a symlink: ' + str(path))
    if path.is_file():
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        return {'sha256': digest.hexdigest(), 'mode': path.stat().st_mode & 0o777}
    if path.is_dir():
        return {p.name: file_identity(p) for p in sorted(path.iterdir())}
    if not path.exists():
        return {'missing': True}
    raise ValueError('Check resume input is not an ordinary file: ' + str(path))


class Journal:
    def __init__(self, runner, work, checks, name):
        from controller import read, save
        self.runner, self.work, self.checks = runner, Path(work).resolve(), checks
        self.path = runner.root/'check-progress'/(fingerprint([str(self.work), name]) + '.json')
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError('Unsafe check progress path')
        previous = read(self.path) if self.path.is_file() else {}
        if previous and (previous.get('schema') != 1 or not isinstance(previous.get('steps'), list)
                         or not isinstance(previous.get('receipts', {}), dict)
                         or previous.get('workspace') != str(self.work) or previous.get('name') != name):
            raise ValueError('Malformed check progress journal')
        same_checks = previous.get('checks_sha256') == fingerprint(checks)
        steps = copy.deepcopy(previous.get('steps', [])) if same_checks else []
        for step in steps:
            if step.get('status') in ('running', 'awaiting-validation'):
                step['status'] = 'unknown'
                step['reuse_reason'] = 'previous controller stopped before validating this step'
        self.value = {'schema': 1, 'workspace': str(self.work), 'name': name,
                      'checks_sha256': fingerprint(checks), 'steps': steps, 'started_at': time.time(),
                      'receipts': previous.get('receipts', {}) if same_checks else {}}
        # Retain receipts across retries, without recursively embedding old batches.
        if previous:
            archive = self.path.with_name(self.path.stem + '-' + str(time.time_ns()) + '.json')
            save(archive, previous)
        self.write()

    def write(self):
        from controller import save
        self.value['updated_at'] = time.time()
        save(self.path, self.value)
        publisher = _publisher.get()
        if publisher:
            value, persist = publisher
            value['check_progress'] = {k: v for k, v in self.value.items() if k != 'receipts'}
            value['check_progress']['journal'] = str(self.path)
            persist()

    def binding(self, check):
        from controller import git_controls
        from workspace import snapshot, _safe_path
        if check.get('resume_safe') is not True:
            return None
        executable = check['argv'][0]
        cwd = self.work/check.get('cwd', '.')
        command = (cwd/executable if '/' in executable or '\\' in executable
                   else shutil.which(executable, path=self.runner.env.get('PATH', os.defpath)))
        if not command:
            return None
        # Resolve the executable (common python/node installations use symlinks).
        inputs = {p: file_identity(_safe_path(self.work, p)) for p in check['resume_inputs']}
        return fingerprint({'workspace': str(self.work), 'snapshot': snapshot(self.work, normalize_settings=True),
                            'git_controls': git_controls(self.work),
                            'environment': self.runner.env, 'command': file_identity(Path(command).resolve()),
                            'inputs': inputs, 'check': check})

    def begin(self, index, check, workspace_sha256=None):
        from controller import digest
        binding = self.binding(check)
        key = fingerprint([self.value['checks_sha256'], index, check])
        old = self.value['receipts'].get(key, {})
        report = old.get('report') or {}
        reusable = (binding is not None and old.get('binding') == binding
                    and old.get('check') == check and old.get('status') == 'completed'
                    and report.get('ok') is True and report.get('returncode') == 0
                    and not report.get('timed_out') and old.get('log_sha256'))
        log = Path(report.get('log', ''))
        if reusable:
            reusable = (log.is_file() and not log.is_symlink()
                        and log.resolve().is_relative_to((self.runner.root/'logs').resolve())
                        and digest(log) == old['log_sha256'])
        step = {'index': index, 'check': check, 'binding': binding, 'status': 'running',
                'workspace_sha256': workspace_sha256, 'receipt_key': key,
                'started_at': time.time(), 'reuse_reason': 'matching verified inputs' if reusable else
                'reuse not declared' if binding is None else 'inputs changed or no valid successful receipt'}
        # Only the newest outcome for a step may justify reuse. In particular a
        # forced retry/failure must never resurrect an older successful receipt.
        self.value['receipts'].pop(key, None)
        if index < len(self.value['steps']):
            self.value['steps'][index] = step
        else:
            self.value['steps'].append(step)
        self.active = index
        if reusable:
            step.update(status='completed', report=report, log_sha256=old['log_sha256'],
                         reused=True, finished_at=old.get('finished_at'))
            self.value['receipts'][key] = dict(step)
        self.write()
        return dict(report, reused=True) if reusable else None

    def observe(self, report, *, interrupted=False):
        """Keep the command outcome even if a subsequent audit/guard fails."""
        from controller import digest
        step = self.value['steps'][self.active]
        step.update(status='unknown' if interrupted else 'awaiting-validation', report=report,
                    finished_at=time.time(), log_sha256=digest(report['log']), reused=False)
        self.write()

    def finish(self, report, *, interrupted=False):
        self.observe(report, interrupted=interrupted)
        step = self.value['steps'][self.active]
        step['status'] = 'unknown' if interrupted else 'completed' if report.get('ok') else 'failed'
        try:
            current = self.binding(step['check'])
        except (OSError, ValueError):
            current = None
        if step['binding'] is not None and current != step['binding']:
            step['binding'] = None
            step['reuse_reason'] = 'check changed its inputs; result retained, not reusable'
        if step['binding'] is not None and step['status'] == 'completed' and report.get('ok') is True:
            self.value['receipts'][step['receipt_key']] = dict(step)
        self.write()
