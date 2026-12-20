"""Only the selected copy's logical names may appear in exported read diagnostics."""

import json
import unittest
from pathlib import Path

from v2.copy_reads import CopyReads


class CopyReadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / 'private location'
        self.reads = CopyReads(self.root, ['one.md', 'd/й.md', 'summary.txt'])

    def call(self, ident, path, tool='read_file', **kwargs):
        self.reads.event(
            {
                'type': 'assistant',
                'message': {
                    'content': [
                        {
                            'type': 'tool_use',
                            'id': ident,
                            'name': tool,
                            'input': {'file_path': path, **kwargs},
                        }
                    ]
                },
            }
        )

    def result(self, ident, error=False, body='sensitive'):
        self.reads.event(
            {
                'type': 'user',
                'message': {
                    'content': [
                        {
                            'type': 'tool_result',
                            'tool_use_id': ident,
                            'is_error': error,
                            'content': body,
                        }
                    ]
                },
            }
        )

    def test_summary_requires_the_copy_path_and_nonempty_result(self):
        for path in ('/outside/summary.txt', '../summary.txt', 'dir/../summary.txt', None):
            self.call(str(len(self.reads.calls)), path)
            self.result(str(len(self.reads.calls) - 1))
        self.call('a', 'summary.txt')
        self.result('a', body='')
        self.call('b', 'summary.txt')
        self.result('b', True, 'permission denied')
        self.assertEqual('unobserved', self.reads.report('summary.txt')['summary_delivery'])
        self.call('c', str(self.root / 'summary.txt'))
        self.result('c')
        self.assertEqual('file', self.reads.report('summary.txt')['summary_delivery'])

    def test_unrelated_and_overlapping_calls_cannot_confirm_a_retry(self):
        self.call('a', 'one.md', limit=10)
        self.call('b', 'one.md', limit=10)
        self.result('a', True, 'Path must be absolute: sensitive')
        self.result('b')
        self.call('c', str(self.root / 'one.md'), limit=11)
        self.result('c')
        self.call('d', 'one.md', 'grep_search', limit=10)
        self.result('d')
        self.call('e', 'one.md', limit=10)
        self.result('e', body='')
        self.call('f', 'one.md', limit=10)
        self.result('f')
        self.result('f')
        report = self.reads.report(None)
        self.assertNotIn('later_result', report['read_failures'][0])
        self.call('g', str(self.root / 'one.md'), limit=10)
        self.result('g')
        item = self.reads.report(None)['read_failures'][0]
        self.assertEqual('g', item['later_result']['tool_use_id'])
        self.assertEqual('absolute_path_required', item['reason'])

    def test_diff_read_is_independent_of_summary_and_ignores_failed_or_ambiguous_calls(self):
        self.call('outside', '/outside/one.md')
        self.result('outside')
        self.call('summary', 'summary.txt')
        self.result('summary')
        self.call('search', 'one.md', 'grep_search')
        self.result('search')
        self.call('empty', 'one.md')
        self.result('empty', body='')
        self.call('dup', 'one.md')
        self.result('dup')
        self.result('dup')
        self.call('error', 'one.md')
        self.result('error', error=True)
        report = self.reads.report('summary.txt', 'one.md')
        self.assertFalse(report['diff_read_observed'])
        self.assertEqual('file', report['summary_delivery'])
        self.call('exact', str(self.root / 'one.md'))
        self.result('exact')
        self.assertTrue(self.reads.report(None, 'one.md')['diff_read_observed'])

    def test_error_categories_and_redaction(self):
        samples = [
            ('foo/unknown', 'read_file', 'private details', 'other'),
            ('/real/unknown', 'grep_search', 'ripgrep timed out', 'timeout'),
            ('../unknown', 'list_directory', 'permission denied', 'denied'),
            ('d/и\u0306.md', 'read_file', 'File not found: private details', 'not_found'),
        ]
        for i, (path, tool, body, _) in enumerate(samples):
            self.call(str(i), path, tool, pattern='private pattern')
            self.result(str(i), True, [{'text': body}])
        info = self.reads.report(None)
        self.assertEqual([s[-1] for s in samples], [r['reason'] for r in info['read_failures']])
        self.assertEqual([None, None, None, 'd/й.md'], [r['file'] for r in info['read_failures']])
        for forbidden in ('private', 'unknown', 'timed out'):
            self.assertNotIn(forbidden, json.dumps(info))
