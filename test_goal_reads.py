"""Exercise v4 through the real supervisor, transport and a disposable CLI process."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import delegation
import exec_reads
import goal_reads
import test_managed_reads
import transport


A = dict(id='stock', name='mcp__warehouse__list', arguments={'page': 0})
B = dict(id='price', name='mcp__catalog__read', arguments={'key': 'abc'})
CLI = r'''
import json, os, re, sys, time
from pathlib import Path

home, sid, mode = sys.argv[1:4]
log = Path(home)/'.gigacode'/'sessions'/(sid + '.jsonl')
log.parent.mkdir(parents=True, exist_ok=True)
text = sys.stdin.read()
def send(**fields):
    print(json.dumps(dict(session_id=sid, **fields)), flush=True)
def block(**fields):
    send(message=dict(content=[fields]))
send(type='system',subtype='init')
sources = re.findall(r'^BEGIN\n([\s\S]*?)\nEND$', text, re.M)
if not sources:
    req = json.loads(text.splitlines()[-1])
    block(type='tool_use',id='direct',name='tool_call',input=req)
    block(type='tool_result',tool_use_id='direct',is_error=False,content='direct source')
for n, source in enumerate(sources):
    parent = 'root'+str(n)
    args = dict(source=source + (' ' if mode=='alter' else ''))
    block(type='tool_use',id=parent,name='tool_call',input=dict(name='exec',arguments=args))
    if n == 1 and mode == 'kill':
        time.sleep(1.3)
        os._exit(47)
    rows = []
    token = re.search(r'token:"(\w+)"',source)[1]
    for i, (tool, raw) in enumerate(re.findall(r'tools\.(\w+)\(JSON.parse\((.+)\)\);',source)):
        call = parent+'-'+str(i)
        params = json.loads(json.loads(raw))
        if mode=='wrong_page':
            params['page']=9
        status = 'error' if mode=='unknown' and i==1 else 'success'
        data = {'event.name':'qwen-code.tool_call','call_id':call,'parent_call_id':parent,
                'source':'code_mode','status':status,'function_name':tool,'function_args':params}
        if mode != 'no_log':
            with log.open('a') as f:
                print(json.dumps(dict(version='26.11.141',sessionId=sid,systemPayload=dict(uiEvent=data))),file=f)
        output = 'observed '+tool if status=='success' else 'unfamiliar catalog layout'
        rows.append(dict(id=call if mode!='wrong_id' else 'other',status=status,output=output))
    body = 'Return value: '+json.dumps(dict(token=token,answers=rows))
    block(type='tool_result',tool_use_id=parent,is_error=False,content=body[:-2] if mode=='clip' else body)
send(type='result',subtype='success',result='DONE')
'''


class GoalTests(unittest.TestCase):
    patch = test_managed_reads.ManagedReadTests.patch
    execute = test_managed_reads.ManagedReadTests.execute

    def build(self, files):
        return goal_reads.request_for(self.project, 'run', 'Check stock and price', [], [], 1, 15,
                                      'fixture', [], [json.dumps(exec_reads.call(v)) for v in (A, B)], 4)

    def setUp(self):
        test_managed_reads.ManagedReadTests.setUp(self)
        self.cli = self.root/'fake.py'
        self.cli.write_text(CLI, encoding='utf-8')
        self.mode = 'ok'
        self.captured = []
        self.decisions = []
        self.planner = self.decide
        self.review_seen = False

    def decide(self, packet):
        if not packet['requested']:
            return dict(collect=[[A], [B]] if self.mode == 'kill' else [[A,B]],
                        via='exec', reason='one session')
        if packet['unresolved']:
            if set(packet['unresolved']) == {'price'}:
                return dict(collect=[[B]], via='direct', reason='independent read for missing data')
            return dict(stop='inspect missing evidence')
        return dict(add=[dict(id='report',goal='compare',check='both sources',
                              sources=['@mcp/stock', '@mcp/price', self.files[0]])],
                    jobs=1, next='review')

    def fake(self, cli, cwd, prompt, log, **kwargs):
        if prompt.startswith(exec_reads.PREFIX):
            self.captured.append(log)
            with patch.object(Path, 'home', return_value=self.root):
                return transport.run_session([sys.executable,str(self.cli),str(self.root),log.name,self.mode],
                                             cwd,prompt,log,**kwargs)
        packet = json.loads(prompt.splitlines()[-1])['packet']
        if packet['role'] == 'prepare':
            self.decisions.append(packet)
            value = self.planner(packet)
        elif packet['role'] == 'read':
            value = dict(answer='comparison', references=[
                dict(path=k,line=1,quote=v[0][1]) for k,v in packet['files'].items()])
        else:
            self.review_seen = True
            self.assertEqual(set(packet['files']), {'@mcp/stock', '@mcp/price', self.files[0]})
            value = test_managed_reads.response(packet)
        row = dict(type='result', session_id=log.name, subtype='success', result=json.dumps(value))
        if self.mode=='text_tool':
            row['message'] = dict(content=[dict(type='tool_use',id='bad',name='exec',input={})])
        (log/'prompt.txt').write_bytes(prompt.encode())
        stream = log/'stdout.jsonl'
        stream.write_bytes(json.dumps(row).encode())
        return dict(transport.parse_events(stream),returncode=0)

    def report(self):
        return delegation.report_for(self.folder,self.project,'run')

    def test_two_tools_and_file_with_one_slot(self):
        state = self.execute()
        self.assertEqual(state['status'], 'finished', state)
        self.assertTrue(self.review_seen)
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(len(self.report()['receipts']), 2)
        brief = delegation.report_for(self.folder,self.project,'run',brief=True)
        self.assertEqual(brief['captured'], 2)
        self.assertTrue(brief['review_passed'])
        log, = self.captured
        for name in ('packet-0','source-stock/original','source-price/original.json','exec-observations.json'):
            path = log/name
            before = path.read_bytes()
            path.write_bytes(b'{}')
            with self.assertRaises(ValueError):
                self.report()
            path.write_bytes(before)
        self.assertEqual(self.report()['status'], 'finished')

    def test_killed_cli_preserves_first_packet_and_controller_replans_second(self):
        self.mode = 'kill'
        state = self.execute()
        self.assertEqual(state['status'], 'finished', state)
        self.assertEqual(len(self.captured), 2)
        self.assertEqual(list(self.decisions[1]['receipts']), ['stock'])
        self.assertEqual(self.decisions[1]['last_collection']['transport'], 'interrupted')
        second = (self.captured[1]/'prompt.txt').read_text(encoding='utf-8')
        self.assertIn(B['name'], second)
        self.assertNotIn(A['name'], second)
        self.assertEqual(self.report()['receipts']['price']['via'], 'direct')

    def test_unfamiliar_tool_error_no_loss_of_peer(self):
        self.mode = 'unknown'
        state = self.execute()
        self.assertEqual(state['status'], 'finished', state)
        self.assertEqual(len(self.captured), 2)
        self.assertEqual(self.decisions[1]['unresolved']['price']['problem'], 'tool_error')
        self.assertIn('unfamiliar catalog', self.decisions[1]['unresolved']['price']['detail'])

    def test_long_queue_is_not_limited_by_process_slots(self):
        records = [dict(A, id=f'item{i}', arguments={'page': i}) for i in range(30)]
        self.request.update(allowed_calls=[], mcp_reads=[A['name']], max_reads=30)
        def plan(p):
            if not p['requested']:
                return dict(collect=[records[i:i+5] for i in range(0, 30, 5)], via='exec', reason='bulk')
            return dict(stop='Checkpoint for review')
        self.planner = plan
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertEqual(len(self.report()['receipts']), 30)
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(len(list(self.captured[0].glob('packet-*'))), 6)

    def test_resume_after_controller_pause_does_not_reread(self):
        def stop(p):
            return dict(stop='checkpoint') if p['requested'] else self.decide(p)
        self.planner = stop
        paused = self.execute()
        self.assertEqual(paused['status'], 'paused')
        self.planner = self.decide
        new = delegation.resume(self.project, 'run', len(paused['events']))
        self.assertEqual(self.execute(new)['status'], 'finished')
        self.assertEqual(len(self.captured), 1)

    def test_captured_read_cannot_be_scheduled_again(self):
        self.planner = lambda p: dict(collect=[[A]], via='exec', reason='repeat')
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertEqual(len(self.captured), 1)

    def test_failed_call_cannot_be_omitted_from_review(self):
        self.mode = 'unknown'
        def plan(p):
            if not p['requested']:
                return self.decide(p)
            if p['parts']:
                return dict(review=True)
            return dict(add=[dict(id='partial', goal='one', check='stock', sources=['@mcp/stock'])],
                        jobs=1, next='review')
        self.planner = plan
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertFalse(self.review_seen)
        self.assertIn('price', self.report()['unresolved'])

    def test_unapproved_args_never_dispatched(self):
        self.planner = lambda p: dict(collect=[[dict(A,arguments={'page': True})]],via='exec',reason='changed')
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertFalse(self.captured)

    def test_text_roles_still_forbid_tools(self):
        self.mode = 'text_tool'
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertFalse(self.captured)

    def test_explicit_review_cannot_skip_open_reads(self):
        self.mode = 'clip'
        self.planner = lambda p: {'review':True} if p['requested'] else self.decide(p)
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertFalse(self.review_seen)
        self.assertEqual(len(self.captured),1)

    def test_collect_does_not_hide_wrong_program(self):
        self.mode = 'alter'
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertFalse(self.review_seen)

    def test_unknown_origin_cannot_supply_content(self):
        self.mode = 'no_log'
        self.assertEqual(self.execute()['status'], 'paused')
        self.assertFalse(self.report()['receipts'])

    def test_wrong_call_id(self):
        self.mode = 'wrong_id'
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertFalse(self.review_seen)

    def test_wrong_page(self):
        self.mode = 'wrong_page'
        self.assertNotEqual(self.execute()['status'], 'finished')
        self.assertFalse(self.review_seen)
