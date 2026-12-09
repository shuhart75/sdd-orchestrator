import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from compact_diagnostics import collect_general
from controller import read, save
from operator_worker import WebUI, perform
from project_checks import register
from test_diagnostics import read_sections


class ProjectProcedureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root/'project with spaces'
        self.project.mkdir()
        self.folder = self.root/'assignment'
        self.folder.mkdir()
        self.registry_root = self.root/'registry'
        self.registry_root.mkdir()
        self.script = self.root/'release_procedure.py'
        shutil.copyfile(Path(__file__).with_name('test_fixtures')/self.script.name, self.script)
        self.manifest = self.root/'procedure.json'
        save(self.manifest, dict(version=1, id='release-refresh', script=self.script.name,
                                aliases=['актуализируй текущие задачи по ближайшему релизу'], start='config',
                                operations={name: dict(mode='write' if name in ('begin', 'apply') else 'read',
                                                       title=name) for name in (
                                    'config', 'resolve', 'resolve-answer', 'begin', 'collect', 'apply', 'verify')}))
        save(self.project/'config.json', dict(release='REL-8083'))
        save(self.project/'tracker-fixture.json', dict(release='REL-8083', tasks={'REL-17': 'done'}))
        save(self.project/'archived.json', dict(release='REL-8083', run='archived'))
        save(self.folder/'request.json', {'action': 'new', 'intent': {'brief': {
            'project': str(self.project), 'description': ' Актуализируй текущие задачи по ближайшему релизу! '}},
            'workspace': {'source_mode': 'folder', 'project': 'example'}})
        self.registry = register(self.registry_root, self.project, procedure=self.manifest)

    def run_assignment(self):
        with patch('bootstrap.find_cli', side_effect=AssertionError('registered procedure uses no agent')):
            return perform(self.folder, check_registry=self.registry)

    def calls(self):
        return (self.project/'calls.txt').read_text(encoding='utf-8').splitlines()

    def test_release_refresh_resumes_existing_run_and_verifies_result(self):
        save(self.project/'current.json', dict(release='REL-8083', run='saved'))
        self.assertEqual(self.run_assignment(), 0, read(self.folder/'state.json'))
        self.assertEqual(self.calls(), ['execute config', 'execute resolve', 'execute collect',
                                        'execute apply', 'execute verify'])
        self.assertEqual(read(self.project/'actual.json'),
                         dict(release='REL-8083', run='saved', tasks={'REL-17': 'done'}))
        self.assertEqual(read(self.folder/'state.json')['status'], 'succeeded')

    def test_interrupted_begin_is_reconciled_without_creating_a_duplicate(self):
        (self.project/'interrupt-after-begin').touch()
        self.assertEqual(self.run_assignment(), 2)
        saved = read(self.project/'current.json')
        result = read(self.folder/'state.json')
        self.assertIn('begin', result['error'])
        self.assertIsNone(result['question'])
        self.assertFalse((self.project/'actual.json').exists())
        sections = read_sections(collect_general(self.folder, self.folder/'diagnostics.txt'))
        receipts = [json.loads(value) for key, value in sections.items() if 'procedure-receipts/' in key]
        self.assertTrue(any('Interrupted after creating' in receipt['stderr'] for receipt in receipts))

        self.assertEqual(self.run_assignment(), 0, read(self.folder/'state.json'))
        self.assertEqual(self.calls(), ['execute config', 'execute resolve', 'execute begin',
                                        'reconcile begin', 'execute collect', 'execute apply', 'execute verify'])
        self.assertEqual(read(self.project/'current.json'), saved)
        self.assertEqual(read(self.project/'archived.json')['run'], 'archived')
        self.assertEqual(read(self.project/'actual.json')['run'], saved['run'])

    def test_technical_blocker_resumes_at_same_operation_without_user_question(self):
        reason = 'Команда проверки конфигурации недоступна.'
        save(self.project/'config.json', dict(release='REL-8083', denied=reason))
        self.assertEqual(self.run_assignment(), 2)
        state = read(self.folder/'state.json')
        self.assertIn(reason, state['error'])
        self.assertIsNone(state['question'])
        self.assertEqual(self.calls(), ['execute config'])
        save(self.project/'config.json', dict(release='REL-8083'))
        # The server already registered the original adapter.
        self.script.write_text('raise AssertionError("workspace replacement")', encoding='utf-8')
        self.assertEqual(self.run_assignment(), 0, read(self.folder/'state.json'))
        self.assertEqual(self.calls(), ['execute config', 'execute config', 'execute resolve',
                                        'execute begin', 'execute collect', 'execute apply', 'execute verify'])

    def test_write_with_no_saved_receipt_is_reconciled_before_continuing(self):
        def lose_begin_receipt(path, value):
            if path.parent.name == 'procedure-receipts' and value['operation'] == 'begin':
                raise OSError('simulated loss of receipt')
            save(path, value)

        with patch('project_procedure.save', side_effect=lose_begin_receipt):
            self.assertEqual(self.run_assignment(), 2)
        run = read(self.project/'current.json')
        plan = read(self.folder/'general-plan.json')
        self.assertEqual(plan['steps'][-1]['status'], 'running')
        self.assertEqual(self.run_assignment(), 0, read(self.folder/'state.json'))
        self.assertEqual(read(self.project/'actual.json')['run'], run['run'])
        self.assertEqual(self.calls().count('execute begin'), 1)
        self.assertEqual(self.calls().count('reconcile begin'), 1)

    def test_conflicting_run_asks_only_the_procedure_question(self):
        original = dict(release='REL-1000', run='other')
        save(self.project/'current.json', original)
        with patch('operator_worker.WebUI.poll_answer', return_value='Сохранить открытый запуск') as answer:
            self.assertEqual(self.run_assignment(), 2)
        answer.assert_called_once()
        self.assertEqual(answer.call_args.args[1:],
                         ('text', 'Как поступить с открытым запуском другого релиза?', None))
        self.assertEqual(read(self.project/'current.json'), original)
        self.assertEqual(self.calls(), ['execute config', 'execute resolve', 'execute resolve-answer'])

    def test_another_adapter_revision_cannot_resume_saved_assignment(self):
        save(self.project/'config.json', dict(release='REL-8083', denied='Проверка недоступна.'))
        self.assertEqual(self.run_assignment(), 2)
        with self.script.open('a', encoding='utf-8') as stream:
            stream.write('\n# new revision\n')
        self.registry = register(self.registry_root, self.project, procedure=self.manifest)
        self.assertEqual(self.run_assignment(), 2)
        self.assertIn('процедура изменилась', read(self.folder/'state.json')['error'])
        self.assertEqual(self.calls(), ['execute config'])

    def register_parallel(self, workers=2):
        name = 'parallel_release_procedure.py'
        self.script = self.root/name
        shutil.copyfile(Path(__file__).with_name('test_fixtures')/name, self.script)
        manifest = read(self.manifest)
        manifest.update(script=name, start='list', workers=workers, read_timeout=20,
                        operations={'list': dict(mode='read', title='Состав'),
                                    'read': dict(mode='read', title='Чтение'),
                                    'apply': dict(mode='write', title='Применение')})
        save(self.manifest, manifest)
        self.registry = register(self.registry_root, self.project, procedure=self.manifest)

    def require_parallel_reads(self):
        (self.project/'require-overlap').touch()
        notify = WebUI.notify

        def release_first_read(ui, message):
            if message.startswith('Исчерпан лимит чтения.'):
                (self.project/'overlap-released').touch()
            notify(ui, message)

        mock = patch.object(WebUI, 'notify', release_first_read)
        mock.start()
        self.addCleanup(mock.stop)

    def test_parallel_reads_reopen_queue_after_successful_probe_then_apply_in_order(self):
        self.register_parallel()
        self.require_parallel_reads()
        self.assertEqual(self.run_assignment(), 0, read(self.folder/'state.json'))
        plan = read(self.folder/'general-plan.json')
        items = [step for step in plan['steps'] if 'procedure_item' in step]
        self.assertEqual([step['status'] for step in items], ['done'] * 3)
        self.assertEqual([card['key'] for card in read(self.project/'actual.json')], ['A', 'B', 'C'])
        self.assertEqual(len(list(self.project.glob('B-attempt-*'))), 2)
        self.assertEqual(len(list((self.folder/'procedure-artifacts').iterdir())), 4)

    def test_resume_replays_saved_receipt_and_preserves_finished_reads_when_limit_persists(self):
        self.register_parallel()
        self.require_parallel_reads()
        marker = self.project/'keep-blocked'
        marker.touch()
        self.assertEqual(self.run_assignment(), 2)
        state = read(self.folder/'state.json')
        self.assertIn('Исчерпан лимит', state['error'])
        self.assertIsNone(state['question'])
        self.assertFalse((self.project/'actual.json').exists())
        self.assertFalse(list(self.project.glob('C-attempt-*')))
        self.assertEqual(len(list(self.project.glob('B-attempt-*'))), 2)

        plan_path = self.folder/'general-plan.json'
        plan = read(plan_path)
        accepted = next(step for step in plan['steps'] if step['title'].endswith(' · A'))
        self.assertEqual(accepted['status'], 'done')
        # Simulate loss of the plan update while the successful receipt is durable.
        accepted['status'] = 'running'
        save(plan_path, plan)
        marker.unlink()

        self.assertEqual(self.run_assignment(), 0, read(self.folder/'state.json'))
        self.assertEqual(len(list(self.project.glob('A-attempt-*'))), 1)
        self.assertEqual(len(list(self.project.glob('B-attempt-*'))), 3)
        self.assertEqual(len(list(self.project.glob('C-attempt-*'))), 1)

    def test_timeout_gets_one_retry_and_does_not_release_queue(self):
        self.register_parallel(workers=1)
        from project_checks import run_command

        def timed_out(*args, request, **kwargs):
            if request.get('item') == 'B':
                return dict(exit_code=-1, stdout='', stderr='', reason='timeout')
            return run_command(*args, request=request, **kwargs)

        with patch('project_checks.run_command', side_effect=timed_out) as command, \
                patch('project_procedure.TIMEOUT_DELAY', 0):
            self.assertEqual(self.run_assignment(), 2)
        self.assertEqual([call.kwargs['request'].get('item') for call in command.call_args_list],
                         [None, 'A', 'B', 'B'])
        self.assertIn('после повторной попытки', read(self.folder/'state.json')['error'])
        self.assertFalse((self.project/'actual.json').exists())

    def test_batch_cannot_contain_a_write(self):
        self.register_parallel()
        (self.project/'invalid-batch').touch()
        self.assertEqual(self.run_assignment(), 2)
        self.assertIn('зарегистрированных операций чтения', read(self.folder/'state.json')['error'])
        self.assertFalse((self.project/'actual.json').exists())
