"""Exercise GTK usage and conversation behavior through provider changes."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch

import gi
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk
from nexcli.app import ACTIVE_PROVIDERS, PROVIDERS, Window
from nexcli.local_state import LocalState
from nexcli.usage import UsageRow, UsageSnapshot


def pump(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return
        time.sleep(.004)
    raise AssertionError('GTK update timed out')


def texts(widget):
    result = []
    if isinstance(widget, Gtk.Label):
        result.append(widget.get_label())
    child = widget.get_first_child()
    while child:
        result.extend(texts(child))
        child = child.get_next_sibling()
    return result


class FakeCodex:
    def __init__(self):
        self.pending = []
        self.reads = []
        self.accounts = []

    def call(self, method, params=None, callback=None):
        if method == 'account/rateLimits/read':
            self.pending.append(callback)
        elif method == 'thread/read':
            self.reads.append(callback)
        elif method == 'account/read':
            self.accounts.append(callback)
        elif method == 'thread/list':
            callback({'data': []}, None)

    def close(self):
        pass


@unittest.skipUnless(Gdk.Display.get_default(), 'A GTK display is required')
class UsageUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='nexcli-usage-ui-')
        root = Path(self.temp.name)
        self.environ = patch.dict(os.environ, {'XDG_CONFIG_HOME': str(root / 'config'),
                                              'XDG_DATA_HOME': str(root / 'data'),
                                              'GROK_HOME': str(root / 'grok'),
                                              'CLAUDE_CONFIG_DIR': str(root / 'claude')})
        self.environ.start()
        Adw.init()
        self.app = Adw.Application(application_id='io.github.nexcli.UsageTest' + uuid.uuid4().hex, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.app.register(None)
        state = LocalState()
        state.settings.update(provider='gemini-api', language='en', connect_on_launch=False)
        self.window = Window(self.app, state)
        self.window.gemini_key = 'test-account-a'
        self.window.gemini_models = [('gemini-test', 'Gemini Test')]
        self.window.refresh_picks()
        self.present = patch.object(Adw.AlertDialog, 'present', lambda *_args: None)
        self.present.start()
        self.block_claude = threading.Event()
        self.block_grok = threading.Event()
        self.claude = patch('nexcli.app.ClaudeUsageAdapter.read', self.read_claude)
        self.grok = patch('nexcli.app.GrokUsageAdapter.read', self.read_grok)
        self.claude.start()
        self.grok.start()

    def tearDown(self):
        self.block_claude.set()
        self.block_grok.set()
        pump(lambda: not self.window.usage_pending)
        self.window.on_close(self.window)
        self.window.destroy()
        self.present.stop()
        self.claude.stop()
        self.grok.stop()
        self.environ.stop()
        self.temp.cleanup()

    def read_claude(self):
        self.block_claude.wait(2)
        return UsageSnapshot([UsageRow('Claude-only meter', 'Weekly', 31, resets_at=time.time() + 600)])

    def read_grok(self):
        self.block_grok.wait(2)
        return UsageSnapshot([UsageRow('Grok-only meter', 'Monthly', 62, resets_at=time.time() + 600)])

    def select(self, provider):
        self.window.provider.set_selected(ACTIVE_PROVIDERS.index(provider))
        self.assertEqual(self.window.chat.provider, provider)
        self.assertEqual(self.window.usage_dialog.get_body(), PROVIDERS[provider])

    def test_open_dialog_rapid_switches_delayed_response_and_cached_return(self):
        self.window.show_usage()
        self.assertIn('Project-wide quotas', '\n'.join(texts(self.window.usage_box)))
        self.select('claude')
        self.assertNotIn('Project-wide quotas', '\n'.join(texts(self.window.usage_box)))
        self.select('grok')
        self.select('claude')
        self.select('grok')
        self.block_grok.set()
        pump(lambda: 'Grok-only meter · Monthly' in texts(self.window.usage_box))
        self.block_claude.set()
        pump(lambda: not self.window.usage_pending)
        self.assertNotIn('Claude-only meter · Weekly', texts(self.window.usage_box))
        self.block_claude.clear()
        self.select('claude')
        self.assertIn('Claude-only meter · Weekly', texts(self.window.usage_box))
        self.assertIn('Loading account limits…', texts(self.window.usage_box))
        self.assertNotIn('Grok-only meter · Monthly', texts(self.window.usage_box))

    def test_codex_rpc_events_stale_expired_and_account_change(self):
        self.window.show_usage()
        client = FakeCodex()
        self.window.client = client
        self.window.ready = True
        self.window.account = {'type': 'chatgpt', 'email': 'a@example.test'}
        self.select('codex')
        client.pending.pop()({'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 25, 'windowDurationMins': 300, 'resetsAt': time.time() + 120}}}, None)
        self.assertIn('75% left', texts(self.window.usage_box))
        self.window.on_event('account/rateLimits/updated', {'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 50, 'resetsAt': time.time() + 120}}})
        self.assertIn('50% left', texts(self.window.usage_box))
        key = self.window.usage_key()
        self.window.usage_snapshots[key].updated -= 300
        self.window.render_usage()
        self.assertTrue(any('Stale cached usage' in value for value in texts(self.window.usage_box)))
        self.window.usage_snapshots[key].rows[0].resets_at = time.time() - 1
        self.window.render_usage()
        self.assertNotIn('50% left', texts(self.window.usage_box))
        self.assertIn('Reset reached; awaiting updated usage.', texts(self.window.usage_box))
        self.window.refresh_usage()
        delayed = client.pending.pop()
        self.window.account = {'type': 'chatgpt', 'email': 'b@example.test'}
        self.window.update_usage_provider()
        self.assertNotIn('50% left', texts(self.window.usage_box))
        delayed({'rateLimits': {'primary': {'usedPercent': 99}}}, None)
        self.assertNotIn('1% left', texts(self.window.usage_box))
        client.pending.pop()(None, {'message': 'Sign in required'})
        self.assertIn('Unavailable', texts(self.window.usage_box))
        self.assertIn('Sign in required', texts(self.window.usage_box))

    def test_cli_auth_change_and_failure_discards_old_cache(self):
        self.block_claude.set()
        self.window.show_usage()
        self.select('claude')
        pump(lambda: 'Claude-only meter · Weekly' in texts(self.window.usage_box))
        self.block_claude.clear()
        directory = Path(os.environ['CLAUDE_CONFIG_DIR'])
        directory.mkdir()
        (directory / '.credentials.json').write_text('{"account":"new"}')
        with patch('nexcli.app.ClaudeUsageAdapter.read', side_effect=RuntimeError('Sign in required')):
            self.window.usage_tick()
            self.assertNotIn('Claude-only meter · Weekly', texts(self.window.usage_box))
            pump(lambda: not self.window.usage_pending)
        self.assertIn('Sign in required', texts(self.window.usage_box))
        self.assertIn('Unavailable', texts(self.window.usage_box))

    def test_codex_reopens_pending_history_after_disconnect(self):
        window = self.window
        first = FakeCodex()
        window.client = first
        window.ready = True
        window.open_chat('codex', 'pending-thread', 'Pending', '')
        chat = window.chat
        self.assertTrue(chat.loading)
        window.open_chat('codex', 'pending-thread', 'Pending', '')
        self.assertEqual(len(first.reads), 1)
        window.disconnected('')
        window.new_chat('gemini-api')
        second = FakeCodex()
        window.client = second
        window.ready = True
        window.open_chat('codex', 'pending-thread', 'Pending', '')
        self.assertEqual(len(second.reads), 1)
        first.reads[0]({'thread': {'name': 'Stale'}}, None)
        self.assertTrue(chat.loading)
        second.reads[0]({'thread': {'name': 'Restored'}}, None)
        self.assertFalse(chat.loading)
        self.assertEqual(chat.title, 'Restored')

    def test_codex_account_update_ignores_unattributed_quota(self):
        window = self.window
        client = FakeCodex()
        window.client = client
        window.ready = True
        window.account = {'type': 'chatgpt', 'email': 'previous@example.test'}
        key = window.usage_key('codex')
        window.refresh_usage()
        stale = client.pending.pop()
        window.on_event('account/updated', {})
        limits = {'limitId': 'codex', 'primary': {'usedPercent': 90}}
        window.on_event('account/rateLimits/updated', {'rateLimits': limits})
        stale({'rateLimits': limits}, None)
        self.assertNotIn(key, window.usage_snapshots)
        client.accounts.pop()({'account': {'type': 'chatgpt', 'email': 'next@example.test'}}, None)
        client.pending.pop()({'rateLimits': limits}, None)
        self.assertIn(window.usage_key('codex'), window.usage_snapshots)

    def test_account_change_discards_previous_codex_history_and_pagination(self):
        requests = []

        class DelayedHistory(FakeCodex):
            def call(self, method, params=None, callback=None):
                if method == 'thread/list':
                    requests.append((params, callback))
                else:
                    super().call(method, params, callback)

        window = self.window
        client = window.client = DelayedHistory()
        window.account = {'type': 'chatgpt', 'email': 'old@example.test'}
        window.ready = window.account_checked = True
        window.recent = [{'id': 'cached-old', 'name': 'Cached old thread'}]
        window.next_cursor = 'old-page'
        window.refresh_recent()
        _, old_result = requests.pop()
        window.on_event('account/updated', {})
        old_result({'data': [{'id': 'late-old', 'name': 'Late old thread'}], 'nextCursor': 'late-page'}, None)
        self.assertEqual(window.recent, [])
        self.assertIsNone(window.next_cursor)
        window.refresh_recent(more=True)
        self.assertEqual(requests, [])
        client.accounts.pop()({'account': {'type': 'chatgpt', 'email': 'new@example.test'}}, None)
        params, new_result = requests.pop()
        self.assertTrue(params['currentAccountOnly'])
        self.assertNotIn('cursor', params)
        new_result({'data': [{'id': 'new', 'name': 'Current thread'}]}, None)
        self.assertEqual([row['id'] for row in window.recent], ['new'])
        client.pending.pop()({'rateLimits': {}}, None)

    def test_project_filter_updates_recent_chats_before_codex_replies(self):
        window = self.window
        client = window.client = Mock()
        window.account = {'type': 'chatgpt', 'email': 'test@example.test'}
        window.ready = window.account_checked = True
        window.recent = [{'id': 'old', 'name': 'Unfiltered Codex chat'}]
        window.next_cursor = 'unfiltered-page'
        window.state.history['gemini'] = {'provider': 'gemini-api', 'title': 'Other project chat',
                                          'cwd': str(Path(self.temp.name) / 'other'), 'updated': 1}
        window.prefs['all_projects'] = True
        window.render_recent()
        self.assertIn('Other project chat', texts(window.history))
        window.prefs['all_projects'] = False
        window.refresh_recent()
        self.assertNotIn('Other project chat', texts(window.history))
        self.assertNotIn('Unfiltered Codex chat', texts(window.history))
        self.assertNotIn('Load more', texts(window.history))
        _, params, reply = client.call.call_args.args
        self.assertEqual(params['cwd'], str(window.state.workspace_path('codex')))
        reply(None, {'message': 'Could not list chats'})
        self.assertNotIn('Other project chat', texts(window.history))

    def test_stop_remains_available_after_switching_providers(self):
        window = self.window
        release = threading.Event()

        def send(*_args, **_kwargs):
            release.wait(2)
            return {'status': 'interrupted'}

        with patch('nexcli.app.GeminiApiProvider.send', side_effect=send), \
                patch('nexcli.app.GeminiApiProvider.stop', side_effect=release.set) as stop:
            window.input.get_buffer().set_text('Test message')
            window.send_turn()
            self.assertIsNotNone(window.running)
            window.provider.set_selected(ACTIVE_PROVIDERS.index('claude'))
            try:
                self.assertEqual(window.chat.provider, 'claude')
                self.assertTrue(window.stop.get_visible())
                self.assertTrue(window.stop.get_sensitive())
                window.stop.emit('clicked')
                stop.assert_called_once()
            finally:
                release.set()
                pump(lambda: window.running is None)
            self.assertFalse(window.stop.get_visible())

    def test_antigravity_models_chat_and_usage_through_cli(self):
        fake = Path(self.temp.name) / 'agy'
        fake.write_text('''#!/usr/bin/python3
import json
import sys
from datetime import datetime, timedelta, timezone

args = sys.argv[1:]
def emit(event):
    print(json.dumps(event), flush=True)

if args == ['models']:
    print('test-model-high\\tTest Model (High)')
    print('test-model-low\\tTest Model (Low)')
elif args == ['usage', '--json']:
    reset = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    emit({'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': [
        {'name': 'Test Antigravity group', 'buckets': [
            {'window': 'weekly', 'remaining_fraction': .68, 'reset_time': reset}]}]}}})
else:
    request = json.loads(sys.stdin.readline())
    assert request['event'] == 'user'
    assert '--model=test-model-low' in args
    assert '--disable-slash-commands' in args
    assert '--dangerously-skip-permissions' not in args
    if 'follow-up' in request['message']['content'][0]['text']:
        assert '--conversation=antigravity-session-test' in args
    emit({'event': 'step_update', 'step_update': {
        'step_type': 'agent_response', 'text_delta': 'Streaming'}})
    emit({'event': 'result', 'result': {'status': 'SUCCESS',
        'conversation_id': 'antigravity-session-test', 'response': 'Antigravity answer'}})
''')
        fake.chmod(0o700)
        self.window.prefs['commands']['antigravity'] = str(fake)
        self.window.prefs['picks']['antigravity'] = {'model': 'test-model', 'effort': 'low'}
        self.window.state.set_project('antigravity', str(fake.parent))
        self.window.show_usage()
        self.select('antigravity')
        self.window.input.get_buffer().set_text('first question')
        self.assertFalse(self.window.send.get_sensitive())
        pump(lambda: self.window.send.get_sensitive() and '68% left' in texts(self.window.usage_box))
        self.assertEqual(self.window.current_model(), 'test-model')
        self.assertIn('Test Antigravity group · Weekly', texts(self.window.usage_box))
        self.assertTrue(any(item.startswith('Resets in') for item in texts(self.window.usage_box)))
        self.window.model.set_selected(self.window.model_ids.index('test-model'))
        self.window.effort.set_selected(self.window.effort_ids.index('low'))
        for prompt in ('first question', 'follow-up'):
            self.window.input.get_buffer().set_text(prompt)
            self.window.send_turn()
            pump(lambda: self.window.running is None)
            self.assertEqual(self.window.chat.messages[-1]['text'], 'Antigravity answer')
        self.assertEqual(LocalState().history[self.window.chat.id]['session'], 'antigravity-session-test')
        self.select('gemini-api')
        self.assertNotIn('68% left', texts(self.window.usage_box))

    def test_switching_providers_and_delayed_picker_keep_folders_separate(self):
        window = self.window
        root = Path(self.temp.name)
        codex, gemini, replacement, original = [root / name for name in ('codex', 'gemini', 'replacement', 'original')]
        for folder in (codex, gemini, replacement, original):
            folder.mkdir()
        window.state.set_project('codex', str(codex))
        window.state.set_project('gemini-api', str(gemini))
        window.new_chat('codex')
        self.assertEqual(window.project.get_tooltip_text(), str(codex))

        dialog = Mock()
        dialog.select_folder_finish.return_value = Gio.File.new_for_path(str(replacement))
        with patch('nexcli.app.Gtk.FileDialog', return_value=dialog):
            window.choose_project()
        self.assertEqual(dialog.set_initial_folder.call_args.args[0].get_path(), str(codex))
        window.provider.set_selected(ACTIVE_PROVIDERS.index('gemini-api'))
        dialog.select_folder.call_args.args[-1](dialog, None)
        self.assertEqual(window.state.project_for('codex'), str(replacement))
        self.assertEqual(window.project.get_tooltip_text(), str(gemini))

        with patch.object(window, 'send_provider') as send:
            window.input.get_buffer().set_text('New chat test')
            window.send_turn()
            self.assertEqual(send.call_args.args[0].cwd, str(gemini))
            window.finish(window.chat)

        window.state.history['saved'] = {'provider': 'gemini-api', 'cwd': str(original),
                                         'title': 'Existing chat', 'messages': [], 'updated': 0}
        window.open_chat('gemini-api', 'saved', 'Existing chat', str(original))
        self.assertEqual(window.project.get_tooltip_text(), str(original))
        with patch.object(window, 'send_provider') as send:
            window.input.get_buffer().set_text('Follow-up test')
            window.send_turn()
            self.assertEqual(send.call_args.args[0].cwd, str(original))
            window.finish(window.chat)

    def test_gemini_account_isolation_and_live_countdown(self):
        self.window.show_usage()
        key = self.window.usage_key()
        ledger = self.window.gemini_usage[key[1]]
        ledger.record({'type': 'usage_request', 'request_id': 'one', 'at': time.time(), 'model': 'gemini-test'})
        self.window.usage_tick()
        self.assertIn('Used 1 · Maximum Unavailable', texts(self.window.usage_box))
        before = [value for value in texts(self.window.usage_box) if value.startswith('Resets in')]
        pump(lambda: [value for value in texts(self.window.usage_box) if value.startswith('Resets in')] != before, timeout=3)
        self.window.gemini_key = 'test-account-b'
        self.window.update_usage_provider()
        self.assertNotIn('Used 1 · Maximum Unavailable', texts(self.window.usage_box))
        self.assertIn('Used 0 · Maximum Unavailable', texts(self.window.usage_box))
        self.assertNotEqual(key, self.window.usage_key())


if __name__ == '__main__':
    unittest.main()
