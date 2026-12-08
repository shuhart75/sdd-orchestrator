from pathlib import Path
import tempfile
import json
import time
import unittest
from unittest.mock import Mock, patch

from assignment_observer import Monitor, browser_signals
from controller import save


class AssignmentObserverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = Mock(projects_file=self.root/'projects.json',
                              archive_file=self.root/'archived-assignments.json')
        self.workspace.ready.return_value = False
        self.workspace.completed_at.return_value = None
        self.t = dict(id='a'*32, project='demo', config=str(self.root/'config.json'),operations=[],name='Проверка')
        self.workspace.catalog.return_value = {},{self.t['id']:self.t}
        self.monitor = Monitor(self.workspace)
        self.state('running')
        save(self.root/'config.json',{})
        self.runtime = patch('operator_control.active', return_value=True).start()
        self.notify = patch('desktop_notifications.deliver').start()
        self.addCleanup(patch.stopall)

    def state(self,status):
        save(self.root/'state.json',dict(status=status,tasks={}))

    def scan(self):
        self.monitor.scan()
        return list(self.monitor.signals(self.t['id']).values())

    def check(self, stamp, ok=False, build='A'):
        data = {'name':'acceptance','workspace':'work', 'steps':[{'status':'completed' if ok else 'failed',
                'started_at':stamp,'finished_at':stamp+0.25,'workspace_sha256':build,
                'check':{'argv':['node','verify']},'report':{'ok':ok,'returncode':0 if ok else 1}}]}
        save(self.root/'check-progress'/f'batch-{stamp}.json',data)
        return data

    def test_retries_distinct_from_polls_and_restart(self):
        self.check(1)
        duplicate = self.check(2)
        save(self.root/'check-progress'/'archive.json',duplicate)
        self.assertEqual(self.scan()[0]['status'],'watching')
        self.check(3)
        current = self.scan()
        self.assertEqual(current[0]['status'],'attention')
        self.monitor = Monitor(self.workspace)
        self.assertEqual(self.scan(),current)
        self.notify.assert_called_once()
        self.check(4,build='B')
        self.assertEqual(self.scan()[0]['status'],'watching')
        self.check(5,True,'B')
        self.assertEqual(self.scan()[0]['status'],'closed')
        self.assertEqual(self.scan()[0]['history'][-1]['detail'],'Проверка прошла.')

    def test_stop_and_questions_use_receipts(self):
        self.runtime.return_value = False
        self.assertEqual(self.scan()[0]['kind'],'stopped')
        self.t['operations']=[dict(action='resume',status='queued')]
        self.assertEqual(self.scan()[0]['status'],'attention')
        self.runtime.return_value = True
        self.assertEqual(self.scan()[0]['status'],'closed')
        self.t['operations']=[dict(action='new',status='waiting',question=dict(id='abc',title='Утвердить план?'))]
        self.assertEqual(self.scan()[-1]['kind'],'decision')
        self.t['operations']=[]
        self.assertEqual(self.scan()[-1]['status'],'closed')
        with patch('operator_questions.questions', return_value=[{'id':'q','task':'planning','topic':'input','question':'Нужен выбор'}]), \
                patch('operator_questions.question_revision',return_value='rev'):
            self.assertEqual(self.scan()[-1]['detail'],'Нужен выбор')
        self.assertEqual(self.scan()[-1]['status'],'closed')

    def test_browser_failures_need_the_same_missing_evidence(self):
        def failure(i, page):
            return dict(sha256=str(i),detail={'missing_reasons':[{'id':page,'expected_url':page}]})
        value = dict(scope='scope',model='model',task='integration',
                     history=[failure(0,'a'), failure(1,'b'), failure(2,'b')])
        signal, = browser_signals(value).values()
        self.assertEqual(signal['obligations'],['b'])
        self.assertEqual(signal['status'],'watching')
        value['history'].append(failure(3,'b'))
        self.assertEqual(next(iter(browser_signals(value).values()))['status'],'attention')
        value['history'].append(failure(4,'c'))
        self.assertEqual(browser_signals(value),{})

    def test_scan_reports_health_and_scopes_diagnostic_errors(self):
        from compact_diagnostics import HEADER, section
        path = self.root/'diagnostics'/'latest-diagnostics.txt'
        path.parent.mkdir()
        def report(run, error):
            summary = dict(run=run,error=error,created_at='2026-12-03T08:00:00+00:00')
            content = HEADER + section('summary.json',json.dumps(summary))
            path.write_bytes(content.replace('\n','\r\n').encode('utf-8'))
        key = self.t['id']
        self.assertEqual(self.monitor.health(key)['status'],'pending')
        report('another-run','foreign')
        self.assertEqual(self.scan(),[])
        report(self.root.name,'verification failed')
        self.assertEqual(self.scan()[0]['detail'],'verification failed')
        health = self.monitor.health(key)
        self.assertEqual(health['status'],'active')
        self.assertEqual(health['diagnostics']['report']['run'],self.root.name)
        with patch('assignment_observer.time.time',return_value=time.time()+60):
            self.assertEqual(self.monitor.health(key)['status'],'stale')
        with patch.object(self.monitor,'observations',side_effect=ValueError('unreadable')):
            with self.assertLogs('assignment_observer',level='ERROR'):
                self.scan()
        self.assertEqual(self.monitor.health(key)['status'],'error')
        self.scan()
        self.assertEqual(self.monitor.health(key)['status'],'active')

    def test_development_report_remains_historical_after_controller_exits(self):
        started = time.time()
        instance = 'f'*32
        save(self.root/'controller-runtime.json', {'instance': instance})
        save(self.root/'controller-instances'/(instance+'.json'),
             {'instance': instance, 'state': 'exited', 'started_at': started})
        previous = {'report': {'run': self.root.name, 'at': started-2, 'problem': 'Прежний сбой'}}
        self.monitor.update(self.t, previous)
        self.assertNotIn('diagnostics-report', self.monitor.signals(self.t['id']))
        current = {'report': {'run': self.root.name, 'at': started+2, 'problem': 'Новый сбой'}}
        self.monitor.update(self.t, current)
        self.assertEqual(self.monitor.signals(self.t['id'])['diagnostics-report']['status'], 'attention')

    def test_background_thread_runs_without_web_request(self):
        self.runtime.return_value = False
        with patch('desktop_notifications.deliver',side_effect=lambda **kwargs:self.monitor.stop.set()):
            self.monitor.thread.start()
            self.monitor.thread.join(5)
            self.monitor.close()
        self.assertEqual(self.monitor.signals(self.t['id'])['stopped']['status'],'attention')
