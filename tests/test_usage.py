"""Quota parsing, read-only CLI boundaries, and local observation regressions."""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from nexcli.antigravity_models import parse_models
from nexcli.antigravity_usage import AntigravityUsageAdapter
from nexcli.i18n import set_language
from nexcli.local_state import LocalState
from nexcli.gemini_api import GeminiApiError, GeminiApiProvider
from nexcli.usage import (ClaudeUsageAdapter, CodexUsageAdapter, GeminiUsageAdapter,
                          GrokUsageAdapter, cli_context, cli_read, timestamp)


class UsageTests(unittest.TestCase):
    def setUp(self):
        set_language('en')

    def test_codex_windows_and_model_limits(self):
        payload = {'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 31, 'windowDurationMins': 300, 'resetsAt': 2000000000}},
                   'rateLimitsByLimitId': {'model': {'limitName': 'Model limit', 'secondary': {'usedPercent': 60, 'windowDurationMins': 10080}}}}
        rows = CodexUsageAdapter.parse(payload).rows
        self.assertEqual([(r.name, r.period, r.remaining) for r in rows], [('Model limit', 'Weekly', 40), ('codex', '5-hour', 69)])
        self.assertEqual(rows[1].resets_at, 2000000000)
        self.assertIsNone(rows[0].resets_at)

    def test_codex_unknown_values_are_unavailable(self):
        row = CodexUsageAdapter.parse({'rateLimits': {'primary': {'usedPercent': float('nan')}}}).rows[0]
        self.assertIsNone(row.remaining)
        self.assertEqual(CodexUsageAdapter.parse({}).rows, [])

    def test_sparse_codex_update_preserves_other_windows_and_limits(self):
        previous = {'rateLimits': {'limitId': 'codex', 'limitName': 'Main',
                                  'primary': {'usedPercent': 5, 'windowDurationMins': 300, 'resetsAt': 2000000000},
                                  'secondary': {'usedPercent': 20, 'windowDurationMins': 10080}}}
        model = CodexUsageAdapter.merge(previous, {'limitId': 'model', 'primary': {'usedPercent': 40}})
        self.assertEqual(len(CodexUsageAdapter.parse(model).rows), 3)
        updated = CodexUsageAdapter.merge(model, {'limitId': 'codex', 'limitName': None,
                                                'primary': {'usedPercent': 10, 'resetsAt': None}, 'secondary': None})
        rows = CodexUsageAdapter.parse(updated).rows
        self.assertIn(('Main', '5-hour', 90, 2000000000),
                      [(row.name, row.period, row.remaining, row.resets_at) for row in rows])
        self.assertIn(('Main', 'Weekly', 80), [(row.name, row.period, row.remaining) for row in rows])
        self.assertEqual(len(rows), 3)

    def test_blocked_gemini_frame_does_not_publish_text(self):
        event = {'candidates': [{'finishReason': 'SAFETY',
                                 'content': {'parts': [{'text': 'suppressed response'}]}}]}
        chunks, events = [], []
        with self.assertRaises(GeminiApiError):
            GeminiApiProvider._receive(event, chunks, events.append)
        self.assertEqual((chunks, events), ([], []))

    def test_nullable_local_settings_preserve_unrelated_settings(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'XDG_CONFIG_HOME': directory, 'XDG_DATA_HOME': directory}):
            config = Path(directory) / 'nexcli' / 'settings.json'
            LocalState.write(config, {'picks': None, 'commands': {'codex': None, 'grok': 'grok'}, 'language': 'tr'})
            state = LocalState()
            self.assertEqual(state.settings['picks'], {})
            self.assertEqual(state.settings['commands'], {'grok': 'grok'})
            self.assertEqual(state.settings['language'], 'tr')
            self.assertIsNone(json.loads(config.read_text())['picks'])

    def test_claude_report_preserves_all_server_meters(self):
        report = {'rate_limits': {'limits': [
            {'kind': 'session', 'percent': 20, 'resets_at': '2030-01-01T12:00:00Z'},
            {'kind': 'weekly_all', 'percent': 45, 'resets_at': None},
            {'kind': 'weekly_scoped', 'percent': 90, 'scope': {'model': {'display_name': 'Sonnet'}}}],
            'extra_usage': {'used_credits': 1234, 'monthly_limit': 9999}}}
        rows = ClaudeUsageAdapter.parse(report).rows
        self.assertEqual([(r.period, r.remaining) for r in rows], [('5-hour session', 80), ('Weekly', 55), ('Weekly', 10)])
        self.assertEqual(rows[2].name, 'Sonnet')
        self.assertIsNotNone(rows[0].resets_at)
        self.assertEqual(ClaudeUsageAdapter.parse({'rate_limits': None}).rows, [])
        self.assertNotIn('credits', repr(rows))

    def test_grok_uses_reported_period_and_never_guesses_a_reset(self):
        for period, label in [('weekly', 'Weekly'), ('monthly', 'Monthly'), (None, 'Current window')]:
            row = GrokUsageAdapter.parse({'status': 'ok', 'period': period, 'usedPercent': 0}).rows[0]
            self.assertEqual(row.period, label)
            self.assertEqual(row.remaining, 100)
            self.assertIsNone(row.resets_at)
        row = GrokUsageAdapter.parse({'status': 'ok', 'period': 'weekly'}).rows[0]
        self.assertIsNone(row.remaining)
        with self.assertRaises(RuntimeError):
            GrokUsageAdapter.parse({'status': 'unauthenticated'})

    def test_antigravity_lists_native_effort_variants(self):
        models = parse_models('Fetching available models...\n'
                              'test-model-high\tTest Model (High)\n'
                              'test-model-xhigh  Test Model (XHigh)\n'
                              'other-model\tOther Model\n')
        entry = models['test-model']
        self.assertEqual(entry['displayName'], 'Test Model')
        self.assertEqual(entry['nativeModel'], 'test-model-high')
        self.assertEqual(entry['variants'], {'high': 'test-model-high', 'xhigh': 'test-model-xhigh'})
        self.assertEqual(models['other-model']['supportedReasoningEfforts'], [])

    def test_antigravity_official_usage_command_and_returned_windows(self):
        report = {'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': [
            {'name': 'Gemini Models', 'buckets': [
                {'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': .45,
                 'reset_time': '2030-01-01T12:00:00Z'},
                {'id': 'gemini-five-hour', 'window': 'five_hour', 'remaining_amount': 12}]},
        ]}}}
        with patch('nexcli.antigravity_usage.resolve_antigravity', return_value='/fake/agy'), \
                patch('nexcli.antigravity_usage.cli_read', return_value=json.dumps(report)) as read:
            rows = AntigravityUsageAdapter().read().rows
        self.assertEqual(read.call_args.args[0], ['/fake/agy', 'usage', '--json'])
        self.assertEqual(rows[0].remaining, 45)
        self.assertEqual(rows[0].period, 'Weekly')
        self.assertEqual(rows[0].resets_at, 1893499200)
        self.assertEqual(rows[1].remaining_count, 12)
        self.assertIsNone(rows[1].remaining)
        self.assertIsNone(rows[1].resets_at)

    def test_gemini_local_model_scope_missing_tokens_and_daily_reset(self):
        now = dt.datetime(2030, 6, 1, 12, tzinfo=dt.timezone.utc).timestamp()
        adapter = GeminiUsageAdapter()
        adapter.record({'type': 'usage_request', 'request_id': 'a', 'at': now - 20, 'model': 'model-a'})
        adapter.record({'type': 'usage_observation', 'request_id': 'a', 'usage': {'promptTokenCount': 12, 'totalTokenCount': 20}})
        adapter.record({'type': 'usage_request', 'request_id': 'b', 'at': now - 10, 'model': 'model-b'})
        rows = adapter.read('model-a', now).rows
        self.assertEqual([r.used for r in rows[:4]], [1, 12, 1, 20])
        self.assertTrue(all(r.local and r.maximum is None for r in rows[:4]))
        self.assertIsNone(rows[-1].used)
        self.assertIsNone(adapter.read('model-b', now).rows[1].used)
        reset = dt.datetime.fromtimestamp(rows[2].resets_at, ZoneInfo('America/Los_Angeles'))
        self.assertEqual((reset.hour, reset.minute), (0, 0))
        self.assertEqual(adapter.read('model-a', now + 61).rows[0].used, 0)
        self.assertEqual(adapter.read('model-a', rows[2].resets_at + 1).rows[2].used, 0)

    def test_gemini_pacific_midnight_observes_dst(self):
        pacific = ZoneInfo('America/Los_Angeles')
        for day, expected_hours in [(dt.date(2030, 3, 10), 23), (dt.date(2030, 11, 3), 25)]:
            start = dt.datetime.combine(day, dt.time(), pacific).timestamp()
            reset = GeminiUsageAdapter().read('model', start + 1).rows[2].resets_at
            self.assertEqual((reset - start) / 3600, expected_hours)

    def test_timestamp_rejects_unknown_and_non_finite(self):
        for value in (None, True, float('nan'), float('inf'), -1, 'bad', '2030-01-01'):
            self.assertIsNone(timestamp(value))

    def test_gemini_chat_observations_without_monitoring_requests(self):
        from nexcli.gemini_api import GeminiApiProvider
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        class Connection:
            sock = None

            def __init__(self):
                self.calls = []

            def connect(self):
                pass

            def request(self, *args, **kwargs):
                self.calls.append(args)

            def getresponse(self):
                return Response()

            def close(self):
                pass

        connection = Connection()
        events = []
        payload = {'usageMetadata': {'promptTokenCount': 12, 'totalTokenCount': 16},
                   'candidates': [{'content': {'parts': [{'text': 'answer'}]}, 'finishReason': 'STOP'}]}
        with patch('nexcli.gemini_api._connection', return_value=connection), patch('nexcli.gemini_api._events', return_value=iter([payload])):
            GeminiApiProvider('test-key', [('gemini-test', 'Test')]).send('user request', '.', on_event=events.append)
        self.assertEqual(len(connection.calls), 1)
        self.assertEqual(connection.calls[0][0], 'POST')
        self.assertEqual([event['type'] for event in events], ['usage_request', 'text', 'usage_observation'])
        ledger = GeminiUsageAdapter()
        for event in events:
            if event['type'].startswith('usage_'):
                ledger.record(event)
        with patch('nexcli.gemini_api._connection', side_effect=AssertionError('Monitoring must not generate requests')):
            rows = ledger.read('gemini-test').rows
        self.assertEqual([row.used for row in rows[:4]], [1, 12, 1, 16])

    def test_account_context_changes_with_credentials(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'GROK_HOME': directory}):
            first = cli_context('grok', 'grok')
            Path(directory, 'auth.json').write_text('{"account":"a"}')
            second = cli_context('grok', 'grok')
            Path(directory, 'auth.json').write_text('{"account":"another"}')
            third = cli_context('grok', 'grok')
            self.assertEqual(len({first, second, third}), 3)

    def test_claude_safe_cli_and_no_model_prompt(self):
        report = {'rate_limits': {'limits': [{'kind': 'session', 'percent': 12}]}}
        auth = json.dumps({'loggedIn': True, 'email': 'a@example.test'})
        outputs = ['2.1.346 (Claude Code)', '--safe-mode --no-session-persistence', auth,
                   json.dumps({'type': 'assistant', 'usage_report': report}), auth]
        with patch('nexcli.usage.shutil.which', return_value='/fake/claude'), patch('nexcli.usage.cli_read', side_effect=outputs) as read:
            self.assertEqual(ClaudeUsageAdapter().read().rows[0].remaining, 88)
            command = read.call_args_list[3].args[0]
            self.assertIn('/usage', command)
            self.assertIn('--safe-mode', command)
            self.assertIn('--no-session-persistence', command)
            self.assertNotIn('--bare', command)
        with patch('nexcli.usage.shutil.which', return_value='/fake/claude'), patch('nexcli.usage.cli_read', return_value='2.1.100') as read:
            with self.assertRaises(RuntimeError):
                ClaudeUsageAdapter().read()
            self.assertEqual(read.call_count, 1)

    def test_claude_auth_failure_and_mid_query_account_change(self):
        with patch('nexcli.usage.shutil.which', return_value='/fake/claude'), patch('nexcli.usage.cli_read', side_effect=['2.1.346', '--safe-mode', '{"loggedIn":false}']) as read:
            with self.assertRaises(RuntimeError):
                ClaudeUsageAdapter().read()
            self.assertEqual(read.call_count, 3)
        with patch('nexcli.usage.shutil.which', return_value='/fake/claude'), patch('nexcli.usage.cli_read', side_effect=['2.1.346', '--safe-mode', '{"loggedIn":true,"email":"a"}', '{"usage_report":{}}', '{"loggedIn":true,"email":"b"}']):
            with self.assertRaisesRegex(RuntimeError, 'account changed'):
                ClaudeUsageAdapter().read()

    def test_real_subprocess_timeout_and_error_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory, 'grok')
            fake.write_text('#!/usr/bin/python3\nimport sys,time\nif "wait" in sys.argv: time.sleep(30)\nelse: print("https://private-billing.example/secret",file=sys.stderr);sys.exit(1)\n')
            fake.chmod(0o700)
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                cli_read([str(fake), 'wait'], timeout=.1)
            with self.assertRaises(RuntimeError) as raised:
                cli_read([str(fake)])
            self.assertNotIn('https://', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
