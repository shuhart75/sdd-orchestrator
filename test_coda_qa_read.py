import hashlib
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from bind_read import bind
from controller import read, save
from general_evidence import step_binding
from operator_worker import perform
from project_checks import ProjectChecks, register
from project_reads import invoke


MANIFEST = Path(__file__).with_name('tools')/'project-reads/coda.json'
OPERATION = 'coda.release-qa'
RUN_ID = '20261209T073817Z-1440b325'
RELEASE = 'TEST-7'
DIGEST = '1'*64


def digest_object(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


class CodaQAReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.harness = self.root/'harness checkout'
        self.project = self.harness/'documents'
        scripts = self.harness/'scripts'
        scripts.mkdir(parents=True)
        self.feature = 'deliverable'
        self.relative = 'features/deliverable/slices/v1/execution/tasks.md'
        self.registry_path = self.project/self.relative
        self.registry_path.parent.mkdir(parents=True)
        self.registry_path.write_text('fixture slice registry', encoding='utf-8')
        self.groups_path = self.project/'features/deliverable/execution/qa-groups.json'
        save(self.groups_path, self.document([
            dict(task_id='BASE', release=RELEASE, members=['DEV-1'], estimate='2.00'),
            dict(task_id='REMAINDER', release=None, members=['DEV-2'], estimate='4')]))
        self.run_root = self.harness/'.workspace-state'/'tracker-runs'/RUN_ID
        self.history = self.run_root/'history'
        self.history.mkdir(parents=True)
        self.source = self.run_root.parents[1]/'response.json'
        save(self.source, {'fixture': 'history'})
        self.arguments = dict(run_id=RUN_ID, release=RELEASE, reconciled_sha256=DIGEST)
        self.check_dir = self.root/'checks'
        self.check_dir.mkdir()
        self.registry = register(self.check_dir, self.harness, read_operations=MANIFEST)
        self.folder = self.root/'assignment'
        self.folder.mkdir()
        self.write_script('workspace', '''
from pathlib import Path
import sys
assert sys.argv[1:] == ['project-root']
print(Path.cwd()/'documents')
''')
        self.write_script('project_layout', '''
def layout(project): return None
def feature_root(project, key): return project/'features'/key
def delivery_key(project, path): return path.relative_to(project).parts[1]
''')
        self.write_script('tracker_release', '''
def release_owners(project, result):
    return dict(selected_features=['deliverable'], ownership_ready=True)
''')
        self.write_script('tracker_workflow', f'''
from pathlib import Path
import hashlib
import json
def run_root(run_id):
    return Path.cwd()/'.workspace-state'/'tracker-runs'/run_id
def verified_result(run_id):
    assert run_id == {RUN_ID!r}
    return dict(reconciled_sha256={DIGEST!r}, planning_application_allowed=False, application_state={{'state':'applied'}}), {{
        'scope': {{'kind':'release', 'provider':'sbertrek', 'ids':[{RELEASE!r}]}},
        'release_member_keys': ['TEST-1']}}
def digest_object(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
def response_file(path, run_id, *, require_json):
    p = Path(path).resolve()
    assert not p.is_relative_to(run_root(run_id))
    assert not require_json
    return p, p.read_bytes(), None
''')
        self.write_script('tracker_execution', f'''
from hashlib import sha256
def registry_paths(project): return [project/{self.relative!r}]
def preview_execution(project, quarter, feature, result):
    return dict(registry_sha256={{{self.relative!r}: sha256((project/{self.relative!r}).read_bytes()).hexdigest()}},
                feature_qa_proposals=[{{'feature':'deliverable', 'missing_card_keys':['TEST-2'],
                                       'partition':{{'ready':False,'reason':'collect-all-feature-cards-before-partition'}}}}])
''')
        self.write_script('tracker_registry', '''
def read_registry(path):
    return [[{'Role':'QA', 'Task ID':'BASE', 'Status':'in-progress', 'Progress %':'50',
              'Estimate (дн)':'2', 'Actual Start':'2026-12-03'}]], None
''')

    def write_script(self, module, content):
        (self.harness/'scripts'/(module + '.py')).write_text(content, encoding='utf-8')

    def document(self, groups):
        return dict(schema_version=1, provider='sbertrek', total_estimate='6', groups=groups)

    def review(self):
        base = dict(task_id='BASE', release=RELEASE, members=['DEV-1'], estimate='3')
        rest = dict(task_id='REMAINDER', release=None, members=['DEV-2'], estimate='3')
        active = {**base, 'history_keys':['TEST-1/FE']}
        outside = {**rest, 'history_keys':['TEST-2/BE']}
        partition = dict(ready=True, path=self.groups_path.relative_to(self.project).as_posix(),
                         document=self.document([base, rest]), groups=[active, outside], previous_sha256='2'*64)
        fact = dict(state='completed', started_at='2026-12-01T00:00:00+00:00', started_by=None,
                    finished_at=None, finished_on=None, completed_by='2026-12-04T00:00:00+00:00',
                    progress_percent=100, completed_tasks=1, total_tasks=1)
        entries = [dict(key='TEST-1', role='FE', sources=[dict(
            path=str(self.source), sha256=hashlib.sha256(self.source.read_bytes()).hexdigest(),
            call={'captured_at':'2026-12-04T10:00:00+00:00'})])]
        return dict(schema_version=1, run_id=RUN_ID, project_root=str(self.project), status='history-review-ready',
                    reconciled_sha256=DIGEST, head='f'*40, delivery_index_sha256=None,
                    application_scope=dict(kind='release-members-only', provider='sbertrek', release=RELEASE,
                                           member_keys=['TEST-1']),
                    registry_sha256={self.relative: '0'*64}, evidence=entries, pending_history=[],
                    feature_qa_proposals=[dict(feature=self.feature, partition=partition)],
                    features=[dict(feature=self.feature, qa_groups=[
                        {**active, 'qa':fact, 'limitations':[]}, {**outside, 'qa':None, 'limitations':[]}])])

    def save_review(self, review):
        path = self.history/(digest_object(review) + '.json')
        save(path, review)
        save(self.run_root/'history-current.json', {'file':str(path)})
        return path

    def run_read(self, **overrides):
        config = ProjectChecks(self.registry, self.harness).reads[OPERATION]
        return invoke(self.registry, OPERATION, config, {**self.arguments, **overrides},
                      self.harness, self.root, Event())

    def test_resumes_existing_assignment_with_facts_only_for_own_group(self):
        path = self.save_review(self.review())
        watched = [path, self.source, self.registry_path, self.groups_path]
        before = [path.read_bytes() for path in watched]
        save(self.folder/'request.json', dict(action='new', workspace={'source_mode':'folder', 'project':'example'},
             intent={'brief':{'project':str(self.harness), 'description':'Сверить QA.'}}))
        previous = dict(id='layout', title='Пути', mode='read', status='done', depends_on=[],
                        check='Пути подтверждены', result='Принятые пути', operation='coda.release-layout',
                        operation_revision='a'*64, check_attempt='b'*32,
                        arguments={'run_id':RUN_ID, 'release':RELEASE})
        old_path = self.folder/'registered-checks'/(previous['check_attempt'] + '.json')
        save(old_path, dict(operation=previous['operation'], after=previous['operation_revision'],
                            attempt=previous['check_attempt'], binding=step_binding(previous),
                            status='passed', arguments=previous['arguments'], data={'source':'fixture'}))
        old_receipt = old_path.read_bytes()
        failed = dict(id='qa', title='Сравнить QA', mode='read', status='question', depends_on=['layout'],
                      check='Проверить QA', resume_phase='read', question='Техническая ошибка',
                      recovery_note='Техническая ошибка', decision='a'*32)
        save(self.folder/'general-plan.json', dict(sources=[], answers=[], steps=[previous, failed]))
        save(self.folder/'state.json', dict(status='waiting', question={'id':failed['decision']}))
        self.assertEqual(bind(self.folder, self.harness, failed['title'], OPERATION, self.arguments, MANIFEST), 'qa')

        def reviewer(cli, cwd, prompt, log, **kwargs):
            self.assertIn('Независимо проверь', prompt)
            self.assertIn('Принятые пути', prompt)
            self.assertIn('fact_differences', prompt)
            return {'ok':True, 'text':'{"result":"QA comparison reviewed."}'}

        with patch('bootstrap.find_cli', return_value='gigacode'), \
                patch('general_assignment.run_session', side_effect=reviewer):
            self.assertEqual(perform(self.folder, check_registry=self.registry), 0,
                             read(self.folder/'state.json'))
        plan = read(self.folder/'general-plan.json')
        self.assertEqual(plan['steps'][0], previous)
        self.assertEqual(old_path.read_bytes(), old_receipt)
        self.assertEqual(plan['steps'][1]['depends_on'], ['layout'])
        self.assertEqual(plan['read_replacements'][0]['step'], failed)
        receipt = read(self.folder/'registered-checks'/(plan['steps'][1]['check_attempt'] + '.json'))
        self.assertEqual(receipt['data']['history_review']['sha256'], path.stem)
        delivery, = receipt['data']['deliveries']
        self.assertEqual(delivery['registry_changes_since_review'], [self.relative])
        self.assertEqual(delivery['status'], 'differs')
        self.assertEqual(delivery['calculated_total'], dict(total_estimate='6', group_sum='6', preserves_total=True))
        active, remainder = delivery['groups']
        self.assertEqual(active['member_share'], [1, 2])
        self.assertEqual(active['differences'], ['estimate'])
        self.assertEqual(active['qa_facts']['values']['progress_percent'], 100)
        self.assertEqual(active['qa_facts']['history_keys'], ['TEST-1/FE'])
        self.assertEqual(active['fact_differences'], ['Status', 'Actual Start', 'Completed By', 'Progress %'])
        self.assertEqual(remainder['qa_facts'], {'status':'partition-only'})
        self.assertEqual([path.read_bytes() for path in watched], before)

    def test_missing_review_reports_missing_card_and_current_groups(self):
        result = self.run_read()
        self.assertEqual(result['status'], 'passed', result)
        data = result['data']
        self.assertEqual(data['history_review'], {'status':'qa-review-not-found'})
        self.assertEqual(data['calculation_blocked'], [self.feature])
        delivery, = data['deliveries']
        self.assertEqual(delivery['missing_cards'], ['TEST-2'])
        self.assertEqual(delivery['groups'][0]['current']['members'], ['DEV-1'])

    def test_wrong_release_or_changed_reconciliation_or_review_is_not_accepted(self):
        for override in ({'release':'TEST-8'}, {'reconciled_sha256':'f'*64}):
            with self.subTest(override=override):
                self.assertEqual(self.run_read(**override)['status'], 'error')
        review = self.review()
        path = self.save_review(review)
        review['reconciled_sha256'] = '2'*64
        save(path, review)
        self.assertEqual(self.run_read()['status'], 'error')

    def test_missing_or_changed_history_never_leaks_group_fact(self):
        review = self.review()
        review['pending_history'] = ['TEST-1/FE']
        self.save_review(review)
        result = self.run_read()['data']['deliveries'][0]['groups'][0]
        self.assertEqual(result['qa_facts'], {'status':'group-history-incomplete', 'missing_history':['TEST-1/FE']})
        self.save_review(self.review())
        save(self.source, {'fixture':'changed'})
        result = self.run_read()['data']['deliveries'][0]['groups'][0]['qa_facts']
        self.assertEqual(result['status'], 'group-history-source-unverified')
        self.assertNotIn('values', result)
