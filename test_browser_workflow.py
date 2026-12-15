import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from test_assignment_proof import png_fixture
from unittest.mock import Mock, patch

import browser_workflow as browser
import operator_questions as questions
from controller import read, save

CHECK = {'url': 'http://127.0.0.1:3002/ui', 'artifact': 'build-a', 'requirements': ['REQ-UI'],
         'preconditions': 'Test account', 'steps': [{'action': 'Open page', 'expected': 'Table visible'}]}


class BrowserWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        save(self.root/'config.json', {'requirements_sha256': 'fixed'})
        save(self.root/'plan.json', {'tasks': []})
        patcher = patch('desktop_notifications.notify_question')
        self.notify = patcher.start()
        self.addCleanup(patcher.stop)
        self.runner = Mock(root=self.root, cfg={})

    def question(self, **kwargs):
        return questions.request(self.root, 'ui', 'browser', 'Check the page?', manual_check=CHECK, **kwargs)

    def test_migrate_only_unanswered_checks_without_manufacturing_answer(self):
        manual = self.question()
        business = questions.request(self.root, 'ui', 'source', 'Choose source')
        browser.activate(self.runner)
        self.assertEqual([q['id'] for q in questions.questions(self.root, pending_only=True)], [business])
        self.assertIsNone(questions.response(self.root, manual))
        self.assertEqual(browser.obligations(self.root)[0]['check'], CHECK)
        self.assertFalse(list((self.root/'operator-questions').glob('*-answer.json')))
        self.assertFalse(list((self.root/'operator-questions').glob('*-resolved.json')))

    def test_answered_check_preserved_and_disabled_mode_keeps_manual_gate(self):
        key = self.question()
        questions.answer(self.root, key, 'Failed', 'Actual mismatch')
        before = (self.root/'operator-questions'/(key+'-answer.json')).read_bytes()
        browser.activate(self.runner)
        self.assertEqual(browser.obligations(self.root), [])
        self.assertEqual((self.root/'operator-questions'/(key+'-answer.json')).read_bytes(), before)
        self.runner.cfg = {'browser_automation': False}
        browser.activate(self.runner)
        questions.request(self.root, 'ui', 'other-check', 'Check?', manual_check=CHECK)
        with self.assertRaises(questions.WaitingForOperator):
            questions.require_manual_answers(self.root)

    def test_new_automatic_check_does_not_notify_or_accept(self):
        browser.activate(self.runner)
        key = self.question()
        self.notify.assert_not_called()
        self.assertTrue(browser.assigned(self.root, key))
        self.assertEqual(questions.questions(self.root, pending_only=True), [])
        with self.assertRaises(ValueError):
            browser.complete(self.root, {'review': {'verdict': 'pass'}})
        browser.complete(self.root, {'review': {'verdict': 'pass'}, 'manual_review_state': questions.manual_state(self.root, 'integration')})
        self.assertEqual(browser.obligations(self.root), [])
        self.assertIsNone(questions.response(self.root, key))

    def test_failure_returns_only_that_obligation_to_operator(self):
        browser.activate(self.runner)
        key = self.question()
        self.assertFalse(browser.release(self.root, key, {'tool_results': []}))
        failure = {'events_path': 'private-session-log', 'resolved_tool_calls': {'a': 'mcp__playwright__browser_navigate'},
                   'tool_results': [{'tool_use_id': 'a', 'is_error': True}]}
        self.assertTrue(browser.release(self.root, key, failure))
        self.assertEqual([q['id'] for q in questions.questions(self.root, pending_only=True)], [key])
        browser.activate(self.runner)
        self.assertFalse(browser.assigned(self.root, key))
        self.notify.assert_called_once()

    def test_resume_keeps_checkpoints_and_does_not_repeat_same_transfer(self):
        browser.activate(self.runner)
        key = self.question()
        value = {'status': 'waiting-user', 'question_id': key, 'checks': ['preserved'], 'patch': 'kept'}
        self.assertTrue(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        self.assertEqual((value['status'], value['stage']), ('pending', 'execute'))
        self.assertEqual(value['checks'], ['preserved'])
        self.assertEqual(value['patch'], 'kept')
        self.assertFalse(browser.resume_candidate(self.root, {'id': 'ui'}, value))

    def test_runtime_browser_reservation_does_not_change_plan_task(self):
        browser.activate(self.runner)
        task = {'id': 'ui', 'writes': ['frontend'], 'resources': ['database']}
        enhanced = browser.task_context(self.root, task)
        self.assertEqual(enhanced['resources'], ['database', 'sdd-browser'])
        self.assertEqual(task['resources'], ['database'])
        self.assertEqual(browser.task_context(self.root, {'id': 'be', 'writes': ['backend'], 'resources': []})['resources'], [])

    def test_renamed_question_reuses_assignment_but_new_build_is_scheduled_separately(self):
        browser.activate(self.runner)
        original = self.question()
        value = {'status': 'waiting-user', 'question_id': original}
        self.assertTrue(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        renamed = questions.request(self.root, 'ui', 'revised-title', 'Review again?', manual_check=CHECK)
        changed = questions.request(self.root, 'ui', 'rebuilt', 'Check new build?',
                                    manual_check={**CHECK, 'artifact': 'build-b'})
        value['question_id'] = renamed
        self.assertFalse(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        value['acceptance_wait'] = {'question_ids': [original, renamed, changed]}
        self.assertTrue(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        self.assertEqual([item['id'] for item in value['feedback']['browser_checks']], [changed])

    def test_capture_requires_audited_stream_successful_calls_and_candidate_png(self):
        work = self.root/'work'
        work.mkdir()
        png = work/'screen.png'
        png.write_bytes(png_fixture())
        events = [{'type': 'system', 'subtype': 'init', 'cwd': str(work)}]
        for i, (name, args) in enumerate((('navigate', {'url': CHECK['url']}), ('snapshot', {}),
                                        ('take_screenshot', {'filename': 'screen.png'}))):
            events += [{'message': {'content': [{'type': 'tool_use', 'id': str(i), 'name': 'tool_call',
                'input': {'name': 'mcp__playwright__browser_'+name, 'arguments': args}}]}},
                {'message': {'content': [{'type': 'tool_result', 'tool_use_id': str(i), 'is_error': False,
                    'content': 'Page URL: ' + CHECK['url']}]}}]
        path = self.root/'stdout.jsonl'
        def write():
            path.write_text('\n'.join(json.dumps(e) for e in events))
            return {'evidence_files': {str(path): hashlib.sha256(path.read_bytes()).hexdigest()}}
        value = write()
        self.assertEqual(browser.captures(work, value)[0]['screenshot'], 'screen.png')
        png.write_bytes(png_fixture()[:8])
        self.assertEqual(browser.captures(work, value), [])
        png.write_bytes(png_fixture())
        events[-1]['message']['content'][0]['content'] = 'Page URL: https://example.invalid/login'
        self.assertEqual(browser.captures(work, write()), [])
        events[-1]['message']['content'][0]['content'] = 'Page URL: ' + CHECK['url']
        events[-1]['message']['content'][0]['is_error'] = True
        self.assertEqual(browser.captures(work, write()), [])
        events[-1]['message']['content'][0]['is_error'] = False
        value = write()
        path.write_text(path.read_text()+'\n')
        self.assertEqual(browser.captures(work, value), [])
        value = write()
        png.unlink()
        self.assertEqual(browser.captures(work, value), [])

    def test_repeated_answered_request_does_not_create_assignment(self):
        key = self.question()
        questions.answer(self.root, key, 'Failed')
        browser.activate(self.runner)
        self.question()
        self.assertFalse((self.root/'operator-questions'/(key+'-automation.json')).exists())

    def test_business_blocker_without_browser_obligation_is_not_restarted(self):
        browser.activate(self.runner)
        value = {'status': 'external-blocker', 'acceptance_wait': {'question_ids': ['decision']}}
        self.assertFalse(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        self.assertEqual(value['status'], 'external-blocker')

    def test_mixed_external_wait_survives_browser_resume_and_stage_changes(self):
        from acceptance_wait import refresh
        browser.activate(self.runner)
        key = self.question()
        wait = {'question_ids': [key], 'items': [{'kind': 'analyst-decision',
                'requirements': ['REQ-OTHER'], 'next_step': 'Choose source'}],
                'answers_sha256': questions.fingerprint([])}
        value = {'status': 'external-blocker', 'stage': 'review', 'acceptance_wait': wait}
        self.assertTrue(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        self.assertEqual(value['acceptance_wait'], wait)
        with patch('acceptance_wait.answers', return_value=[]):
            self.assertFalse(refresh(self.root, {'id': 'ui'}, value))
        self.assertFalse(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        self.assertEqual(value['stage'], 'execute')

    def test_application_root_and_real_routes_are_evidence_not_full_scenario_acceptance(self):
        browser.activate(self.runner)
        questions.request(self.root, 'ui', 'root', 'Check?', manual_check={**CHECK, 'url': 'http://127.0.0.1:3002'})
        for url in ('http://127.0.0.1:3002/', 'http://127.0.0.1:3002'):
            with patch.object(browser, 'captures', return_value=[{'url': url}]):
                self.assertEqual(browser.missing_evidence(self.root, {'id': 'ui'}, self.root, {}), [])
        for url in ('http://127.0.0.1:3003/ui', 'https://127.0.0.1:3002/ui', 'not-a-url',
                    'http://127.0.0.1:3002/simulations'):
            with patch.object(browser, 'captures', return_value=[{'url': url}]):
                self.assertTrue(browser.missing_evidence(self.root, {'id': 'ui'}, self.root, {}))
        self.assertFalse(browser.same_application(CHECK['url'], 'http://127.0.0.1:3002/other'))

    def test_rejected_journal_has_addressable_reason_without_losing_valid_actions(self):
        log = self.root/'stdout.jsonl'
        log.write_text('changed journal')
        progress = browser.capture_progress(self.root, {'evidence_files': {str(log): 'old'}})
        self.assertEqual(progress['captures'], [])
        self.assertEqual(progress['rejected'][0]['reason'], 'journal digest changed')
        self.assertIn('independent review', progress['rule'])

    def test_root_locator_admits_declared_page_evidence_without_marking_scenario_passed(self):
        browser.activate(self.runner)
        base = 'http://127.0.0.1:3002'
        check = {**CHECK, 'url': base + '/', 'steps': [
            {'action': 'Open registry (/simulations)', 'expected': 'Registry visible'},
            {'action': 'Open /simulations/example', 'expected': 'Record visible'},
            {'action': 'Save record', 'expected': 'Update retained'},
        ]}
        key = questions.request(self.root, 'ui', 'scenario', 'Review evidence?', manual_check=check)
        unrelated = questions.request(self.root, 'ui', 'other', 'Review other evidence?',
            manual_check={**CHECK, 'url': base + '/', 'steps': [
                {'action': 'Open /another', 'expected': 'Other page visible'}]})
        progress = {'captures': [{'url': base + '/simulations'}], 'actions': [], 'rejected': []}
        with patch.object(browser, 'capture_progress', return_value=progress):
            self.assertEqual([item['id'] for item in browser.missing_evidence(
                self.root, {'id': 'ui'}, self.root, {})], [unrelated])
            value = {'status': 'waiting-user', 'question_id': key, 'workspace': self.root}
            self.assertTrue(browser.resume_candidate(self.root, {'id': 'ui'}, value))
        route_evidence = value['feedback']['route_evidence'][0]
        self.assertEqual(route_evidence['steps_with_saved_capture'], [{'step': 1, 'url': base + '/simulations'}])
        self.assertEqual(route_evidence['steps_without_saved_capture'], [{'step': 2, 'url': base + '/simulations/example'}])
        self.assertIsNone(questions.response(self.root, key))

    def test_pending_browser_action_is_unknown_not_instruction_to_replay(self):
        log = self.root/'stdout.jsonl'
        log.write_text(json.dumps({'message': {'content': [{'type': 'tool_use', 'id': 'pending',
            'name': 'mcp__playwright__browser_click', 'input': {'ref': 'submit'}}]}}))
        progress = browser.capture_progress(self.root, {
            'evidence_files': {str(log): hashlib.sha256(log.read_bytes()).hexdigest()}})
        self.assertEqual(progress['captures'], [])
        self.assertEqual(progress['actions'][0]['status'], 'unknown')
        self.assertIn('reconcile', progress['actions'][0]['rule'])

    def test_outside_candidate_action_does_not_become_valid_evidence(self):
        log = self.root/'stdout.jsonl'
        work = self.root/'work'
        work.mkdir()
        events = [{'type': 'system', 'subtype': 'init', 'cwd': str(self.root)},
                  {'message': {'content': [{'type': 'tool_use', 'id': 'nav',
                    'name': 'mcp__playwright__browser_navigate', 'input': {'url': CHECK['url']}}]}},
                  {'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'nav', 'is_error': False}]}}]
        log.write_text('\n'.join(json.dumps(e) for e in events))
        progress = browser.capture_progress(work, {
            'evidence_files': {str(log): hashlib.sha256(log.read_bytes()).hexdigest()}})
        self.assertEqual(progress['captures'], [])
        self.assertEqual(progress['actions'][0]['url'], CHECK['url'])
        self.assertFalse(progress['actions'][0]['candidate_context_valid'])
        self.assertIn('outside candidate', progress['rejected'][0]['reason'])

    def test_browser_lease_is_exclusive_cancellable_and_released_after_error(self):
        import threading
        from contextlib import nullcontext
        from controller import Interrupted
        from platform_support import FileLock
        browser.activate(self.runner)
        self.runner.activity.side_effect = lambda *args, **kwargs: nullcontext()
        task = {'id': 'ui', 'resources': ['sdd-browser']}
        stop = threading.Event()
        with patch('bootstrap.app_root', return_value=self.root/'app'):
            with browser.session_lease(self.runner, task, stop):
                with self.assertRaises(BlockingIOError):
                    with FileLock(self.root/'app/browser-runtime/session.lock'):
                        pass
                stop.set()
                with self.assertRaises(Interrupted):
                    with browser.session_lease(self.runner, task, stop):
                        self.fail('Cancelled waiter entered')
            stop.clear()
            with self.assertRaisesRegex(ValueError, 'session failed'):
                with browser.session_lease(self.runner, task, stop):
                    raise ValueError('session failed')
            with browser.session_lease(self.runner, task, stop):
                pass

    def test_legacy_followup_keeps_corrected_scenario_and_old_human_observation(self):
        original = self.question()
        questions.answer(self.root, original, 'Mismatch', 'Badge shows completed')
        followup = questions.request(self.root, 'ui', 'browser', 'Read actual badge first; skip inapplicable steps',
                                     generation='followup', details={'scenario': 'current-check.md section 5'})
        unrelated = questions.request(self.root, 'ui', 'business-source', 'Which source?')
        before = (self.root/'operator-questions'/(followup+'.json')).read_bytes()
        browser.activate(self.runner)
        work = browser.obligations(self.root)
        self.assertEqual([q['id'] for q in work], [followup])
        self.assertEqual(work[0]['clarification']['source_question'], original)
        self.assertIn('actual badge', work[0]['clarification']['followup'])
        self.assertEqual((self.root/'operator-questions'/(followup+'.json')).read_bytes(), before)
        self.assertEqual(questions.response(self.root, original)['text'], 'Mismatch')
        self.assertIsNone(questions.response(self.root, followup))
        self.assertEqual([q['id'] for q in questions.questions(self.root, pending_only=True)], [unrelated])
        fingerprint = questions.manual_state(self.root, 'ui')
        failure = {'events_path': 'log', 'resolved_tool_calls': {'a': 'mcp__playwright__browser_navigate'},
                   'tool_results': [{'tool_use_id': 'a', 'is_error': True}]}
        self.assertTrue(browser.release(self.root, followup, failure))
        self.assertNotEqual(questions.manual_state(self.root, 'ui'), fingerprint)
        questions.resolve_task(self.root, 'ui')
        self.assertFalse((self.root/'operator-questions'/(followup+'-resolved.json')).exists())
        with self.assertRaises(questions.WaitingForOperator):
            questions.require_manual_answers(self.root)

    def test_same_topic_in_other_task_and_explicit_actions_are_not_inherited(self):
        self.question()
        browser.activate(self.runner)
        other = questions.request(self.root, 'another', 'browser', 'Business decision')
        action = questions.request(self.root, 'ui', 'browser', 'Approve service', generation='action', action={'kind':'service'})
        self.assertFalse(browser.assigned(self.root, other))
        self.assertFalse(browser.assigned(self.root, action))

    def test_followup_does_not_force_a_historical_page_route(self):
        original = self.question()
        questions.answer(self.root, original, 'Mismatch')
        questions.request(self.root, 'ui', 'browser', 'Use the corrected route', generation='new-route')
        browser.activate(self.runner)
        with patch.object(browser, 'captures', return_value=[]):
            self.assertEqual(len(browser.missing_evidence(self.root, {'id':'ui'}, self.root, {})), 1)
        with patch.object(browser, 'captures', return_value=[{'url':'http://127.0.0.1:3002/new-route'}]):
            self.assertEqual(browser.missing_evidence(self.root, {'id':'ui'}, self.root, {}), [])

    def test_corrected_followup_invalidates_prior_assignment_without_answering(self):
        original = self.question()
        questions.answer(self.root, original, 'Mismatch')
        browser.activate(self.runner)
        key = questions.request(self.root, 'ui', 'browser', 'First followup', generation='followup')
        before = questions.manual_state(self.root, 'ui')
        same = questions.request(self.root, 'ui', 'browser', 'Corrected expectations', generation='followup')
        self.assertEqual(same, key)
        self.assertNotEqual(before, questions.manual_state(self.root, 'ui'))
        self.assertEqual(browser.obligations(self.root)[0]['clarification']['followup'], 'Corrected expectations')
        self.assertIsNone(questions.response(self.root, key))
