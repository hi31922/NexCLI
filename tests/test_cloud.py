"""Cloud protocol and input tests. No network or saved account is needed."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import uuid

from nexcli.cloud import CloudClient, MAX_IMAGE_BYTES, account_scope, cloud_input, cloud_turn


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.client = CloudClient("/tmp/fake bridge", lambda f, *a: f(*a), Mock(), Mock())

    def test_handshake_rejects_another_workspace_even_for_the_same_user(self):
        scope = account_scope({"userId": "user", "workspaceRouting": {"chatgptAccountId": "personal"}})
        with patch.object(self.client, "start") as start:
            done = Mock()
            self.client.start_for(scope, done)
            start.call_args.args[0]({"userId": "user", "accountId": "team"}, None)
            self.assertTrue(done.call_args.args[0]["message"])
            self.assertTrue(self.client.login_changed)
            self.assertFalse(self.client.connected)
            self.client.start_for(scope, done)
            start.call_args.args[0]({"userId": "user", "accountId": "personal"}, None)
            done.assert_called_with(None)
            self.assertFalse(self.client.login_changed)
        self.assertEqual(self.client.command(), ["/tmp/fake bridge"])

    def test_expired_login_invalidates_all_pending_callbacks(self):
        self.client._ready = True
        done = Mock()
        with patch.object(self.client, "_send", return_value=True):
            first = self.client.call("thread/list", {}, done)
            self.client.call("model/list", {}, done)
        self.client._pending.pop(first)(None, {"code": -32001})
        self.client.on_disconnect.assert_called_once()
        self.assertFalse(self.client.connected)
        self.assertFalse(self.client._pending)
        done.assert_not_called()

    def test_discovery_stale_pages_and_overlap(self):
        self.client._ready = True
        pending = []
        self.client.call = lambda *args: pending.append(args)
        self.client.refresh(Mock())
        self.client.refresh(Mock())
        name, params, done = pending[1]
        self.assertEqual(name, "thread/list")
        self.assertNotIn("cwd", params)
        done({"data": [{"id": "a"}], "nextCursor": "next"}, None)
        pending[0][2]({"data": [{"id": "stale"}]}, None)
        self.client.refresh(Mock(), more=True)
        self.assertEqual(pending[-1][1]["cursor"], "next")
        pending[-1][2]({"data": [{"id": "a"}, {"id": "b"}], "nextCursor": "next"}, None)
        self.assertEqual([r["id"] for r in self.client.rows], ["a", "b"])
        self.assertIsNone(self.client.cursor)

    def test_history_is_chronological_and_read_only(self):
        self.client.call = Mock()
        done = Mock()
        self.client.read_page("cloud-id", "old", done)
        method, params, callback = self.client.call.call_args.args
        self.assertEqual(method, "thread/items/list")
        self.assertEqual(params["threadId"], "cloud-id")
        self.assertEqual(params["cursor"], "old")
        self.assertEqual(params["sortDirection"], "desc")
        callback({"data": [{"item": {"id": "2"}}, {"item": {"id": "1"}}], "nextCursor": "older"}, None)
        done.assert_called_once_with([{"id": "1"}, {"id": "2"}], "older", None)

    def test_returning_to_cloud_refreshes_once_without_discarding_older_pages(self):
        self.client._ready = True
        self.client.call = Mock()
        self.client.last_refresh -= 61
        self.client.refresh_if_stale(Mock())
        self.client.refresh_if_stale(Mock())
        self.client.call.assert_called_once()
        self.client.call.call_args.args[2]({"data": [], "nextCursor": "more"}, None)
        self.client.refresh_if_stale(Mock())
        self.client.call.assert_called_once()
        self.client.refresh(Mock(), more=True)
        self.client.call.call_args.args[2]({"data": [{"id": "older"}]}, None)
        self.client.last_refresh -= 61
        self.client.refresh_if_stale(Mock())
        self.assertEqual(self.client.call.call_count, 2)

    def test_cloud_turn_has_no_local_permissions_or_paths(self):
        parts = cloud_input("merhaba", [], True)
        params = cloud_turn("existing", parts, "sample-model", "medium")
        self.assertEqual(set(params), {"threadId", "turnTrigger", "clientUserMessageId", "input", "model", "effort"})
        self.assertEqual(params["turnTrigger"], "user")
        self.assertEqual(params["threadId"], "existing")
        self.assertEqual(params["input"][0]["text"], "merhaba")
        uuid.UUID(params["clientUserMessageId"])
        self.assertNotEqual(params["clientUserMessageId"], cloud_turn("existing", parts)["clientUserMessageId"])

    def test_attachments_are_explicit_and_bounded(self):
        with TemporaryDirectory() as temp:
            photo = Path(temp) / "photo.png"
            photo.write_bytes(b"123")
            parts = cloud_input("describe", [photo], True)
            self.assertEqual(parts[-1], {"type": "image", "url": "data:image/png;base64,MTIz"})
            self.assertNotIn(temp, str(parts))
            with self.assertRaises(ValueError):
                cloud_input("describe", [photo], False)
            with self.assertRaises(ValueError):
                cloud_input("review", [Path(temp) / "local.txt"], True)
            photo.write_bytes(b"0" * (MAX_IMAGE_BYTES // 2 + 1))
            with self.assertRaises(ValueError):
                cloud_input("describe", [photo, photo], True)
