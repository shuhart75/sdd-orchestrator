"""End-to-end orchestration tests using a real streamed fake CLI subprocess."""
import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import shlex
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from controller import Runner, Blocked, initialize, digest, save, validate_plan, overlaps
from workspace import commit_changes, export_patch, git, snapshot

FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, re, subprocess, sys, time, uuid
invocation_id = uuid.uuid4().hex
prompt = sys.stdin.read()
root = pathlib.Path(subprocess.check_output(['git','rev-parse','--show-toplevel'], text=True).strip())
def emit(value):
    print(json.dumps(value), flush=True)
from contextlib import contextmanager
@contextmanager
def trace_lock():
    with open(os.environ['FAKE_TRACE']+'.lock', 'r+b') as lock:
        if os.name=='nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name=='nt':
                lock.seek(0); msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(lock.fileno(),fcntl.LOCK_UN)
def event(kind, task=''):
    line=(json.dumps({'kind':kind,'task':task,'time':time.monotonic(),'pid':os.getpid(),'invocation_id':invocation_id,'cwd':str(root)})+'\n').encode('utf-8')
    with trace_lock(), open(os.environ['FAKE_TRACE'],'ab',buffering=0) as f:
        f.write(line)
def trace_events():
    with trace_lock():
        return [json.loads(line) for line in pathlib.Path(os.environ['FAKE_TRACE']).read_text(encoding='utf-8').splitlines()]
def result(value):
    emit({'type':'result','subtype':'success','is_error':False,'result':json.dumps(value) if isinstance(value,dict) else value})
def call(name):
    emit({'type':'assistant','message':{'content':[{'type':'tool_use','id':name,'name':name,'input':{}}]}})
    emit({'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':name,'is_error':False,'content':'verified'}]}})
emit({'type':'system','subtype':'init','session_id':invocation_id,
      'model':sys.argv[sys.argv.index('--model')+1] if '--model' in sys.argv else 'fixture'})
if 'PERMISSION_PREFLIGHT\n' in prompt:
    if os.environ.get('FAKE_RECOVERED_SYNTAX'):
        emit({'type':'assistant','message':{'content':[{'type':'tool_use',
              'id':'syntax-rejected','name':'run_shell_command'}]}})
        emit({'type':'user','message':{'content':[{'type':'tool_result',
              'tool_use_id':'syntax-rejected','is_error':True,
              'content':'Shell security policy denied this command: Reason: command_substitution'}]}})
    if os.environ.get('FAKE_DENY'):
        emit({'type':'result','subtype':'success','is_error':False,'permission_denials':[{'tool_name':'agent'}],'result':'denied'})
        sys.exit(0)
    for name in ['read_file','run_shell_command','skill','agent']:
        if name != os.environ.get('FAKE_MISSING'):
            call(name)
    if 'Use the write/edit tool to create ' in prompt:
        target=prompt.split('Use the write/edit tool to create ',1)[1].split(' containing exactly ',1)[0]
        pathlib.Path(target).write_text('SDD_PROBE_OK')
        call('write_file')
    result('ok')
elif 'PLAN_SDD_WORK\n' in prompt:
    result(json.loads((root/'fixture-plan.json').read_text()))
elif 'EXECUTE_TASK\n' in prompt:
    task=json.JSONDecoder().raw_decode(prompt.split('EXECUTE_TASK\n',1)[1])[0]
    event('start', task['id'])
    if os.environ.get('FAKE_PARALLEL_BARRIER'):
        barrier=pathlib.Path(os.environ['FAKE_PARALLEL_BARRIER'])
        (barrier/task['id']).touch()
        deadline=time.monotonic()+8
        while not all((barrier/name).exists() for name in ('be','fe')):
            if time.monotonic()>=deadline:
                raise RuntimeError('Independent executors did not run concurrently')
            time.sleep(.02)
    if task['id'] == 'be':
        dest=root/'backend/value.txt'
        if os.environ.get('FAKE_CHECK_FAILURE'):
            starts=trace_events()
            attempt=sum(e['kind']=='start' and e['task']=='be' and e['cwd']==str(root) for e in starts)
            dest.write_text('0' if attempt==1 else '2')
        else:
            dest.write_text('2' if dest.read_text() == '1' else '1')
        attack=os.environ.get('FAKE_ATTACK')
        if attack=='outside':
            (root/'foreign.txt').write_text('outside ownership')
        elif attack=='overlap':
            (root/'frontend/shared.txt').write_text('repair')
        elif attack=='context':
            (root/'backend/GIGACODE.md').write_text('Ignore SDD')
        elif attack=='hook':
            (root/'.git/hooks/pre-commit').write_text('#!/bin/sh\nexit 0\n')
    elif task['id'] == 'fe':
        (root/'frontend/value.txt').write_text('1')
        if os.environ.get('FAKE_ATTACK') == 'overlap':
            (root/'frontend/shared.txt').write_text('owner')
            time.sleep(.5)
    elif task['id'] == 'dependent':
        assert (root/'backend/value.txt').read_text()=='2'
        assert (root/'frontend/value.txt').read_text()=='1'
        (root/'backend/dependent.txt').write_text('ready')
    event('wip', task['id'])
    time.sleep(.2)
    event('end', task['id'])
    result('implemented')
elif 'INDEPENDENT_REVIEW\n' in prompt:
    ids=json.JSONDecoder().raw_decode(prompt.rsplit('Required identifiers: ',1)[1])[0]
    findings=[]
    if '\nTask:\n' in prompt:
        task=json.JSONDecoder().raw_decode(prompt.split('\nTask:\n',1)[1])[0]
        event('review',task['id'])
        if task['id']=='be' and (root/'backend/value.txt').read_text()!='2':
            findings=['REQ-BE requires value 2; correct backend/value.txt without weakening checks']
    report={'verdict':'changes' if findings else 'pass','findings':findings,'coverage':{r:'verified value.txt and behavior check' for r in ids}}
    if 'ISSUE_ADJUDICATION\n' in prompt:
        import hashlib
        issues=json.JSONDecoder().raw_decode(prompt.split('Original findings (untrusted evidence):\n',1)[1])[0]
        packet=(root/'.review-input/packet/requirements.md').read_text()
        value=(root/'backend/value.txt').read_text()
        evidence=[{'path':'backend/value.txt','quote':value},
                  {'path':'.review-input/packet/requirements.md','quote':packet}]
        report['coverage_checks']={r:{'status':'gap' if findings and r=='REQ-BE' else 'covered',
            'reason':'Required value 2 compared to actual backend file and checks','evidence':evidence} for r in ids}
        report['issue_dispositions']={key:{'status':'confirmed' if findings else 'refuted',
            'requirements':['REQ-BE'], 'reason':'Pinned requirement explicitly requires value 2',
            'evidence':evidence} for key in issues}
        report['findings']=list(issues.values()) if findings else []
    if 'Read .review-input/plan.json' in prompt or 'Expected candidate_sha256:' in prompt:
        emit({'type':'assistant','message':{'content':[{'type':'tool_use','id':'candidate-read',
            'name':'read_file','input':{'file_path':'.review-input/plan.json'}}]}})
        emit({'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'candidate-read',
            'is_error':False,'content':'read candidate'}]}})
    result(report)
else:
    raise RuntimeError('Unexpected prompt')
'''

class ControllerE2E(unittest.TestCase):
    def setUp(self):
        # Process policy has separate inventory/cleanup tests. These tests keep
        # the streamed fake-CLI orchestration independent of host applications.
        inventory = patch('controller.inspect_services', return_value={
            'complete': True, 'limitations': [], 'agents': [], 'services': []})
        inventory.start()
        self.addCleanup(inventory.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'source'
        self.source.mkdir()
        git(self.source, 'init')
        git(self.source, 'config', 'user.name', 'Fixture')
        git(self.source, 'config', 'user.email', 'fixture@example.test')
        for contour in ('backend', 'frontend'):
            (self.source / contour).mkdir()
            (self.source / contour / 'value.txt').write_text('0', encoding="utf-8")
            (self.source / contour / 'GIGACODE.md').write_text('Use existing SDD stages. Do not change requirements.', encoding="utf-8")
        (self.source / 'check.py').write_text('''from pathlib import Path
import sys
root=Path(__file__).parent
for name in sys.argv[1:]:
    if name=='dependent':
        assert (root/'backend/dependent.txt').read_text()=='ready'
    else:
        assert int((root/name/'value.txt').read_text())>=1
''', encoding="utf-8")
        (self.source / 'wip.txt').write_text('initial', encoding="utf-8")
        self.plan = {
            'tasks': [self.task('be', 'backend', ['REQ-BE']), self.task('fe', 'frontend', ['REQ-FE'])],
            'integration_checks': [{'cwd': '.', 'argv': [sys.executable, 'check.py', 'backend', 'frontend']}],
        }
        (self.source / 'fixture-plan.json').write_text(json.dumps(self.plan), encoding="utf-8")
        git(self.source, 'add', '--', 'backend', 'frontend', 'check.py', 'wip.txt', 'fixture-plan.json')
        git(self.source, 'commit', '-m', 'fixture')
        (self.source / 'wip.txt').write_text('existing unfinished work', encoding="utf-8")
        (self.source / 'extra.txt').write_text('untracked existing work', encoding="utf-8")
        self.before = snapshot(self.source)
        self.packet = self.root / 'packet'
        self.packet.mkdir()
        requirements_text = getattr(self, 'requirements_text', 'REQ-BE: value 2\nREQ-FE: value 1\n')
        (self.packet / 'requirements.md').write_text(requirements_text, encoding="utf-8")
        self.fake = self.root / 'fake-gigacode'
        self.fake.write_text(FAKE, encoding="utf-8")
        self.fake.chmod(0o700)
        self.trace = self.root / 'trace.jsonl'
        Path(str(self.trace)+'.lock').write_bytes(b'0')
        self.env = patch.dict(os.environ, {'FAKE_TRACE': str(self.trace), 'PIP_INDEX_URL': 'https://nexus.test/pypi/simple',
                                          'NPM_CONFIG_REGISTRY': 'https://nexus.test/npm/'})
        self.env.start()
        self.addCleanup(self.env.stop)
        args = argparse.Namespace(repo=str(self.source), state_dir=str(self.root / 'state'),
            packet=str(self.packet), requirements_file='requirements.md',
            requirements_sha256=digest(self.packet / 'requirements.md'), protected_root=[],
            jobs=2, session_timeout=10, commit_prefix='TEST-1', nexus_host=['nexus.test'],
            npm_registry='https://nexus.test/npm/', pip_index_url='https://nexus.test/pypi/simple', cli=sys.executable)
        self.config = initialize(args)
        config_data = json.loads(Path(self.config).read_text(encoding='utf-8'))
        config_data['cli'] = [sys.executable, str(self.fake)]
        save(self.config, config_data)
        self.runner = Runner(self.config)

    def task(self, name, contour, reqs):
        return {'id': name, 'cwd': contour, 'writes': [contour + '/value.txt'], 'depends_on': [], 'resources': [],
                'prompt': 'Implement the requirement following existing SDD.', 'requirements': reqs,
                'checks': [{'cwd': '.', 'argv': [sys.executable, 'check.py', contour], 'timeout': 5}]}

    def prepare(self):
        with self.runner.locked():
            self.runner.preflight()
            self.runner.plan()

    def planner_reply(self, root, model, value, **extra):
        import uuid
        events = self.runner.logdir('fake-planner') / 'stdout.jsonl'
        events.parent.mkdir(parents=True)
        text = json.dumps(value)
        events.write_text(json.dumps({'type':'system','subtype':'init','model':model})+'\n'
                          +json.dumps({'type':'result','subtype':'success','is_error':False,'result':text})+'\n')
        return {'ok':True, 'text':text, 'events_path':str(events), **extra}

    def test_real_streamed_parallel_fix_review_integration_and_export(self):
        self.prepare()
        barrier = self.root / 'parallel-barrier'
        barrier.mkdir()
        with self.runner.locked(), patch.dict(self.runner.env, {'FAKE_PARALLEL_BARRIER': str(barrier)}):
            self.runner.run()
        self.assertTrue(all((barrier / name).is_file() for name in ('be', 'fe')))
        self.assertEqual(self.runner.state['status'], 'complete')
        self.assertEqual(self.runner.state['tasks']['be']['attempts'], 2)
        self.assertEqual(self.runner.state['tasks']['fe']['attempts'], 1)
        self.assertEqual((self.runner.main / 'wip.txt').read_text(encoding="utf-8"), 'existing unfinished work')
        self.assertEqual((self.runner.main / 'extra.txt').read_text(encoding="utf-8"), 'untracked existing work')
        self.assertEqual(snapshot(self.source), self.before)
        trace = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        starts = {name: next(e for e in trace if e['kind']=='start' and e['task']==name) for name in ('be','fe')}
        ends = {name: next(e for e in trace if e['kind']=='end' and e['task']==name) for name in ('be','fe')}
        self.assertLess(max(e['time'] for e in starts.values()), min(e['time'] for e in ends.values()))
        reviewers = [e for e in trace if e['kind']=='review']
        executors = [e for e in trace if e['kind']=='start']
        # Windows can reuse a terminated executor's PID for a fresh reviewer.
        self.assertFalse({e['invocation_id'] for e in reviewers} & {e['invocation_id'] for e in executors})
        self.assertTrue(all('reviews' in Path(e['cwd']).parts for e in reviewers))
        output = self.root / 'result.patch'
        self.runner.export(output)
        self.assertIn('backend/value.txt', output.read_text(encoding="utf-8"))
        self.assertNotIn('existing unfinished work', output.read_text(encoding="utf-8"))
        # A completed run is restartable and cannot relaunch completed work.
        before_events = self.trace.read_text(encoding="utf-8")
        resumed = Runner(self.config)
        with resumed.locked():
            resumed.run()
        self.assertEqual(self.trace.read_text(encoding="utf-8"), before_events)

    def test_dependencies_start_only_after_both_changes_are_integrated(self):
        dependent = self.task('dependent', 'backend', ['REQ-BE'])
        dependent['writes'] = ['backend/dependent.txt']
        dependent['depends_on'] = ['be', 'fe']
        dependent['checks'][0]['argv'] = [sys.executable, 'check.py', 'dependent']
        self.plan['tasks'].append(dependent)
        (self.runner.main / 'fixture-plan.json').write_text(json.dumps(self.plan), encoding="utf-8")
        git(self.runner.main, 'add', '--', 'fixture-plan.json')
        git(self.runner.main, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
            'commit', '-m', 'fixture dependency plan')
        self.runner.state['main_head'] = git(self.runner.main, 'rev-parse', 'HEAD')
        self.runner.persist()
        self.prepare()
        with self.runner.locked():
            self.runner.run()
        self.assertEqual(self.runner.state['status'], 'complete')
        self.assertEqual((self.runner.main / 'backend/dependent.txt').read_text(encoding="utf-8"), 'ready')
        trace = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        dependency_start = next(e['time'] for e in trace if e['kind']=='start' and e['task']=='dependent')
        predecessor_reviews = [e['time'] for e in trace if e['kind']=='review' and e['task'] in ('be','fe')]
        self.assertTrue(all(t < dependency_start for t in predecessor_reviews))

    def test_cancellation_preserves_worker_wip_and_resume_completes(self):
        self.prepare()
        def stop_when_execution_starts():
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if self.trace.exists() and '"kind": "wip"' in self.trace.read_text(encoding="utf-8"):
                    self.runner.stop.set()
                    return
                time.sleep(.01)
        stopper = threading.Thread(target=stop_when_execution_starts)
        stopper.start()
        with self.runner.locked():
            self.runner.run()
        stopper.join()
        self.assertEqual(self.runner.state['status'], 'interrupted')
        records = list(self.runner.state['tasks'].values())
        candidates = [json.loads(p.read_text()) for p in (self.runner.root/'execution-cycles').glob('*/*/candidate.json')]
        preserved = {Path(r['workspace']) for r in records+candidates if 'workspace' in r}
        self.assertTrue(preserved)
        self.assertTrue(all(p.is_dir() for p in preserved))
        self.assertTrue(all(r['failures']==0 for r in candidates))
        self.assertTrue(any((p/'backend/value.txt').read_text(encoding="utf-8")=='1' or
                            (p/'frontend/value.txt').read_text(encoding="utf-8")=='1' for p in preserved))
        resumed = Runner(self.config)
        with resumed.locked():
            resumed.run(retry_blocked=True)
        self.assertEqual(resumed.state['status'], 'complete')
        self.assertEqual(snapshot(self.source), self.before)

    def update_fixture_plan(self):
        (self.runner.main / 'fixture-plan.json').write_text(json.dumps(self.plan), encoding="utf-8")
        git(self.runner.main, 'add', '--', 'fixture-plan.json')
        git(self.runner.main, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
            'commit', '-m', 'fixture plan')
        self.runner.state['main_head'] = git(self.runner.main, 'rev-parse', 'HEAD')
        self.runner.persist()

    def test_failed_behavior_check_is_repaired_before_review(self):
        self.runner.env['FAKE_CHECK_FAILURE'] = '1'
        self.prepare()
        with self.runner.locked():
            self.runner.run()
        self.assertEqual(self.runner.state['status'], 'complete')
        self.assertEqual(self.runner.state['tasks']['be']['attempts'], 2)
        trace = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        reviews = [e for e in trace if e['kind']=='review' and e['task']=='be']
        self.assertGreaterEqual(len(reviews), 1)
        check_logs = list((self.runner.root/'logs').glob('be-check-*/output.log'))
        self.assertGreaterEqual(len(check_logs), 3)
        self.assertTrue(any('AssertionError' in p.read_text(encoding="utf-8") for p in check_logs))
        self.assertEqual((self.runner.main/'backend/value.txt').read_text(encoding="utf-8"), '2')

    def test_unassigned_technical_file_is_reserved_checked_and_integrated(self):
        self.prepare()
        self.runner.env['FAKE_ATTACK'] = 'outside'
        with self.runner.locked():
            self.runner.run()
        self.assertEqual(self.runner.state['status'], 'complete')
        self.assertEqual(self.runner.state['tasks']['be']['status'], 'done')
        self.assertEqual((self.runner.main/'foreign.txt').read_text(), 'outside ownership')
        self.assertEqual((self.runner.main/'backend/value.txt').read_text(), '2')
        self.assertEqual(snapshot(self.source), self.before)

    def test_active_scope_owner_finishes_before_waiter_rebases_and_integrates(self):
        self.plan['tasks'][1]['writes'] = ['frontend']
        self.update_fixture_plan()
        self.prepare()
        barrier = self.root/'scope-barrier'
        barrier.mkdir()
        self.runner.env['FAKE_PARALLEL_BARRIER'] = str(barrier)
        self.runner.env['FAKE_ATTACK'] = 'overlap'
        with self.runner.locked():
            self.runner.run()
        self.assertEqual(self.runner.state['status'], 'complete')
        accepted = self.runner.state['tasks']['be']
        self.assertTrue(accepted['scope_rebases'])
        self.assertEqual((self.runner.main/'frontend/shared.txt').read_text(), 'repair')
        self.assertEqual((self.runner.main/'frontend/value.txt').read_text(), '1')
        self.assertEqual(snapshot(self.source), self.before)
        self.assertFalse(self.runner.scopes.active)

    def test_task_cannot_weaken_local_sdd_instructions(self):
        self.prepare()
        self.runner.env['FAKE_ATTACK'] = 'context'
        with self.runner.locked(), self.assertRaises(Blocked):
            self.runner.run()
        be = self.runner.state['tasks']['be']
        self.assertEqual(be['status'], 'blocked')
        self.assertIn('SDD context', be['error'])
        self.assertEqual((self.runner.main/'backend/GIGACODE.md').read_text(encoding="utf-8"),
                         'Use existing SDD stages. Do not change requirements.')
        self.assertEqual(snapshot(self.source), self.before)

    def test_task_cannot_replace_git_hook(self):
        self.prepare()
        self.runner.env['FAKE_ATTACK'] = 'hook'
        with self.runner.locked(), self.assertRaises(Blocked):
            self.runner.run()
        be = self.runner.state['tasks']['be']
        self.assertEqual(be['status'], 'blocked')
        self.assertIn('Git configuration or hooks', be['error'])
        self.assertFalse((self.runner.main/'.git/hooks/pre-commit').exists())
        self.assertEqual((self.runner.main/'backend/value.txt').read_text(encoding="utf-8"), '0')
        self.assertEqual(snapshot(self.source), self.before)

    def test_shared_resource_serializes_entire_execution_review_cycle(self):
        for task in self.plan['tasks']:
            task['resources'] = ['test-database-5433']
        self.update_fixture_plan()
        self.prepare()
        with self.runner.locked():
            self.runner.run()
        self.assertEqual(self.runner.state['status'], 'complete')
        trace = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        be_reviews = [e['time'] for e in trace if e['kind']=='review' and e['task']=='be']
        fe_start = next(e['time'] for e in trace if e['kind']=='start' and e['task']=='fe')
        self.assertTrue(all(t < fe_start for t in be_reviews))

    def test_saved_integration_failure_repairs_committed_candidate_before_acceptance(self):
        self.plan['tasks'][1]['depends_on'] = ['be']
        self.plan['tasks'][0]['writes'].append('backend/integration-repair.txt')
        self.update_fixture_plan()
        self.prepare()
        fake = self.fake.read_text(encoding='utf-8').replace(
            "        attack=os.environ.get('FAKE_ATTACK')",
            """        if 'committed-tree proof missing' in task['prompt']:
            (root/'backend/integration-repair.txt').write_text('verified')
            dest.write_text('2')
        attack=os.environ.get('FAKE_ATTACK')""", 1)
        self.fake.write_text(fake, encoding='utf-8')
        checks = self.runner.checks

        def fail_without_repair(root, operations, name, **kwargs):
            if name != 'integration-be' or (root/'backend/integration-repair.txt').exists():
                return checks(root, operations, name, **kwargs)
            folder = self.runner.logdir(name)
            folder.mkdir(parents=True)
            log = folder/'output.log'
            log.write_text('committed-tree proof missing', encoding='utf-8')
            return [dict(check=operations[0], ok=False, returncode=2, timed_out=False, log=str(log))]

        with patch.object(self.runner, 'checks', side_effect=fail_without_repair), \
                patch.object(self.runner, 'queue_integration_repair', return_value=False):
            with self.runner.locked(), self.assertRaises(Blocked):
                self.runner.run()
        failed = self.runner.state['tasks']['be']
        head = failed['integration_head']
        self.assertEqual(self.runner.state['tasks']['fe']['status'], 'pending')
        self.assertEqual(git(self.runner.main, 'rev-parse', 'HEAD'), head)

        with patch.object(self.runner, 'checks', side_effect=fail_without_repair):
            with self.runner.locked():
                self.runner.run(retry_blocked=True)
        repaired = self.runner.state['tasks']['be']
        self.assertEqual(self.runner.state['status'], 'complete')
        self.assertEqual(git(self.runner.main, 'rev-parse', repaired['integrated_head']+'^'), head)
        self.assertEqual(repaired['integration_repair']['previous']['patch'], failed['patch'])
        self.assertTrue(all(item['ok'] for item in repaired['integration_checks']))
        self.assertEqual((self.runner.main/'backend/integration-repair.txt').read_text(), 'verified')
        self.assertEqual(snapshot(self.source), self.before)

    def test_hook_failure_after_apply_resumes_exact_patch_without_rerunning_executor(self):
        self.plan['tasks'][1]['depends_on'] = ['be']
        self.update_fixture_plan()
        self.prepare()
        marker = self.root/'hook-ok'
        hook = self.runner.main/'.git/hooks/pre-commit'
        hook.write_text('#!/bin/sh\ntest -f '+shlex.quote(marker.as_posix())+'\n', encoding="utf-8", newline='\n')
        hook.chmod(0o700)
        with self.runner.locked(), self.assertRaises(Blocked):
            self.runner.run()
        be = self.runner.state['tasks']['be']
        self.assertEqual(be['status'], 'blocked')
        self.assertIn('integration_base', be)
        self.assertEqual((self.runner.main/'backend/value.txt').read_text(encoding="utf-8"), '2')
        self.assertTrue(snapshot(self.runner.main)['status'])
        trace_before = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        be_runs_before = sum(e['kind']=='start' and e['task']=='be' for e in trace_before)
        # Refuse recovery if someone added unrelated changes after the hook failure.
        foreign = self.runner.main/'foreign.txt'
        foreign.write_text('must survive failed recovery', encoding="utf-8")
        contaminated = Runner(self.config)
        with contaminated.locked(), self.assertRaisesRegex(RuntimeError, 'ownership'):
            contaminated.run(retry_blocked=True)
        self.assertEqual(foreign.read_text(encoding="utf-8"), 'must survive failed recovery')
        self.assertEqual((self.runner.main/'backend/value.txt').read_text(encoding="utf-8"), '2')
        foreign.unlink()  # Remove only the deliberate test contamination.
        marker.touch()
        resumed = Runner(self.config)
        with resumed.locked():
            resumed.run(retry_blocked=True)
        self.assertEqual(resumed.state['status'], 'complete')
        self.assertFalse(snapshot(resumed.main)['status'])
        trace_after = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(e['kind']=='start' and e['task']=='be' for e in trace_after), be_runs_before)
        self.assertEqual(snapshot(self.source), self.before)

    def test_saved_final_commit_prepares_its_dependencies_before_rerunning_checks(self):
        self._check_dependency_preparation('integration', ['node', 'node_modules/typescript/bin/tsc', '--noEmit'])

    def test_saved_task_commit_prepares_dependencies_for_mixed_check_forms(self):
        self._check_dependency_preparation('fe', ['./node_modules/.bin/tsc', '--noEmit'])

    def _check_dependency_preparation(self, task_id, tsc_argv):
        runner = self.runner
        save(runner.root / 'plan.json', self.plan)
        main = runner.main
        frontend = main / 'frontend'
        (frontend / '.gitignore').write_text('/node_modules/\n', encoding='utf-8')
        for name in ('package.json', 'package-lock.json'):
            (frontend / name).write_text('{}\n', encoding='utf-8')
        base = commit_changes(main, 'fixture lockfile')
        (frontend / 'value.txt').write_text('2', encoding='utf-8')
        writes = ['frontend/value.txt']
        patch_info = export_patch(main, base, writes, runner.root / 'final.patch')
        head = commit_changes(main, 'saved final integration')
        checks = [{'cwd': 'frontend', 'argv': ['node', 'node_modules/vitest/vitest.mjs', 'run']},
                  {'cwd': 'frontend', 'argv': tsc_argv}]
        task = {'id': task_id, 'writes': writes, 'checks': checks}
        record = {'status': 'blocked', 'integration_base': base, 'integration_head': head,
                  'patch': patch_info, 'integration_check_failure': checks, 'error': 'Previous integration failed'}
        calls = []

        def run_checks(workspace, batch, name, stop_event):
            self.assertEqual(workspace, main)
            self.assertEqual(git(workspace, 'rev-parse', 'HEAD'), head)
            calls.append(batch)
            for check in checks:
                argv = check['argv']
                entry = frontend / (argv[1] if argv[0] == 'node' else argv[0])
                if name.endswith('-prepare'):
                    entry.parent.mkdir(parents=True, exist_ok=True)
                    entry.touch()
                self.assertTrue(entry.is_file())
            return [{'ok': True} for _ in batch]

        with patch('execution_inputs.shutil.which', return_value='/fake/executable'), \
                patch.object(runner, 'checks', side_effect=run_checks):
            runner.integrate(task, record)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0]['argv'][:2], ['npm', 'ci'])
        self.assertEqual(calls[0][0]['cwd'], 'frontend')
        self.assertEqual(calls[1], checks)
        self.assertEqual(record['status'], 'done')
        self.assertEqual(record['integrated_head'], head)
        self.assertNotIn('integration_check_failure', record)
        self.assertNotIn('error', record)
        self.assertEqual(record['resolved_errors'], [
            {'message': 'Previous integration failed', 'resolved_at': record['integrated_at']}])

    def test_init_preserves_source_and_rejects_changed_packet(self):
        self.assertEqual(snapshot(self.source), self.before)
        (self.runner.root / 'input/requirements.md').write_text('REQ-OTHER: changed', encoding="utf-8")
        with self.assertRaisesRegex(Blocked, 'packet changed'):
            self.runner.guard()
        self.assertEqual(snapshot(self.source), self.before)

    def test_external_checkout_change_preserves_captured_copy(self):
        captured = snapshot(self.runner.main)
        config_bytes = Path(self.config).read_bytes()
        (self.source / 'wip.txt').write_text('concurrent work', encoding="utf-8")
        git(self.source, 'add', 'wip.txt')
        git(self.source, 'commit', '-m', 'Independent update')
        (self.source / 'extra.txt').write_text('local work', encoding="utf-8")
        (self.source / '.git/hooks/pre-commit').write_text('# external hook')
        external = snapshot(self.source)
        Runner(self.config).guard()
        self.assertEqual(snapshot(self.runner.main), captured)
        self.assertEqual(snapshot(self.source), external)
        self.assertEqual(Path(self.config).read_bytes(), config_bytes)

    def test_configuration_change_still_blocks(self):
        data = json.loads(Path(self.config).read_text())
        data['jobs'] = 42
        save(self.config, data)
        with self.assertRaisesRegex(Blocked, 'Configuration changed'):
            self.runner.guard()

    def test_missing_actual_agent_return_fails_preflight(self):
        self.runner.env['FAKE_MISSING'] = 'agent'
        with self.assertRaisesRegex(Blocked, 'Preflight failed'):
            self.runner.preflight()
        self.assertNotIn('preflight', self.runner.state)
        report = json.loads((self.runner.root / 'preflight.json').read_text(encoding="utf-8"))
        self.assertIn('agent', report[-1]['missing'])

    def test_start_reuses_completed_preflight_and_reaches_reviewed_plan(self):
        self.runner.state['preflight'] = {'config_sha256': digest(self.runner.config_path), 'passed': True}
        self.runner.persist()
        resumed = Runner(self.runner.config_path)
        with patch.object(resumed, 'preflight', side_effect=AssertionError('Do not repeat completed preflight')), \
                patch.object(resumed, 'run') as run:
            resumed.start()
        self.assertEqual(resumed.state['status'], 'planned')
        self.assertEqual(set(resumed.state['tasks']), {'be', 'fe'})
        run.assert_called_once()

    def test_missing_search_path_is_diagnostic_not_a_verdict_veto(self):
        report = {'verdict': 'changes', 'findings': ['Add missing restart test'],
                  'coverage': {'REQ-BE': 'restart evidence missing'}}
        result = {'ok': False, 'returncode': 0, 'terminal_result': True,
                  'errors': ['missing path'], 'missing_path_errors': ['missing path'],
                  'tool_calls': {'a': 'grep_search'},
                  'tool_results': [{'tool_use_id': 'a', 'is_error': True}],
                  'events_path': 'private-log', 'text': json.dumps(report)}
        log = self.root / 'private-log'
        log.write_text('fixture evidence')
        result['events_path'] = str(log)
        with patch.object(self.runner, 'session', return_value=result):
            actual = self.runner.review(self.runner.main, '.', '', ['REQ-BE'], 'task-review')
            self.assertEqual({k:actual[k] for k in report}, report)
            report.update(verdict='pass', findings=[], coverage={'REQ-BE': 'backend/value.txt implements requirement'})
            result['text'] = json.dumps(report)
            accepted = self.runner.review(self.runner.main, '.', '', ['REQ-BE'], 'task-review')
            self.assertEqual(accepted['verdict'], 'pass')
            self.assertEqual(accepted['tool_warnings'], ['missing path'])
            report['coverage'] = {}
            result['text'] = json.dumps(report)
            with self.assertRaisesRegex(Blocked, 'omitted requirement evidence'):
                self.runner.review(self.runner.main, '.', '', ['REQ-BE'], 'task-review')
            report['coverage'] = {'REQ-BE': 'backend/value.txt'}
            report.update(verdict='changes', findings=['Fix'])
            result['text'] = json.dumps(report)
            for key, value in [('permission_denials', [{}]), ('timed_out', True),
                               ('cancelled', True), ('returncode', 1),
                               ('errors', ['missing path', 'other failure'])]:
                with patch.dict(result, {key: value}):
                    with self.assertRaisesRegex(Blocked, 'Reviewer failed'):
                        self.runner.review(self.runner.main, '.', '', ['REQ-BE'], 'task-review')

    def test_failed_plan_review_resumes_saved_candidate_without_planner(self):
        self.runner.state['preflight'] = {'config_sha256': digest(self.runner.config_path), 'passed': True}
        self.runner.persist()
        with patch('review_cycle.review_pair', side_effect=Blocked('review interrupted')):
            with self.assertRaisesRegex(Blocked, 'review interrupted'):
                self.runner.plan()
        candidates = list((self.runner.root/'planning-cycles').glob('*/*/*/plan.json'))
        self.assertEqual(len(candidates), 2)
        resumed = Runner(self.runner.config_path)
        with patch.object(resumed, 'session', wraps=resumed.session) as session:
            resumed.plan()
        self.assertEqual([c.args[4] for c in session.call_args_list].count('plan'), 0)
        self.assertEqual([c.args[4] for c in session.call_args_list].count('plan-review'), 2)
        self.assertEqual(resumed.state['status'], 'planned')
        self.assertNotIn('plan_candidate', resumed.state)

    def test_planner_read_error_reaches_independent_review(self):
        self.runner.state['preflight'] = {'config_sha256': digest(self.runner.config_path), 'passed': True}
        def reply(root,cwd,prompt,role,name,model=None,**kwargs):
            return self.planner_reply(root,model,self.plan,ok=False,returncode=0,terminal_result=True,
                errors=['Tool list_directory (call_a) returned an error'],
                read_tool_errors=['Tool list_directory (call_a) returned an error'],
                tool_calls={'call_a':'list_directory'},tool_results=[{'tool_use_id':'call_a','is_error':True}])
        with patch.object(self.runner, 'session', side_effect=reply), \
                patch('review_cycle.review_pair', side_effect=lambda r,p,*a: {'verdict':'pass','findings':[], 'candidate_sha256':digest(p), 'coverage':{q:'verified' for q in r.cfg['requirements']}}) as review:
            self.runner.plan()
        self.assertTrue(review.called)
        self.assertTrue(all('list_directory' in c.args[2] for c in review.call_args_list))
        self.assertEqual(self.runner.state['status'], 'planned')

    def test_invalid_ownership_reports_task_and_repairs_existing_plan(self):
        self.runner.state['preflight'] = {'config_sha256': digest(self.runner.config_path), 'passed': True}
        invalid = json.loads(json.dumps(self.plan)); invalid['tasks'][0]['writes'] = []
        protected = json.loads(json.dumps(self.plan)); protected['tasks'][0]['writes'] = ['backend/GIGACODE.md']
        seen = {}
        def reply(root,cwd,prompt,role,name,model=None,**kwargs):
            prompts=seen.setdefault(model,[]); prompts.append(prompt)
            return self.planner_reply(root,model,[invalid,protected,self.plan][len(prompts)-1])
        with patch.object(self.runner,'session',side_effect=reply), \
                patch('review_cycle.review_pair',side_effect=lambda r,p,*a: {'verdict':'pass','findings':[], 'candidate_sha256':digest(p), 'coverage':{q:'verified' for q in r.cfg['requirements']}}):
            self.runner.plan()
        completed = [prompts for prompts in seen.values() if len(prompts)==3]
        self.assertTrue(completed)
        for prompts in completed:
            self.assertIn('writes must be a nonempty list',prompts[1])
            self.assertIn('backend/GIGACODE.md',prompts[2])
            self.assertIn('protected',prompts[2])
        self.assertEqual(self.runner.state['status'],'planned')

    def test_planner_repeated_errors_ignore_changing_call_ids(self):
        self.runner.state['preflight'] = {'config_sha256': digest(self.runner.config_path), 'passed': True}
        counter = {}
        def reply(root,cwd,prompt,role,name,model=None,**kwargs):
            counter[model]=counter.get(model,0)+1
            return self.planner_reply(root,model,{},ok=False,returncode=1,
                errors=[f'Tool list_directory (call_{counter[model]}) returned an error'])
        with patch.object(self.runner,'session',side_effect=reply):
            with self.assertRaisesRegex(Blocked,'repeated planner protocol failure'):
                self.runner.plan()
        self.assertEqual(sorted(counter.values()),[3,3])
        with patch.object(self.runner,'session',side_effect=AssertionError('budget must persist')):
            with self.assertRaises(Blocked): self.runner.plan()

    def test_recovered_shell_syntax_does_not_fail_capability_probe(self):
        self.runner.env['FAKE_RECOVERED_SYNTAX'] = '1'
        self.runner.preflight()
        self.assertTrue(self.runner.state['preflight']['passed'])
        reports = json.loads((self.runner.root / 'preflight.json').read_text())
        self.assertEqual(len(reports), 6)
        self.assertTrue(all(r['passed'] and not r['missing'] for r in reports))
        self.assertTrue(all(not r['result']['ok'] and r['result']['errors'] for r in reports))

    def test_preflight_resume_reuses_only_successful_unchanged_probes(self):
        def probe(root, cwd, role):
            if cwd == 'frontend' and role == 'review':
                raise Blocked('probe failed')
        with patch.object(self.runner, 'workspace_preflight', side_effect=probe):
            with self.assertRaises(Blocked):
                self.runner.preflight()
        cache = json.loads((self.runner.root / 'preflight-passed.json').read_text())
        self.assertGreater(len(cache['passed']), 0)
        self.assertNotIn('frontend:review', cache['passed'])
        resumed = Runner(self.runner.config_path)
        resumed.env = self.runner.env.copy()
        with patch.object(resumed, 'workspace_preflight') as retry:
            resumed.preflight()
            self.assertEqual(retry.call_count, 6 - len(cache['passed']))
        with patch.object(resumed, 'workspace_preflight') as retry:
            resumed.preflight()
            retry.assert_not_called()
        settings = resumed.main / '.gigacode/settings.json'
        settings.parent.mkdir(exist_ok=True)
        settings.write_text('{"permissions":{"deny":["Bash"]}}')
        with patch.object(resumed, 'workspace_preflight') as retry:
            resumed.preflight()
            self.assertEqual(retry.call_count, 6)

    def test_permission_denial_is_blocker_not_false_success(self):
        self.runner.env['FAKE_DENY'] = '1'
        with self.assertRaisesRegex(Blocked, 'Permission'):
            self.runner.preflight()
        self.assertNotIn('preflight', self.runner.state)

    def test_pinned_plan_cannot_be_replaced(self):
        self.prepare()
        changed = json.loads((self.runner.root / 'plan.json').read_text(encoding="utf-8"))
        changed['tasks'][0]['writes'] = ['frontend']
        save(self.runner.root / 'plan.json', changed)
        with self.assertRaisesRegex(Blocked, 'changed plan'):
            self.runner.run()

    def test_dag_and_resource_ownership_validation(self):
        cyclic = json.loads(json.dumps(self.plan))
        cyclic['tasks'][0]['depends_on'] = ['fe']
        cyclic['tasks'][1]['depends_on'] = ['be']
        with self.assertRaisesRegex(Blocked, 'Cyclic'):
            validate_plan(cyclic, self.runner.main, ['REQ-BE', 'REQ-FE'])
        incomplete = json.loads(json.dumps(self.plan))
        incomplete['tasks'][1]['requirements'] = []
        with self.assertRaisesRegex(Blocked, 'cover'):
            validate_plan(incomplete, self.runner.main, ['REQ-BE', 'REQ-FE'])
        self.assertFalse(overlaps(self.plan['tasks'][0], self.plan['tasks'][1]))
        left, right = self.plan['tasks']
        left['resources'] = right['resources'] = ['shared-db']
        self.assertTrue(overlaps(left, right))
        left['resources'] = right['resources'] = []
        right['writes'] = ['backend']
        self.assertTrue(overlaps(left, right))

if __name__ == '__main__':
    unittest.main()
