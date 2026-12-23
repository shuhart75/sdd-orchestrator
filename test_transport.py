import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest

from transport import parse_events, run_session, preflight_session_ok


class TransportTests(unittest.TestCase):
    def test_mcp_dispatcher_keeps_original_identity_and_resolves_target_without_arguments(self):
        result = self.parse([
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'a',
                'name': 'tool_call', 'input': {'name': 'mcp__playwright__browser_navigate',
                'arguments': {'url': 'https://example.test/?token=SECRET'}}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'a',
                'is_error': True, 'content': 'non-interactive mode cannot prompt'}]}},
            {'type': 'result', 'subtype': 'success', 'is_error': False}])
        self.assertEqual(result['tool_calls'], {'a': 'tool_call'})
        self.assertEqual(result['resolved_tool_calls'], {'a': 'mcp__playwright__browser_navigate'})
        self.assertFalse(result['ok'])
        self.assertTrue(result['permission_denials'])
        self.assertNotIn('SECRET', json.dumps(result))

    def test_provider_413_in_success_envelope_is_context_failure(self):
        from session_outcome import classify
        result = self.parse([{'type': 'result', 'subtype': 'success', 'is_error': False,
                             'result': '[API Error: 413 length limit exceeded]'}])
        result['returncode'] = 0
        self.assertEqual(result['provider_failure'], 'context-limit')
        self.assertEqual(classify(result, 'review')['cause'], 'context-limit')
        self.assertEqual(classify(result, 'review')['action'], 'retry')

    def test_provider_error_quoted_in_report_is_not_transport_failure(self):
        result = self.parse([{'type': 'result', 'subtype': 'success', 'is_error': False,
                             'result': json.dumps({'reason': '[API Error: 413 length limit exceeded]'})}])
        self.assertTrue(result['ok'])
        self.assertIsNone(result['provider_failure'])

    def test_provider_compression_failure_only_at_root(self):
        end = {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'done'}
        marker = 'compression_failed_api_error'
        for failure in (
            {'type': 'system', 'subtype': marker},
            {'type': 'error', 'error': {'code': marker}},
            dict(end, result='[API Error: compression_failed_api_error]'),
        ):
            with self.subTest(failure=failure):
                result = self.parse([failure, end])
                self.assertEqual('context-limit', result['provider_failure'])
                self.assertFalse(result['ok'])
        quote = '[API Error: HTTP 413] and compression_failed_api_error'
        result = self.parse([
            {'type': 'system', 'parent_call_id': 'child', 'subtype': marker},
            {'type': 'assistant', 'parent_tool_use_id': 'child',
             'message': {'content': [{'type': 'text', 'text': '[API Error: HTTP 413]'}]}},
            {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 'read', 'content': quote}]}},
            dict(end, result='Quoted in the document: ' + quote),
        ])
        self.assertTrue(result['ok'])
        self.assertIsNone(result['provider_failure'])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cli = self.root / "cli.py"

    def fake(self, code):
        self.cli.write_text("import json,sys,os,time,subprocess\n" + code, encoding='utf-8')
        return [sys.executable, str(self.cli)]

    def run_cli(self, code, **kwargs):
        return run_session(self.fake(code), self.root, "Task `literal` $(literal)",
                           self.root / "logs", **kwargs)

    def parse(self, events, tail=""):
        path = self.root / "events.jsonl"
        path.write_text("".join(json.dumps(event) + "\n" for event in events) + tail, encoding='utf-8')
        return parse_events(path)

    def test_success_arguments_stdin_and_private_logs(self):
        result = self.run_cli('''
assert sys.stdin.read() == "Task `literal` $(literal)"
assert "stream-json" in sys.argv and "--safe-mode" not in sys.argv
print(json.dumps({"type":"system", "session_id":"s-1"}), flush=True)
print(json.dumps({"type":"result", "subtype":"success", "is_error":False,
                  "result":"done"}), flush=True)
''')
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["session_id"], "s-1")
        self.assertEqual(result["text"], "done")
        self.assertNotIn("process_interval_ns", result)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.root / "logs").stat().st_mode), 0o700)
            for name in ("prompt.txt", "stdout.jsonl", "stderr.log"):
                self.assertEqual(stat.S_IMODE((self.root / "logs" / name).stat().st_mode), 0o600)

    def test_silent_session_stops_with_preserved_activity(self):
        updates = []
        result = self.run_cli('time.sleep(30)', timeout_seconds=10,
                              idle_timeout_seconds=1, activity_callback=updates.append,
                              measure_process=True)
        interval = result['process_interval_ns']
        self.assertLess(*interval)
        self.assertEqual(interval, json.loads(json.dumps(interval)))
        self.assertTrue(result['idle_timeout'])
        self.assertTrue(result['timed_out'])
        self.assertFalse(result['ok'])
        self.assertTrue(updates)
        self.assertTrue((self.root/'logs/activity.json').is_file())

    def test_preflight_accepts_only_recovered_substitution_rejection(self):
        def call(identifier):
            return {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': identifier, 'name': 'run_shell_command'}]}}
        def response(identifier, error, body):
            return {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': identifier,
                 'is_error': error, 'content': body}]}}
        rejected = response('a', True, 'Shell security policy denied this command: '
                            'Reason: command_substitution')
        terminal = {'type': 'result', 'subtype': 'success'}
        events = [call('a'), rejected, call('b'), response('b', False, '/workspace'), terminal]
        result = self.parse(events)
        result['returncode'] = 0
        self.assertFalse(result['ok'])  # Execution/review policy is unchanged.
        self.assertTrue(preflight_session_ok(result))
        for key, value in [('timed_out', True), ('cancelled', True), ('returncode', 1),
                           ('permission_denials', [{}]), ('terminal_result', False)]:
            self.assertFalse(preflight_session_ok(dict(result, **{key: value})))
        for invalid in ([call('a'), rejected, terminal],
                        events[:-1] + [call('unfinished'), terminal],
                        events[:-1] + [response('b', True, 'other failure'), terminal],
                        events[:-1],
                        [call('b'), response('b', False, '/workspace'), call('a'), rejected, terminal]):
            failed = self.parse(invalid)
            failed['returncode'] = 0
            self.assertFalse(preflight_session_ok(failed))

    def test_tool_denial_overrules_successful_final_prose(self):
        result = self.parse([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "a", "name": "agent", "input": {"secret": "secret"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "a", "is_error": True,
                 "content": "non-interactive mode cannot prompt for confirmation"}]}},
            {"type": "result", "subtype": "success", "result": "Everything passed"},
        ])
        self.assertFalse(result["ok"])
        self.assertTrue(result["permission_denials"])
        self.assertEqual(result["tool_calls"], {"a": "agent"})
        self.assertNotIn("secret", str(result))

    def test_shell_security_policy_denial_classified_as_permission_blocker(self):
        for body in ("Inline execution blocked: shell.python3.wrapper",
                     "Shell syntax could not be validated: invalid_shell_projection"):
            result = self.parse([
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "x", "is_error": True,
                     "content": body}]}},
                {"type": "result", "subtype": "success"}])
            self.assertTrue(result["permission_denials"])

    def test_structured_permission_denials(self):
        result = self.parse([{"type": "result", "subtype": "success", "result": "done",
                              "permission_denials": [{"tool_name": "shell", "input": "secret"}]}])
        self.assertFalse(result["ok"])
        self.assertEqual(result["permission_denials"], [{"tool_name": "shell"}])

    def test_plan_recovers_from_unexecuted_shell_and_unknown_file_tool_together(self):
        from transport import plan_shell_refusal, review_diagnostic_errors

        refusal = ('Plan mode could not determine whether this shell command is read-only, '
                   'and no approval surface is available. The command was not run; Plan mode remains active.')
        typo = ('Tool "globl" not found in registry. Tools must use the exact names that are registered. '
                'Did you mean one of: "glob", "skill", "get_goal"?')
        events = [
            {'type':'assistant', 'message':{'content':[
                {'type':'tool_use','id':'shell','name':'run_shell_command'},
                {'type':'tool_use','id':'typo','name':'globl'}]}},
            {'type':'user', 'message':{'content':[
                {'type':'tool_result','tool_use_id':'shell','is_error':True,'content':refusal},
                {'type':'tool_result','tool_use_id':'typo','is_error':True,'content':typo}]}},
            {'type':'result','subtype':'success','permission_denials':[
                {'tool_use_id':'shell','tool_name':'run_shell_command'}]},
        ]
        def parsed():
            return {**self.parse(events), 'returncode':0}
        result = parsed()
        self.assertTrue(plan_shell_refusal(result))
        self.assertIn('tool-name', result['read_call_corrections'])
        self.assertIsNone(review_diagnostic_errors(result))
        events[1]['message']['content'][1]['content'] = 'Unknown runtime failure'
        self.assertFalse(plan_shell_refusal(parsed()))

    def test_plain_tool_failure_is_detected(self):
        result = self.parse([
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "x", "is_error": True,
                 "content": [{"type": "text", "text": "command failed"}]}]}},
            {"type": "result", "subtype": "success"},
        ])
        self.assertFalse(result["ok"])
        self.assertIn("returned an error", " ".join(result["errors"]))

    def test_missing_result_and_nested_child_result_do_not_pass(self):
        result = self.parse([
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
            {"type": "result", "parent_tool_use_id": "agent-call", "subtype": "success"},
        ])
        self.assertFalse(result["ok"])
        self.assertEqual(result["text"], "done")
        self.assertFalse(result["terminal_result"])

    def test_failure_and_ambiguous_result_do_not_pass(self):
        for terminal in ({"type": "result", "is_error": True},
                         {"type": "result", "subtype": "error_max_turns"},
                         {"type": "result", "result": "done"}):
            with self.subTest(terminal=terminal):
                self.assertFalse(self.parse([terminal])["ok"])

    def test_malformed_trailing_line_preserves_prior_result(self):
        result = self.parse([{"type": "result", "is_error": False, "result": "done"}], '{"type":')
        self.assertFalse(result["ok"])
        self.assertEqual(result["text"], "done")
        self.assertEqual(result["event_count"], 1)

    def test_nonzero_exit_overrules_success(self):
        result = self.run_cli('print(json.dumps({"type":"result","is_error":False})); sys.exit(7)')
        self.assertFalse(result["ok"])
        self.assertEqual(result["returncode"], 7)

    def test_timeout_preserves_stream(self):
        result = self.run_cli('''
print(json.dumps({"type":"system","session_id":"partial"}), flush=True)
time.sleep(10)
''', timeout_seconds=2)
        self.assertFalse(result["ok"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["session_id"], "partial")
        self.assertEqual(result["event_count"], 1)

    def test_cancellation(self):
        stop = threading.Event()
        def cancel_after_event():
            events = self.root / 'logs' / 'stdout.jsonl'
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if events.exists() and events.stat().st_size:
                    break
                time.sleep(.01)
            stop.set()
        watcher = threading.Thread(target=cancel_after_event)
        watcher.start()
        self.addCleanup(watcher.join, 11)
        result = self.run_cli('print(json.dumps({"type":"system"}),flush=True);time.sleep(10)',
                              stop_event=stop)
        self.assertFalse(result["ok"])
        self.assertTrue(result["cancelled"])
        self.assertEqual(result['event_count'], 1)

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_child_is_stopped_even_after_parent_exits(self):
        marker = self.root / "escaped.txt"
        child = f"import time,pathlib; time.sleep(1.5); pathlib.Path({str(marker)!r}).write_text('escaped')"
        result = self.run_cli(f'''
subprocess.Popen([sys.executable,"-c",{child!r}])
print(json.dumps({{"type":"result","is_error":False}}),flush=True)
''')
        self.assertTrue(result["ok"], result)
        time.sleep(1.6)
        self.assertFalse(marker.exists())

    def test_missing_cli_is_diagnostic_failure(self):
        result = run_session([str(self.root / "absent")], self.root, "task", self.root / "logs")
        self.assertFalse(result["ok"])
        self.assertTrue(any("Cannot start CLI" in error for error in result["errors"]))

    def test_existing_logs_are_not_overwritten(self):
        code = 'print(json.dumps({"type":"result","is_error":False}))'
        self.run_cli(code)
        before = (self.root / "logs" / "stdout.jsonl").read_bytes()
        with self.assertRaises(FileExistsError):
            self.run_cli(code)
        self.assertEqual((self.root / "logs" / "stdout.jsonl").read_bytes(), before)

    def test_environment_is_complete_not_overlay(self):
        os.environ["SDD_SHOULD_NOT_LEAK"] = "present"
        self.addCleanup(os.environ.pop, "SDD_SHOULD_NOT_LEAK", None)
        result = self.run_cli('''
assert os.environ['SDD_TEST_VALUE'] == 'value'
assert 'SDD_SHOULD_NOT_LEAK' not in os.environ
print(json.dumps({'type':'result','is_error':False}))
''', env={"SDD_TEST_VALUE": "value"})
        self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
