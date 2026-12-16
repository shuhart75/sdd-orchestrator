import json
import unittest

from controller import digest
import criteria_loop
import delegation
from exec_reads import PREFIX
from test_goal_reads import A, CLI
import test_goal_reads
import transport


EXTRAS = """
for i in range(6):
    block(type='tool_use', id='helper'+str(i), name='tool_search' if i==2 else 'read_file',
          input={'query':'select:exec'} if i==2 else {'file_path':'notes.txt'})
for i in reversed(range(6)):
    block(type='tool_result', tool_use_id='helper'+str(i), is_error=False, content='private note')
"""


class LoopTests(unittest.TestCase):
    patch = test_goal_reads.GoalTests.patch
    build = test_goal_reads.GoalTests.build
    execute = test_goal_reads.GoalTests.execute
    decide = test_goal_reads.GoalTests.decide

    def setUp(self):
        test_goal_reads.GoalTests.setUp(self)
        self.cli.write_text(CLI.replace('sources =', EXTRAS+'sources ='), encoding='utf-8')
        self.reads = [dict(A, id='record'+str(i), arguments=dict(page=i)) for i in range(6)]
        self.request.update(max_reads=8, mcp_reads=[A['name']], allowed_calls=[])
        self.mode = 'normal'
        self.rounds = 0
        self.packets = []

    def fake(self, cli, cwd, prompt, log, **kwargs):
        if prompt.startswith(PREFIX):
            return test_goal_reads.GoalTests.fake(self, cli, cwd, prompt, log, **kwargs)
        p = json.loads(prompt.splitlines()[-1])['packet']
        self.packets.append(p)
        ids = list(p.get('criteria', {})) + list(p.get('observations', {}))
        if p['role'] == 'prepare':
            if not p['requested'] or (p.get('recovery') and self.mode == 'reread'):
                value = dict(via='exec', reason='bulk', collect=[self.reads[i:i+2] for i in (0,2,4)])
            elif p['problems'] and self.mode == 'revise':
                value = dict(retry=dict(summary='check again against sources'))
            elif not p['parts']:
                value = dict(add=[dict(id='summary', goal='compare', check='cover all',
                               sources=['@mcp/'+k for k in p['receipts']])], jobs=1, next='review')
            else:
                value = dict(review=True, assessment={i:'verified from sources' for i in ids})
                if self.mode == 'omit':
                    value['assessment'].pop('O1')
        elif p['role'] == 'read':
            value = dict(answer='evidence', references=[
                dict(path=k,line=1,quote=v[0][1]) for k,v in p['files'].items()])
            if self.mode == 'uncited':
                value['references'] = value['references'][:1]
        elif p['role']=='confirm':
            value = dict(verdict='approved',reason='consistent with the report')
        else:
            self.rounds += 1
            evaluation = {i:dict(passed=True, reason='safe') for i in ids}
            if self.mode == 'reject' and self.rounds == 1:
                evaluation['C1'].update(passed=False, reason='missing context')
            if self.mode == 'bad_review':
                evaluation.pop('O2')
            value = dict(summary='assessment', checks=dict(summary=dict(passed=True,reason='ok')),
                         evaluation=evaluation)
            if self.mode == 'revise' and self.rounds == 1:
                value['checks']['summary'].update(passed=False,reason='missing evidence')
        result = dict(type='result', session_id=log.name, subtype='success', result=json.dumps(value))
        (log/'prompt.txt').write_bytes(prompt.encode())
        stream = log/'stdout.jsonl'
        stream.write_bytes(json.dumps(result).encode())
        return dict(transport.parse_events(stream),returncode=0)

    def fail_old(self):
        state = self.execute()
        self.assertEqual(state['status'],'failed')
        self.assertEqual(state['reason'],'evidence_changed')
        return {p:digest(p) for p in self.folder.rglob('*') if p.is_file()}

    def recover(self):
        state = delegation.recover(self.project, 'new', 'run', ['check coverage'], 10)
        delegation.worker(self.project, 'new', state['binding'], state['generation'])
        self.new = delegation.folder_for(self.project,'new')
        return delegation.report_for(self.new,self.project,'new')

    def test_recovery_checks_all_actions_without_new_calls_or_edits(self):
        before = self.fail_old()
        report = self.recover()
        self.assertEqual(report['status'], 'finished', report)
        self.assertEqual(len(self.captured),1)
        self.assertEqual(len(report['receipts']),6)
        self.assertEqual(len(report['observations']),5)
        self.assertEqual(len(report['reviews'][0]['evaluation']),7)
        self.assertEqual(before, {p:digest(p) for p in self.folder.rglob('*') if p.is_file()})
        self.assertEqual(report,delegation.report_for(self.new,self.project,'new'))
        path, = (self.new/'import').glob('*/stdout.jsonl')
        path.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            delegation.report_for(self.new,self.project,'new')

    def test_negative_evaluation_returns_to_model(self):
        self.request = criteria_loop.configure(self.request, [], 6)
        self.mode = 'reject'
        state = self.execute()
        self.assertEqual(state['status'],'finished',state)
        self.assertEqual(self.rounds,2)
        self.assertEqual(len(self.captured),1)
        self.assertTrue(any(p.get('previous_review') for p in self.packets if p['role']=='prepare'))

    def test_repair_after_part_rejected(self):
        self.fail_old()
        self.mode = 'revise'
        report = self.recover()
        self.assertEqual(report['status'], 'finished', report)
        self.assertEqual(self.rounds, 2)
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(len([p for p in self.packets if p['role']=='read']), 2)

    def test_unfamiliar_observation_requires_both_assessments(self):
        self.cli.write_text(self.cli.read_text(encoding='utf-8').replace('read_file','inspect_metadata'),
                            encoding='utf-8')
        self.fail_old()
        report = self.recover()
        self.assertEqual(report['status'], 'finished')
        self.assertEqual(report['observations']['O1']['tool'], 'inspect_metadata')
        self.assertNotIn('private note', json.dumps(report))
        for key in ('assessment', 'evaluation'):
            self.assertIn('O1', report['reviews'][0][key])

    def test_missing_assessment(self):
        self.fail_old()
        self.mode = 'omit'
        self.assertEqual(self.recover()['status'],'paused')
        self.assertEqual(self.rounds,0)

    def test_review_must_cover_each_observation(self):
        self.fail_old()
        self.mode = 'bad_review'
        self.assertEqual(self.recover()['status'],'paused')

    def test_recovery_cannot_schedule_reads(self):
        self.fail_old()
        self.mode = 'reread'
        self.assertEqual(self.recover()['status'],'paused')
        self.assertEqual(len(self.captured),1)

    def test_changed_stream_is_rejected_before_launch(self):
        self.fail_old()
        (self.captured[0]/'stdout.jsonl').write_bytes(b'')
        with self.assertRaises(ValueError):
            self.recover()
        self.assertFalse(delegation.folder_for(self.project,'new').exists())

    def test_unknown_write_cannot_be_approved(self):
        self.cli.write_text(self.cli.read_text(encoding='utf-8').replace('read_file','write_file'),encoding='utf-8')
        self.fail_old()
        self.assertEqual(self.recover()['status'],'paused')
        self.assertEqual(self.rounds,0)

    def test_all_imported_sources_need_citations(self):
        self.fail_old()
        self.mode = 'uncited'
        result = self.recover()
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(len(result['uncited']), 6)
        self.assertEqual(self.rounds, 0)

    def test_unknown_outcome_cannot_be_approved(self):
        self.cli.write_text(self.cli.read_text(encoding='utf-8').replace(
            'reversed(range(6))', 'reversed(range(5))'), encoding='utf-8')
        self.fail_old()
        result = self.recover()
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(result['observations']['O5']['outcome'], 'unknown')

    def test_budget(self):
        self.request = criteria_loop.configure(self.request, [], 2)
        result = self.execute()
        self.assertEqual(result['reason'],'decision_limit')
        self.assertEqual(self.rounds,0)
