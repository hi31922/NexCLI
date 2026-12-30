"""Local JSON-RPC connection to a Codex app-server process."""

import json
import os
from queue import SimpleQueue
import subprocess
from threading import Thread, Timer

from . import APP_NAME
from .i18n import tr


class CodexClient:
    startup_seconds = 15

    def __init__(self, executable, dispatch, on_notification, on_request, on_disconnect):
        self.executable = executable
        self.dispatch = dispatch
        self.on_notification = on_notification
        self.on_request = on_request
        self.on_disconnect = on_disconnect
        self._process = None
        self._outbox = None
        self._pending = {}
        self._request_id = 0
        self._ready = False
        self._startup_timer = None

    @property
    def connected(self):
        return self._ready

    def command(self):
        return [os.path.expanduser(self.executable), "--enable", "default_mode_request_user_input", "app-server"]

    def start(self, callback):
        """Start app-server and call callback(result, error) after negotiation."""
        self.close()
        try:
            process = subprocess.Popen(
                self.command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except (OSError, ValueError) as error:
            self.dispatch(callback, None, {"message": tr("Could not start Codex: {error}", error=error)})
            return

        self._process = process
        self._outbox = SimpleQueue()
        Thread(target=self._write, args=(process, self._outbox), daemon=True).start()
        Thread(target=self._read, args=(process,), daemon=True).start()

        def initialized(result, error):
            self._cancel_startup_timer()
            if error is None and self._send({"method": "initialized"}):
                self._ready = True
                callback(result, None)
            else:
                self.close()
                callback(None, error or {"message": tr("Codex closed during startup.")})

        self._startup_timer = Timer(
            self.startup_seconds, self.dispatch,
            args=(self._startup_timed_out, process),
        )
        self._startup_timer.daemon = True
        self._startup_timer.start()
        self.call("initialize", {
            "clientInfo": {"name": "nexcli", "title": APP_NAME, "version": "0.2.0"},
            "capabilities": {"experimentalApi": True},
        }, initialized)

    def call(self, method, params=None, callback=None):
        """Send a request. A response callback accepts (result, error)."""
        self._request_id += 1
        request_id = self._request_id
        message = {"id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        if callback is not None:
            self._pending[request_id] = callback
        if not self._send(message):
            pending = self._pending.pop(request_id, None)
            if pending is not None:
                self.dispatch(pending, None, {"message": tr("The Codex connection is closed.")})
        return request_id

    def reply(self, request_id, result):
        self._send({"id": request_id, "result": result})

    def reply_error(self, request_id, message, code=-32601):
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    def decline(self, request_id, method):
        """Complete an unsupported server request without granting access."""
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            self.reply(request_id, {"decision": "decline"})
        elif method in {"execCommandApproval", "applyPatchApproval"}:
            self.reply(request_id, {"decision": {"denied": {"rejection": "Declined in desktop client."}}})
        elif method == "item/permissions/requestApproval":
            self.reply(request_id, {"permissions": {}, "scope": "turn"})
        elif method == "item/tool/requestUserInput":
            self.reply(request_id, {"answers": {}})
        elif method == "mcpServer/elicitation/request":
            self.reply(request_id, {"action": "decline", "content": None, "_meta": None})
        else:
            self.reply_error(request_id, f"This desktop client does not support {method}.")

    def close(self):
        self._cancel_startup_timer()
        process, self._process = self._process, None
        outbox, self._outbox = self._outbox, None
        self._ready = False
        self._pending.clear()
        if outbox is not None:
            outbox.put(None)
        if process is not None:
            Thread(target=self._stop, args=(process,), daemon=True).start()

    def _cancel_startup_timer(self):
        if self._startup_timer is not None:
            self._startup_timer.cancel()
            self._startup_timer = None

    def _startup_timed_out(self, process):
        if self._process is process and not self._ready:
            self._disconnected(process, tr("Codex did not finish starting within {seconds} seconds.",
                                           seconds=self.startup_seconds))

    def _send(self, message):
        process = self._process
        outbox = self._outbox
        if process is None or outbox is None or process.poll() is not None:
            return False
        outbox.put(message)
        return True

    def _write(self, process, outbox):
        try:
            with process.stdin:
                while (message := outbox.get()) is not None:
                    if self._process is not process:
                        return
                    process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                    process.stdin.flush()
        except (OSError, ValueError):
            self.dispatch(self._disconnected, process, tr("The Codex connection closed."))

    def _read(self, process):
        try:
            with process.stdout:
                for line in process.stdout:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict):
                        self.dispatch(self._receive, process, message)
        finally:
            code = process.poll()
            reason = tr("Codex exited (status {code}).", code=code) if code else tr("The Codex connection closed.")
            self.dispatch(self._disconnected, process, reason)

    def _receive(self, process, message):
        if self._process is not process:
            return
        method = message.get("method")
        params = message.get("params") or {}
        if method is not None and "id" in message:
            self.on_request(message["id"], method, params)
        elif method is not None:
            self.on_notification(method, params)
        elif "id" in message:
            callback = self._pending.pop(message["id"], None)
            if callback is not None:
                callback(message.get("result"), message.get("error"))

    def _disconnected(self, process, reason):
        if self._process is not process:
            return
        callbacks = list(self._pending.values())
        was_ready = self._ready
        self.close()
        if was_ready:
            self.on_disconnect(reason)
        for callback in callbacks:
            callback(None, {"message": reason})

    @staticmethod
    def _stop(process):
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
