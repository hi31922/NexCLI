"""Codex Cloud access over a private pipe to the native Codex client."""

import base64
import mimetypes
import os
from pathlib import Path
import time
import uuid

from .codex_client import CodexClient
from .i18n import tr
from .local_state import IMAGE_TYPES


CLOUD = "codex-cloud"
MAX_IMAGE_BYTES = 4 * 1024 * 1024


def bridge_path():
    for root in (Path(__file__).resolve().parent, Path.home() / ".local/lib/nexcli"):
        path = root / "nexcli-cloud"
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def cloud_input(prompt, files, image_allowed):
    """Send only the text and images explicitly selected for this cloud turn."""
    parts = [{"type": "text", "text": prompt, "text_elements": []}] if prompt else []
    remaining = MAX_IMAGE_BYTES
    for filename in files:
        path = Path(filename)
        mime = mimetypes.guess_type(path.name)[0]
        if mime not in IMAGE_TYPES:
            raise ValueError(tr("Cloud chats accept text and images. Remove {name} to send.", name=path.name))
        if not image_allowed:
            raise ValueError(tr("This model does not accept images. Choose another model."))
        if not path.is_file():
            raise ValueError(tr("{name} is missing or is no longer a regular file.", name=path.name))
        with path.open("rb") as stream:
            data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError(tr("Cloud images must total 4 MiB or less."))
        parts.append({"type": "image", "url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"})
    return parts


def cloud_turn(thread_id, parts, model=None, effort=None):
    # The hosted client accepts one ID per submission and applies the settings
    # of the remote workspace. Never pass local filesystem or permission flags.
    params = {"threadId": thread_id, "input": parts, "turnTrigger": "user",
              "clientUserMessageId": str(uuid.uuid4())}
    if model:
        params["model"] = model
    if effort:
        params["effort"] = effort
    return params


def account_scope(account_result):
    routing = account_result.get("workspaceRouting") or {}
    return account_result.get("userId"), routing.get("chatgptAccountId")


class CloudClient(CodexClient):
    startup_seconds = 45

    def __init__(self, executable, dispatch, on_notification, on_disconnect):
        super().__init__(executable, dispatch, on_notification, self.decline_unknown, on_disconnect)
        self.rows = []
        self.cursor = None
        self.list_error = ""
        self.loading = False
        self.models = []
        self.list_request = 0
        self.last_refresh = time.monotonic()
        self.expanded = False
        self.login_changed = False

    def command(self):
        return [self.executable]

    def decline_unknown(self, request_id, method, _params):
        self.decline(request_id, method)

    def start_for(self, scope, callback):
        self.login_changed = False

        def started(result, error):
            if not error:
                actual = result.get("userId"), result.get("accountId")
                if not all(scope) or actual != scope:
                    self.login_changed = True
                    self.close()
                    error = {"message": tr("Cloud sign-in changed. Reconnect to Codex.")}
            callback(error)

        self.start(started)

    def call(self, method, params=None, callback=None):
        def received(result, error):
            if error and error.get("code") == -32001:
                self.login_changed = True
                self.close()
                self.on_disconnect(tr("Cloud sign-in changed. Reconnect to Codex."))
            elif callback:
                callback(result, error)

        return super().call(method, params, received)

    def refresh_if_stale(self, changed):
        # Refresh on return from another client without polling in the
        # background or dropping pages the user has scrolled back through.
        if self.connected and not self.loading and not self.expanded and time.monotonic() - self.last_refresh >= 60:
            self.refresh(changed)

    def refresh(self, changed, *, more=False):
        if more and (not self.cursor or self.loading):
            return
        self.list_request += 1
        request = self.list_request
        params = {"limit": 35, "sortKey": "updated_at", "sortDirection": "desc"}
        if more:
            params["cursor"] = self.cursor
        self.loading = True
        self.last_refresh = time.monotonic()
        self.list_error = ""
        changed()

        def received(result, error):
            if request != self.list_request or not self.connected:
                return
            self.loading = False
            if error:
                self.list_error = error.get("message") or tr("Could not load cloud chats.")
            else:
                self.expanded = more
                rows = {row["id"]: row for row in self.rows} if more else {}
                rows.update((row["id"], row) for row in result.get("data", []) if row.get("id"))
                self.rows = list(rows.values())
                cursor = result.get("nextCursor")
                self.cursor = cursor if cursor != params.get("cursor") else None
            changed()

        self.call("thread/list", params, received)

    def read_page(self, thread_id, cursor, callback):
        """Read selected history without starting or activating a remote task."""
        params = {"threadId": thread_id, "limit": 64, "sortDirection": "desc"}
        if cursor:
            params["cursor"] = cursor

        def received(result, error):
            if error:
                callback(None, None, error)
                return
            items = [entry["item"] for entry in reversed(result.get("data", [])) if entry.get("item")]
            older = result.get("nextCursor")
            callback(items, older if older != cursor else None, None)

        self.call("thread/items/list", params, received)
