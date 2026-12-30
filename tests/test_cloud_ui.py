"""Exercise the real NexCLI sidebar, chat view and composer without remote writes."""

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from nexcli.app import Adw, Gdk, Gio, GLib, Window
from nexcli.cloud import CLOUD, CloudClient
from nexcli.local_state import LocalState


class ScriptedCloud(CloudClient):
    def __init__(self):
        super().__init__("unused", lambda f, *a: f(*a), Mock(), Mock())
        self._ready = True
        self.requests = []

    def call(self, method, params=None, callback=None):
        self.requests.append((method, params, callback))

    def reply(self, method, result=None, error=None):
        name, params, callback = self.requests.pop(0)
        if method != name:
            raise AssertionError(f"Expected {method}, got {name}")
        callback(result, error)
        return params


def history(text="Original reply"):
    return {"data": [
        {"turnId": "t", "item": {"type": "agentMessage", "id": "a", "text": text}},
        {"turnId": "t", "item": {"type": "userMessage", "id": "u",
                                "content": [{"type": "text", "text": "Previous message"}]}},
    ], "nextCursor": "older"}


def wait_for(condition):
    deadline = time.monotonic() + 5
    context = GLib.MainContext.default()
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for a Cloud response")
        context.iteration(False)
        time.sleep(0.002)


@unittest.skipUnless(Gdk.Display.get_default(), "A GTK display is required")
class CloudWindowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": temp.name + "/config",
                                      "XDG_DATA_HOME": temp.name + "/data"})
        env.start()
        self.addCleanup(env.stop)
        Adw.init()
        self.app = Adw.Application(application_id="io.github.nexcli.CloudTest" + uuid.uuid4().hex,
                                   flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.app.register(None)
        state = LocalState()
        state.settings["language"] = "en"
        self.w = Window(self.app, state)
        self.w.client = Mock()
        self.w.ready = self.w.account_checked = True
        self.w.account = {"type": "chatgpt"}
        self.w.cloud_scope = ("owner", "personal")
        self.cloud = self.w.cloud = ScriptedCloud()
        self.cloud.rows = [{"name": "In Cloud", "id": "same", "updatedAt": 10}]
        self.w.recent = [{"name": "On device", "id": "same", "updatedAt": 9, "cwd": "/tmp"}]
        self.w.render_recent()
        self.addCleanup(self.w.destroy)
        self.addCleanup(self.w.on_close, self.w)

    def open_existing(self):
        self.w.history_filters["cloud"].set_active(True)
        row = self.w.history.get_first_child()
        self.assertIn("In Cloud", row.get_tooltip_text())
        self.assertIsNone(row.get_next_sibling())
        row.emit("clicked")
        self.assertEqual(self.w.chat.provider, CLOUD)
        self.assertTrue(self.w.chat.loading)
        params = self.cloud.reply("thread/items/list", history())
        self.assertEqual(params["threadId"], "same")
        self.assertEqual([m["text"] for m in self.w.chat.messages], ["Previous message", "Original reply"])
        self.assertFalse(self.w.project.get_visible())
        self.assertFalse(self.w.access.get_visible())
        self.assertFalse(self.cloud.requests)
        return self.w.chat

    def send_text(self, text="Follow up"):
        self.w.input.get_buffer().set_text(text)
        self.assertTrue(self.w.send.get_sensitive())
        self.w.send.emit("clicked")
        self.assertFalse(self.w.send.get_sensitive())

    def test_sidebar_resume_reply_and_switch_while_streaming(self):
        chat = self.open_existing()
        self.send_text()
        params = self.cloud.reply("thread/resume", {"thread": {"id": "same"}})
        self.assertEqual(params, {"threadId": "same", "excludeTurns": True})
        self.assertEqual(chat.draft, "Follow up")
        params = self.cloud.reply("turn/start", {"turn": {"status": "inProgress", "id": "new"}})
        self.assertEqual(params["threadId"], "same")
        self.assertEqual(params["input"][0]["text"], "Follow up")
        self.assertEqual(chat.draft, "")
        self.assertEqual(chat.messages[-1]["role"], "user")
        self.w.history_filters["local"].set_active(True)
        self.w.history.get_first_child().emit("clicked")
        self.assertEqual(self.w.chat.provider, "codex")
        self.assertIsNot(self.w.chat, chat)
        event = {"threadId": "same", "turnId": "new", "itemId": "response", "delta": "Yes"}
        self.w.on_event("item/agentMessage/delta", event)
        self.w.on_cloud_event("item/agentMessage/delta", {**event, "turnId": "stale"})
        self.assertEqual(chat.messages[-1]["role"], "user")
        self.w.on_cloud_event("item/agentMessage/delta", event)
        self.w.on_cloud_event("item/completed", {**event, "item": {
            "id": "response", "type": "agentMessage", "text": "Yes, done."}})
        self.w.on_cloud_event("turn/completed", {"threadId": "same", "turn": {"id": "new", "status": "completed"}})
        self.assertIsNone(self.w.running)
        self.assertEqual(chat.messages[-1]["text"], "Yes, done.")
        self.assertEqual(len(chat.messages), 4)
        self.assertFalse(self.w.chat.messages)
        self.assertFalse(self.w.state.history)
        self.assertFalse(self.w.state.history_file.exists())
        self.assertNotIn("Follow up", self.w.state.config_file.read_text())
        self.assertNotIn("turn/start", [call.args[0] for call in self.w.client.call.call_args_list])

    def test_new_cloud_chat_then_cancel_targets_only_cloud(self):
        self.w.new_chat(CLOUD)
        self.assertFalse(self.cloud.requests)
        self.send_text()
        params = self.cloud.reply("thread/start", {"thread": {"id": "fresh"}})
        self.assertEqual(params, {"serviceName": "codex_cloud"})
        self.cloud.reply("turn/start", {"turn": {"id": "test-turn", "status": "inProgress"}})
        self.assertEqual(self.w.chat.id, "fresh")
        self.assertEqual(self.cloud.rows[0]["id"], "fresh")
        self.w.stop.emit("clicked")
        params = self.cloud.reply("turn/interrupt", {})
        self.assertEqual(params, {"threadId": "fresh", "turnId": "test-turn"})
        self.w.on_cloud_event("turn/completed", {"threadId": "fresh", "turn": {
            "id": "test-turn", "status": "interrupted"}})
        self.assertIsNone(self.w.running)
        self.assertFalse(self.w.state.history)

    def test_older_messages_and_draft_survive_refresh(self):
        chat = self.open_existing()
        self.w.input.get_buffer().set_text("Draft")
        self.w.load_earlier()
        params = self.cloud.reply("thread/items/list", {"data": [
            history()["data"][1], {"item": {"type": "agentMessage", "text": "First", "id": "before"}}]})
        self.assertEqual(params["cursor"], "older")
        self.assertEqual([m["id"] for m in chat.messages], ["before", "u", "a"])
        self.assertIsNone(chat.older_cursor)
        self.w.refresh_chats()
        self.cloud.reply("thread/list", {"data": self.cloud.rows})
        self.cloud.reply("thread/items/list", history("From another device"))
        self.assertEqual(chat.messages[-1]["text"], "From another device")
        self.assertEqual(chat.draft, "Draft")

    def test_session_mismatch_and_busy_chat_do_not_send(self):
        chat = self.open_existing()
        for thread in ({"id": "wrong"}, {"id": "same", "status": {"type": "active"}},
                       {"id": "same", "canAcceptDirectInput": False}):
            self.send_text()
            self.cloud.reply("thread/resume", {"thread": thread})
            self.assertIsNone(self.w.running)
            self.assertEqual(chat.draft, "Follow up")
            self.assertEqual(chat.id, "same")
            self.cloud.reply("thread/list", {"data": self.cloud.rows})
            self.assertFalse(self.cloud.requests)

    def test_uncertain_send_never_retried(self):
        chat = self.open_existing()
        self.send_text()
        self.cloud.reply("thread/resume", {"thread": {"id": chat.id}})
        self.cloud.reply("turn/start", error={"code": -32000, "message": "host disconnected"})
        self.assertEqual(chat.draft, "Follow up")
        self.assertFalse(self.w.send.get_sensitive())
        self.assertTrue(chat.read_error)
        self.cloud.reply("thread/list", {"data": self.cloud.rows})
        self.assertFalse(self.cloud.requests)

    def test_reconnected_stream_recovers_remote_reply_without_resending(self):
        chat = self.open_existing()
        self.send_text()
        self.cloud.reply("thread/resume", {"thread": {"id": "same"}})
        self.cloud.reply("turn/start", {"turn": {"id": "current", "status": "inProgress"}})
        self.w.input.get_buffer().set_text("Next message")
        self.w.on_cloud_event("cloud/streamLost", {"threadId": "same", "turnId": "previous"})
        self.assertIs(self.w.running, chat)
        self.w.on_cloud_event("cloud/streamLost", {"threadId": "same", "turnId": "current"})
        self.assertIsNone(self.w.running)
        self.assertTrue(chat.read_error)
        self.assertFalse(self.w.send.get_sensitive())
        self.cloud.reply("thread/list", {"data": self.cloud.rows})
        self.w.on_cloud_event("cloud/reconnected", {"threadId": "same"})
        self.cloud.reply("thread/items/list", history("Recovered"))
        self.assertEqual(chat.messages[-1]["text"], "Recovered")
        self.assertEqual(chat.draft, "Next message")
        self.assertTrue(self.w.send.get_sensitive())
        self.assertFalse(self.cloud.requests)

    def test_late_history_cannot_survive_account_change(self):
        self.w.open_chat(CLOUD, "same", "Private", "")
        self.w.on_event("account/updated", {})
        self.cloud.reply("thread/items/list", history())
        self.assertFalse(self.w.chat.messages)
        self.assertFalse(self.w.chat.id)
        self.assertFalse(self.w.cloud)
        self.assertNotIn((CLOUD, "same"), self.w.chats)

    def test_transport_failure_keeps_draft_bound_to_its_chat_until_sign_out(self):
        self.open_existing()
        self.w.input.get_buffer().set_text("Still typing")
        self.w.clear_cloud("Connection closed", keep_draft=True)
        self.w.render_chat()
        self.assertEqual(self.w.chat.draft, "Still typing")
        self.assertEqual(self.w.chat.id, "same")
        self.assertFalse(self.w.chat.messages)
        self.assertFalse(self.w.send.get_sensitive())
        self.w.on_event("account/updated", {})
        self.assertFalse(self.w.chat.draft)
        self.assertIsNone(self.w.chat.id)

    def test_attachment_validation_keeps_files_local(self):
        self.w.new_chat(CLOUD)
        path = self.w.state.config_file.parent / "private.txt"
        path.write_text("not an image")
        self.w.chat.files = [str(path)]
        self.w.input.get_buffer().set_text("draft")
        self.w.send_turn()
        self.assertFalse(self.cloud.requests)
        self.assertEqual(self.w.chat.draft, "draft")
        self.assertEqual(self.w.chat.files, [str(path)])

    def test_two_turns_through_private_pipe_and_fresh_client(self):
        # Only the remote side is simulated. Use the real JSON stream,
        # dispatch queue, GTK buttons and a new connection on the second turn.
        database = self.w.state.data_dir.parent / "remote-test.json"
        database.parent.mkdir(parents=True, exist_ok=True)
        program = r'''
import json, sys
from pathlib import Path
path = Path(sys.argv[1])
items = json.loads(path.read_text()) if path.exists() else []
thread = {"id": "remote", "name": "Example", "updatedAt": 42}
opened = False
def emit(**data):
    print(json.dumps(data), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    params = req.get("params", {})
    if method == "initialized":
        continue
    if method == "initialize":
        data = {"userId": "owner", "accountId": "personal"}
    elif method == "thread/list":
        data = {"data": [thread] if items else []}
    elif method == "model/list":
        data = {"data": [{"model": "test", "displayName": "Test model", "isDefault": True}]}
    elif method == "thread/items/list":
        assert params["threadId"] == "remote"
        data = {"data": list(reversed(items))}
    elif method in ("thread/start", "thread/resume"):
        assert (not items and method == "thread/start") or (
            items and method == "thread/resume" and params == {"threadId": "remote", "excludeTurns": True})
        opened = True
        data = {"thread": thread}
    elif method == "turn/start":
        assert opened and params["threadId"] == "remote" and "cwd" not in params
        turn = str(len(items))
        text = params["input"][0]["text"]
        reply = "Received " + text if not items else "Remembered " + items[0]["item"]["content"][0]["text"]
        user = {"type":"userMessage", "id":"u"+turn, "content":params["input"]}
        answer = {"type":"agentMessage", "id":"a"+turn, "text":reply}
        items.extend([{"turnId":turn, "item":user}, {"turnId":turn, "item":answer}])
        path.write_text(json.dumps(items))
        emit(id=req["id"], result={"turn":{"id":turn,"status":"inProgress"}})
        emit(method="item/agentMessage/delta", params={"threadId":"remote","turnId":turn,"itemId":"a"+turn,"delta":reply})
        emit(method="item/completed", params={"threadId":"remote","turnId":turn,"item":answer})
        emit(method="turn/completed", params={"threadId":"remote","turn":{"id":turn,"status":"completed"}})
        continue
    else:
        raise AssertionError(method)
    emit(id=req["id"], result=data)
'''
        with patch("nexcli.app.bridge_path", return_value="test"), patch.object(
            CloudClient, "command", return_value=[sys.executable, "-I", "-c", program, str(database)]
        ):
            self.w.clear_cloud()
            self.w.new_chat(CLOUD)
            wait_for(lambda: self.w.cloud and self.w.cloud.models)
            self.send_text("İstanbul")
            wait_for(lambda: not self.w.running and self.w.cloud.rows and not self.w.cloud.loading)
            self.assertEqual(self.w.chat.messages[-1]["text"], "Received İstanbul")
            self.w.clear_cloud()
            self.w.connect_cloud()
            wait_for(lambda: self.w.cloud and self.w.cloud.rows)
            self.w.history_filters["cloud"].set_active(True)
            self.w.history.get_first_child().emit("clicked")
            wait_for(lambda: not self.w.chat.loading)
            self.assertEqual(len(self.w.chat.messages), 2)
            self.send_text("Remember the city?")
            wait_for(lambda: not self.w.running)
            self.assertEqual(self.w.chat.id, "remote")
            self.assertEqual(self.w.chat.messages[-1]["text"], "Remembered İstanbul")
            self.assertFalse(self.w.state.history_file.exists())
