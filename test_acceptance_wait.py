import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance_wait import park, validate
import browser_workflow
from controller import RetryableSessionError, save
import operator_questions as questions
from review_format import response_object


class AcceptanceWaitTests(unittest.TestCase):
    def setUp(self):
        self.task = {'id': 'integration', 'requirements': ['REQ-1']}
        self.report = {'verdict': 'blocked', 'findings': ['No source'], 'acceptance_blockers': [{
            'finding_index': 0, 'kind': 'analyst-decision', 'requirements': ['REQ-1'],
            'next_step': 'Choose source', 'answer_refs': [{'id': 'answer-1', 'quote': 'defer'}]}]}

    def test_only_real_answer_and_exact_quote_can_park_without_question(self):
        with patch('acceptance_wait.answers', return_value=[{'id': 'answer-1', 'answer': {'text': 'defer'}}]):
            self.assertEqual(validate(None, self.task, self.report), self.report['acceptance_blockers'])
            for field, value in [('id', 'fabricated'), ('quote', 'approved')]:
                report = copy.deepcopy(self.report)
                report['acceptance_blockers'][0]['answer_refs'][0][field] = value
                with self.assertRaises(RetryableSessionError):
                    validate(None, self.task, report)

    def test_missing_unassigned_and_incomplete_blockers_require_output_repair(self):
        with patch('acceptance_wait.answers', return_value=[]):
            for items in ([], [{'finding_index': 0, 'kind': 'manual-check', 'requirements': ['REQ-1'],
                        'next_step': 'Inspect', 'answer_refs': [], 'question': 'Passed?'}],
                         [{'finding_index': 0, 'kind': 'analyst-decision', 'requirements': ['OTHER'],
                        'next_step': 'Choose', 'answer_refs': [], 'question': 'Which?'}]):
                with self.assertRaises(RetryableSessionError):
                    validate(None, self.task, {**self.report, 'acceptance_blockers': items})
            with self.assertRaises(RetryableSessionError):
                validate(None, self.task, {**self.report, 'verdict': 'pass'})

    def test_review_checkboxes_are_not_competing_json(self):
        report = {'verdict': 'blocked', 'findings': ['Missing proof'], 'coverage': {'REQ-1': 'unknown'}}
        import json
        for text in ('Checked [x], left [ ] and []:\n' + json.dumps(report),
                     'Checked [x]\n```json\n' + json.dumps(report) + '\n```\nUnfinished [ ]'):
            self.assertEqual(response_object(text), report)

    def test_manual_decision_still_requires_actual_check_result(self):
        from test_manual_verification import CHECK
        report = copy.deepcopy(self.report)
        item = report['acceptance_blockers'][0]
        item.update(kind='manual-check', question='Совпали результаты?',
                    manual_check={**CHECK, 'requirements': ['REQ-1']})
        with patch('acceptance_wait.answers', return_value=[{'id': 'answer-1', 'answer': {'text': 'defer'}}]), \
                patch('acceptance_wait.questions.request', return_value='manual-question') as request:
            validated = validate(None, self.task, report)
            value = {'model': 'reviewed-candidate'}
            park(None, self.task, value, report, validated)
            self.assertEqual(value['acceptance_wait']['question_ids'], ['manual-question'])
            self.assertEqual(request.call_args.kwargs['manual_check']['url'], CHECK['url'])
            self.assertEqual(value['status'], 'external-blocker')

    def test_reviewer_can_keep_existing_browser_assignment_without_registering_another(self):
        from test_manual_verification import CHECK
        with tempfile.TemporaryDirectory() as tmp, patch('desktop_notifications.notify_question'):
            root = Path(tmp)
            save(root / 'config.json', {'requirements_sha256': 'fixed'})
            save(root / 'plan.json', {'tasks': []})
            save(root / 'browser-automation.json', {'enabled': True})
            check_id = questions.request(root, 'ui', 'browser', 'Проверить страницу?',
                manual_check={**CHECK, 'requirements': ['REQ-1']})
            blocker = {'kind': 'manual-check', 'requirements': ['REQ-1'], 'answer_refs': [],
                       'existing_check_id': check_id, 'next_step': 'Подтвердить последний шаг'}
            report = {'verdict': 'blocked', 'findings': [], 'acceptance_blockers': [blocker]}
            for candidate in ('first', 'second'):
                value = {'model': candidate}
                park(root, self.task, value, report, validate(root, self.task, report))
                self.assertEqual(value['acceptance_wait']['question_ids'], [check_id])
            self.assertEqual([item['id'] for item in browser_workflow.obligations(root)], [check_id])
            self.assertEqual([q['id'] for q in questions.questions(root)], [check_id])
            self.assertIsNone(questions.response(root, check_id))
            for invalid in ({'existing_check_id': 'unknown'}, {'question': 'Другой сценарий?'},
                            {'requirements': ['REQ-2']}):
                report['acceptance_blockers'] = [{**blocker, **invalid}]
                with self.assertRaises(RetryableSessionError):
                    validate(root, {'id': 'integration', 'requirements': ['REQ-1', 'REQ-2']}, report)
            report['acceptance_blockers'] = [blocker]
            questions.answer(root, check_id, 'Не совпало')
            with self.assertRaises(RetryableSessionError):
                validate(root, self.task, report)

    def test_legacy_mixed_wait_restored_only_with_unchanged_answers_and_blocked_verdict(self):
        from acceptance_wait import refresh
        from operator_questions import fingerprint
        wait = {'answers_sha256': fingerprint([]), 'items': self.report['acceptance_blockers'],
                'question_ids': []}
        for verdict, expected in (('blocked', True), ('pass', False), ('changes', False)):
            value = {'stage': 'execute', 'review': {'verdict': verdict}, 'acceptance_wait_history': [wait]}
            with patch('acceptance_wait.answers', return_value=[]):
                self.assertEqual(refresh(None, self.task, value), expected)
            self.assertEqual(bool(value.get('acceptance_wait')), expected)

    def test_review_parser_never_selects_between_reports_or_nested_fragments(self):
        for text in ('{"verdict":"pass"} {"verdict":"blocked"}',
                     '{broken {"verdict":"pass"}}', '[{"verdict":"pass"}]',
                     '{"verdict":"blocked","verdict":"pass"}',
                     '```json\n{"verdict":"pass"}\n```\n```json\n{}\n```'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                response_object(text)


if __name__ == '__main__':
    unittest.main()
