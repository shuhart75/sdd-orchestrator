"""Controller recovery using the actual engine and saved prompts, with a synthetic model."""
import json
import unittest
from unittest.mock import patch

import criteria_loop
import delegation
import headless
import test_criteria_loop
import transport
from controller import digest
from exec_reads import PREFIX


class DraftTests(unittest.TestCase):
    patch = test_criteria_loop.LoopTests.patch
    build = test_criteria_loop.LoopTests.build
    execute = test_criteria_loop.LoopTests.execute
    decide = test_criteria_loop.LoopTests.decide
    fail_old = test_criteria_loop.LoopTests.fail_old
    recover = test_criteria_loop.LoopTests.recover

    def setUp(self):
        test_criteria_loop.LoopTests.setUp(self)
        self.readers = 0
        self.mode = 'paths'

    def fake(self, cli, cwd, prompt, log, **kwargs):
        if prompt.startswith(PREFIX):
            return test_criteria_loop.LoopTests.fake(self, cli, cwd, prompt, log, **kwargs)
        p = json.loads(prompt.splitlines()[-1])['packet']
        if p['role']=='prepare' and not p['requested']:
            return test_criteria_loop.LoopTests.fake(self, cli, cwd, prompt, log, **kwargs)
        self.packets.append(p)
        ids = list(p.get('criteria', {})) + list(p.get('observations', {}))
        if p['role']=='prepare':
            if not p['parts']:
                keys = ['@mcp/'+k for k in p['receipts']]
                parts = [dict(id=k, goal='compare', check='all', sources=keys[i:i+3])
                         for k, i in [('left',0), ('right',3)]]
                value = dict(jobs=1, add=parts, next='all')
            elif p['problems']:
                value = self.fix(p)
            else:
                value = dict(review=True, assessment={k:'checked' for k in ids})
        elif p['role']=='read':
            self.readers += 1
            refs = [dict(path=key if p.get('instructions') else key+' ', line=1, quote=v[0][1])
                    for key,v in p['files'].items()]
            value = dict(answer='draft text', references=refs)
            if self.mode=='prose':
                value = 'report with evidence in prose'
        elif p['role']=='confirm':
            value = dict(verdict='approved',reason='consistent with the report')
        else:
            self.rounds += 1
            yes = dict(passed=True, reason='confirmed')
            value = dict(checks={k:yes for k in p['parts']}, summary='result', evaluation={k:yes for k in ids})
            if self.mode=='reject' or self.mode=='respond' and self.rounds==1:
                value['checks']['left'] = dict(passed=False, reason='missing evidence')
        text = value if isinstance(value, str) else json.dumps(value)
        result = dict(type='result', session_id=log.name, subtype='success', result=text)
        (log/'prompt.txt').write_bytes(prompt.encode())
        stream = log/'stdout.jsonl'
        stream.write_bytes(json.dumps(result).encode())
        return dict(transport.parse_events(stream), returncode=0)

    def fix(self,p):
        if self.mode in ('retry', 'scope', 'old'):
            return dict(retry={k:dict(instructions='fix citation',
                                sources=['outside.txt'] if self.mode=='scope' else p['parts'][k]['sources'])
                               for k in p['problems']})
        if self.mode=='prose':
            return dict(revise={k:dict(answer='reconstructed', references=[
                dict(path=f,line=1,quote=p['draft_files'][f][0][1]) for f in p['parts'][k]['sources']])
                for k in p['drafts']})
        if self.mode=='reject' and p['findings']:
            return dict(stop='review remains open')
        if self.mode=='respond' and p['findings']:
            revised = dict(p['drafts']['left']['value'], answer='additional facts')
            return dict(revise=dict(left=revised))
        edits = {k:dict(paths=[1,2,3]) for k in p['drafts']}
        if self.mode=='bad' or self.mode=='repair' and not p['rejected_decision']:
            edits['right']['paths'] = [1,2,0]
        if self.mode=='invent':
            edits['right'] = dict(answer='fabricated', references=[
                dict(path=p['parts']['right']['sources'][0], line=1, quote='not in the source')])
        return dict(revise=edits)

    def test_repair_uses_existing_readers_and_review(self):
        self.fail_old()
        report = self.recover()
        self.assertEqual(report['status'],'finished', report)
        self.assertEqual((self.readers, self.rounds, len(self.captured)),(2,1,1))
        self.assertEqual(len(report['repairs']),1)
        self.assertEqual(report['uncited'],[])
        self.assertFalse(report['drafts'])
        reviewer = next(p for p in self.packets if p['role']=='review')
        self.assertEqual(reviewer['answers']['left']['author'],'controller')
        answer = report['answers']['left']
        self.assertNotEqual(answer['attempt'], answer['draft_attempt'])
        original = self.new/answer['draft_attempt']/'stdout.jsonl'
        self.assertEqual(digest(original), answer['draft_sha256'])
        self.assertEqual(delegation.report_for(self.new,self.project,'new'), report)
        original.write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            delegation.report_for(self.new,self.project,'new')

    def test_two_edits_are_atomic(self):
        self.fail_old()
        self.mode = 'bad'
        report = self.recover()
        self.assertEqual(report['status'],'paused')
        self.assertFalse(report['answers'])
        self.assertFalse(report['repairs'])
        self.assertEqual(set(report['drafts']), {'left','right'})
        self.assertEqual(self.rounds,0)

    def test_rejected_controller_decision_is_returned(self):
        self.fail_old()
        self.mode = 'repair'
        report = self.recover()
        rejected = next(p['rejected_decision'] for p in self.packets if p.get('rejected_decision'))
        self.assertEqual(rejected['value']['revise']['right']['paths'], [1,2,0])
        self.assertEqual(rejected['reason'], 'revise_source_index_out_of_range')
        self.assertEqual(report['status'], 'finished')

    def test_prose_is_delegated_for_reconstruction(self):
        self.fail_old()
        self.mode = 'prose'
        report = self.recover()
        self.assertEqual(report['status'], 'finished')
        p = next(p for p in self.packets if p.get('drafts'))
        self.assertEqual(p['drafts']['left']['text'], 'report with evidence in prose')
        self.assertEqual(report['answers']['left']['answer'], 'reconstructed')

    def test_reviewer_can_refuse_controller_revision(self):
        self.fail_old()
        self.mode = 'reject'
        report = self.recover()
        self.assertEqual(report['status'], 'paused')
        self.assertEqual(report['findings']['left'], 'missing evidence')
        self.assertEqual(self.rounds,1)

    def test_controller_repair_after_review_needs_another_review(self):
        self.fail_old()
        self.mode = 'respond'
        report = self.recover()
        self.assertEqual(report['status'],'finished')
        self.assertEqual(report['answers']['left']['answer'],'additional facts')
        self.assertEqual(report['reviews'][0]['checks']['left']['reason'],'missing evidence')
        self.assertEqual((self.readers,self.rounds), (2,2))

    def test_retry_with_sources_before_review(self):
        self.fail_old()
        self.mode = 'retry'
        report = self.recover()
        self.assertEqual(report['status'], 'finished', report)
        self.assertEqual((self.readers, len(self.captured)), (4,1))
        self.assertFalse(report['repairs'])

    def test_no_extra_sources(self):
        self.fail_old()
        self.mode = 'scope'
        report = self.recover()
        self.assertEqual(report['status'], 'paused')
        self.assertEqual(report['rejected_decision']['reason'],'retry_source_not_available')
        self.assertEqual(self.readers,2)

    def test_controller_cannot_invent_citations(self):
        self.fail_old()
        self.mode = 'invent'
        report = self.recover()
        self.assertEqual(report['status'],'paused')
        self.assertEqual(report['rejected_decision']['reason'],'revise:right:quote_mismatch:1')
        self.assertEqual(self.rounds,0)

    def test_resume_old_pause_from_unchanged_receipts(self):
        self.fail_old()
        self.mode = 'old'
        # Reproduce the earlier packet and strict retry policy without changing the event stream.
        with patch.object(criteria_loop.Goal, 'packet', criteria_loop.Goal.base_packet), \
             patch.object(criteria_loop.Goal, 'expected_packet',
                          lambda goal,event:goal.base_packet(event['role'],event['task'])), \
             patch.object(criteria_loop.Goal, 'retry_sources', headless.Goal.retry_sources):
            self.assertEqual(self.recover()['status'], 'paused')
        from controller import read, save
        state = read(self.new/'state.json')
        self.assertEqual(len(state['events']),5)
        for e in state['events']:
            e.pop('draft_protocol', None)
        save(self.new/'state.json',state)
        before = {p:digest(p) for p in self.new.rglob('*') if p.is_file() and p.parent!=self.new}
        self.mode = 'paths'
        queued = delegation.resume(self.project, 'new', 5)
        delegation.worker(self.project,'new',queued['binding'],queued['generation'])
        report = delegation.report_for(self.new,self.project,'new')
        self.assertEqual(report['status'],'finished',report)
        self.assertEqual(before,{p:digest(p) for p in before})
        self.assertEqual((self.readers,self.rounds,len(self.captured)),(2,1,1))
        self.assertEqual(read(self.new/'state.json')['events'][:5],state['events'])
