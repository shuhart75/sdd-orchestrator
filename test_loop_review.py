"""Exercise the public resume path against a pre-upgrade review and a timed-out retry."""
import json
import unittest
import uuid
from unittest.mock import patch

from controller import digest, read, save
import criteria_loop
import delegation
import loop_review
from exec_reads import PREFIX
from read_contract import ResponseError
import test_loop_drafts
import transport


class ReviewTests(unittest.TestCase):
    patch = test_loop_drafts.DraftTests.patch
    build = test_loop_drafts.DraftTests.build
    execute = test_loop_drafts.DraftTests.execute
    decide = test_loop_drafts.DraftTests.decide
    fail_old = test_loop_drafts.DraftTests.fail_old
    recover = test_loop_drafts.DraftTests.recover
    fix = test_loop_drafts.DraftTests.fix

    def setUp(self):
        test_loop_drafts.DraftTests.setUp(self)
        self.style = 'compact'
        self.confirm = 'approved'
        self.prompts = []
        self.saved = None

    def fake(self, cli, cwd, prompt, log, **kwargs):
        if not prompt.startswith(PREFIX):
            packet = json.loads(prompt.splitlines()[-1])['packet']
            if packet['role'] in ('review','confirm'):
                return self.review(packet, prompt, log)
        return test_loop_drafts.DraftTests.fake(self, cli, cwd, prompt, log, **kwargs)

    def review(self, p, prompt, log):
        self.prompts.append(p)
        if p['role']=='review':
            ids = list(p['criteria']) + list(p['observations'])
            full = dict(passed=True,reason='source verified')
            item = True if self.style=='compact' else full
            v = dict(summary='Independent report', checks={k:item for k in p['parts']},
                     evaluation={k:item for k in ids})
            if self.style=='compact':
                v['verdict']='approved'
            else:
                v['checks'].update({'note'+str(i):full for i in range(6)})
            if self.style=='negative':
                v['checks']['note0']=dict(passed=False,reason='remaining work')
            if self.style=='missing':
                v['checks'].pop('left')
            self.saved = v
        else:
            v = dict(verdict=self.confirm, reason='review interpretation')
        text = json.dumps(v)
        if self.style=='compact' and p['role']=='review':
            text = v['summary']+'\n'+json.dumps({k:w for k,w in v.items() if k!='summary'})
        result = dict(type='result',session_id=log.name,subtype='success', result=text)
        (log/'prompt.txt').write_bytes(prompt.encode())
        stream = log/'stdout.jsonl'
        stream.write_bytes(json.dumps(result).encode())
        return dict(transport.parse_events(stream),returncode=0)

    def archived(self, style='legacy'):
        self.fail_old()
        self.style = style
        # Simulate the original validator's refusal and the subsequent independent timeout.
        with patch.object(criteria_loop.Goal, 'apply', self.previous_apply()):
            self.assertEqual(self.recover()['status'],'paused')
        path = self.new/'state.json'
        state = read(path)
        e = state['events'][-1]
        self.assertEqual(e['detail'],'review_contract')
        state['events'].append(dict(seq=e['seq']+1, role='review',task='reviewer',
            status='failed', reason='timeout', generation=e['generation'],attempt=uuid.uuid4().hex))
        state['reason']='timeout'
        save(path,state)
        return state

    @staticmethod
    def previous_apply():
        current = criteria_loop.Goal.apply
        def old(task,event,value):
            event.pop('review_protocol',None)
            return current(task,event,value)
        return old

    def resume(self,state):
        n = len(state['events'])
        q = delegation.resume(self.project,'new',n,saved_review=n-1)
        delegation.worker(self.project,'new',q['binding'],q['generation'])
        return delegation.report_for(self.new,self.project,'new')

    def test_saved_conclusion_only(self):
        state = self.archived()
        before = {p:digest(p) for p in self.new.rglob('*') if p.is_file() and p.parent!=self.new}
        brief = delegation.report_for(self.new,self.project,'new',brief=True)
        self.assertEqual(brief['additional_checks'],6)
        self.assertFalse(brief['review_passed'])
        report = self.resume(state)
        self.assertEqual(report['status'],'finished')
        self.assertEqual(report['reviews'][0]['original'],self.saved)
        self.assertEqual(len(report['reviews'][0]['additional']['checks']),6)
        self.assertEqual([p['role'] for p in self.prompts],['review','confirm'])
        self.assertEqual(self.prompts[1]['review'],self.saved)
        self.assertNotIn('files',self.prompts[1])
        self.assertNotIn('answers',self.prompts[1])
        self.assertEqual((self.readers,len(self.captured)),(2,1))
        self.assertEqual(before, {p:digest(p) for p in before})
        events = read(self.new/'state.json')['events']
        self.assertEqual(events[:-1],state['events'])
        self.assertEqual(events[-1]['role'],'confirm')
        source=self.new/events[-3]['attempt']/'stdout.jsonl'
        source.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            delegation.report_for(self.new,self.project,'new')

    def test_missing_required_check_not_replaced_by_extra(self):
        state = self.archived('missing')
        with self.assertRaises(ValueError):
            self.resume(state)

    def test_no_cherry_picking(self):
        state = self.archived()
        n=len(state['events'])
        with self.assertRaises(ValueError):
            delegation.resume(self.project,'new',n,saved_review=n)
        state['events'][-1]['reason']='denied'
        save(self.new/'state.json',state)
        with self.assertRaises(ValueError):
            self.resume(state)

    def test_negative_extra_survives_positive_controller(self):
        state=self.archived('negative')
        result=self.resume(state)
        self.assertEqual(result['status'],'paused')
        self.assertEqual(result['reviews'][0]['verdict'],'changes_required')
        self.assertIsNone(result['review'])

    def test_contradiction_in_prose_stops_approval(self):
        state=self.archived()
        self.confirm='blocked'
        result=self.resume(state)
        self.assertEqual(result['status'],'paused')
        self.assertEqual(result['reviews'][0]['verdict'],'blocked')
        self.assertIsNone(result['review'])

    def test_compact_format_and_replay(self):
        self.fail_old()
        report=self.recover()
        self.assertEqual(report['status'],'finished')
        self.assertEqual(report['reviews'][0]['original']['checks'], {'left':True,'right':True})
        self.assertEqual(report,delegation.report_for(self.new,self.project,'new'))

    def test_unconfirmed_does_not_repeat_review(self):
        self.fail_old()
        self.confirm='ambiguous'
        result=self.recover()
        self.assertEqual(result['status'],'paused')
        self.assertIsNotNone(result['pending_review'])
        self.assertEqual([p['role'] for p in self.prompts],['review','confirm'])
        self.confirm='approved'
        state=read(self.new/'state.json')
        self.assertEqual(self.resume(state)['status'],'finished')
        self.assertEqual([p['role'] for p in self.prompts],['review','confirm','confirm'])

    def test_contradictory_or_invalid_ratings(self):
        obj=dict(summary='report',verdict='approved',checks={'a':True},
                 evaluation={'C1':True,'other':False})
        self.assertEqual(loop_review.parse(obj,{'a'},{'C1'})['verdict'],'blocked')
        for invalid in ('true',1,{},None):
            obj['evaluation']['other']=invalid
            with self.assertRaises(ResponseError):
                loop_review.parse(obj,{'a'},{'C1'})
