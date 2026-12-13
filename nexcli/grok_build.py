"""Grok Build's native headless CLI, streamed through the existing adapter API."""

import base64
from functools import lru_cache
import json
import mimetypes
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import uuid

from .i18n import tr
from .providers import ATTACHMENT_LIMIT, CLAUDE_TEXT_LIMIT, ProviderError


IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
FALLBACK_MODEL = "grok-4.7"
FALLBACK_EFFORTS = ("low", "medium", "high", "xhigh")


@lru_cache(maxsize=8)
def _read_catalog(path, mtime_ns, size):
    # The stat arguments invalidate the cache when Grok refreshes its model list.
    if size > 2 * 1024 * 1024:
        return {}
    with path.open("rb") as source:
        raw = source.read(2 * 1024 * 1024 + 1)
    return json.loads(raw) if len(raw) <= 2 * 1024 * 1024 else {}


class GrokBuildProvider:
    name = "grok"
    label = "Grok Build"

    def __init__(self, executable=None):
        self.executable = os.path.expanduser(executable) if executable else "grok"
        self._custom_executable = bool(executable)
        self.models = [(FALLBACK_MODEL, "Grok 4.7")]
        # No explicit choice delegates to Grok's own configuration, which may
        # select a different model from the first item in its cached catalog.
        self.default_model = None
        self.model_efforts = {FALLBACK_MODEL: FALLBACK_EFFORTS}
        self._load_models()
        self._lock = threading.Lock()
        self._process = None
        self._running = False
        self._stopped = False

    def _load_models(self):
        """Use the CLI's already fetched catalog without network work on the UI thread."""
        cache = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok") / "models_cache.json"
        try:
            stat = cache.stat()
            catalog = _read_catalog(cache, stat.st_mtime_ns, stat.st_size)
            rows = catalog.get("models", {})
            if not isinstance(rows, dict):
                return
            models, efforts = [], {}
            for key, row in rows.items():
                info = row.get("info", {}) if isinstance(row, dict) else {}
                if not isinstance(info, dict) or info.get("hidden"):
                    continue
                model = info.get("id") or key
                caption = info.get("name") or model
                if not isinstance(model, str) or not model or not isinstance(caption, str):
                    continue
                models.append((model, caption))
                options = info.get("reasoning_efforts", [])
                efforts[model] = tuple(dict.fromkeys(
                    option["id"] for option in options
                    if isinstance(option, dict) and isinstance(option.get("id"), str) and option["id"]
                )) if isinstance(options, list) and info.get("supports_reasoning_effort") else ()
            if models:
                self.models = models
                self.model_efforts = efforts
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            # Missing or stale CLI cache must never prevent opening NexCLI.
            pass

    def _resolve_executable(self):
        executable = shutil.which(self.executable)
        if executable or self._custom_executable:
            return executable
        home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")
        return shutil.which(str(home / "bin" / "grok"))

    @property
    def available(self):
        return self._resolve_executable() is not None

    def efforts_for(self, model):
        return self.model_efforts.get(model, ())

    def stop(self):
        with self._lock:
            self._stopped = True
            process = self._process
            if process is not None and process.poll() is None:
                self._signal_group(process, signal.SIGTERM)
                timer = threading.Timer(2.0, self._escalate_stop, (process,))
                timer.daemon = True
                timer.start()

    @staticmethod
    def _signal_group(process, sig):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass

    def _escalate_stop(self, process):
        with self._lock:
            if process is self._process and process.poll() is None:
                self._signal_group(process, signal.SIGKILL)

    def send(self, prompt, cwd, session_id=None, model=None, effort=None, attachments=(), on_event=None):
        on_event = on_event or (lambda event: None)
        state = _GrokOutput(session_id, on_event, str(uuid.uuid4()) if not session_id else None)
        with self._lock:
            if self._running:
                raise ProviderError(tr("{provider} already has a turn running.", provider=self.label))
            if self._stopped:
                self._stopped = False
                return state.result("interrupted")
            self._running = True
        try:
            executable = self._resolve_executable()
            if not executable:
                raise ProviderError(tr("{provider} was not found. Set its executable path in Settings.", provider=self.label))
            with tempfile.TemporaryDirectory(prefix="nexcli-grok-") as staging:
                prompt_file = Path(staging) / "prompt.json"
                content = [{"type": "text", "text": prompt or "Review the attached files."}]
                content.extend(self._attachment(Path(path)) for path in attachments)
                prompt_file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
                args = [
                    os.path.abspath(executable), "--prompt-file", str(prompt_file),
                    "--output-format", "streaming-json", "--verbatim",
                    "--permission-mode", "dontAsk", "--tools", "read_file,grep,list_dir",
                    "--deny", "MCPTool", "--no-subagents", "--disable-web-search",
                ]
                if model and model != "default":
                    args.append(f"--model={model}")
                if effort in self.efforts_for(model):
                    args.append(f"--reasoning-effort={effort}")
                if session_id:
                    args.append(f"--resume={session_id}")
                else:
                    args.append(f"--session-id={state.new_session_id}")
                return self._run(args, cwd, state)
        finally:
            with self._lock:
                self._process = None
                self._running = False
                self._stopped = False

    @staticmethod
    def _attachment(path):
        if not path.is_file():
            raise ProviderError(tr("Couldn't read {name} as a file.", name=path.name))
        media_type, _ = mimetypes.guess_type(path.name)
        if media_type in IMAGE_TYPES:
            with path.open("rb") as attachment:
                data = attachment.read(ATTACHMENT_LIMIT + 1)
            if len(data) > ATTACHMENT_LIMIT:
                raise ProviderError(tr("{name} exceeds the 12 MiB attachment limit.", name=path.name))
            return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": media_type}
        with path.open("rb") as attachment:
            data = attachment.read(CLAUDE_TEXT_LIMIT + 1)
        if len(data) > CLAUDE_TEXT_LIMIT:
            raise ProviderError(tr("{name} exceeds the 256 KiB text attachment limit.", name=path.name))
        try:
            text = data.decode("utf-8")
            if "\0" in text:
                raise UnicodeError()
        except UnicodeError as error:
            raise ProviderError(tr("{name} is unsupported. Attach UTF-8 text, PNG, JPEG, GIF, or WebP.", name=path.name)) from error
        return {"type": "text", "text": f"Attached file {path.name}:\n{text}"}

    def _run(self, args, cwd, state):
        with tempfile.TemporaryFile(mode="w+b") as errors:
            with self._lock:
                if self._stopped:
                    return state.result("interrupted")
                process = subprocess.Popen(
                    args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=errors, text=True, encoding="utf-8", errors="replace",
                    start_new_session=True,
                )
                self._process = process
            try:
                with process.stdout:
                    for line in process.stdout:
                        try:
                            event = json.loads(line)
                        except (json.JSONDecodeError, RecursionError):
                            continue
                        if isinstance(event, dict):
                            state.add(event)
                return_code = process.wait()
            except BaseException:
                self._signal_group(process, signal.SIGKILL)
                process.wait()
                raise
            with self._lock:
                stopped = self._stopped
            if stopped or state.cancelled:
                return state.result("interrupted")
            if return_code or state.error or not state.finished:
                errors.seek(max(0, errors.seek(0, os.SEEK_END) - 8192))
                details = state.error or errors.read().decode("utf-8", "replace").strip()
                raise ProviderError(details or tr("{provider} stopped before finishing. Exit code {code}.", provider=self.label, code=return_code))
        return state.result("completed")


class _GrokOutput:
    def __init__(self, session_id, on_event, new_session_id=None):
        self.session_id = session_id
        self.new_session_id = new_session_id
        self.on_event = on_event
        self.chunks = []
        self.usage = None
        self.error = ""
        self.finished = False
        self.cancelled = False

    def add(self, event):
        kind = event.get("type")
        if kind == "text":
            text = event.get("data")
            if isinstance(text, str) and text:
                self._confirm_session()
                self.chunks.append(text)
                self.on_event({"type": "text", "text": text})
        elif kind in ("usage", "tool_call", "plan"):
            self._confirm_session()
        elif kind == "error":
            message = event.get("message")
            self.error = message if isinstance(message, str) and message else tr("{provider} stopped before finishing. Exit code {code}.", provider="Grok Build", code=1)
        elif kind == "end":
            self.finished = True
            self.cancelled = event.get("stopReason") == "cancelled"
            self.usage = event.get("usage")
            session_id = event.get("sessionId")
            if isinstance(session_id, str) and session_id and session_id != self.session_id:
                self.session_id = session_id
                self.on_event({"type": "session", "session_id": session_id})
        # `thought` is internal reasoning, never a user-facing activity event.

    def _confirm_session(self):
        # A client-generated ID is resumable after a partial response, including
        # cancellation. Startup failures must not create phantom saved sessions.
        if not self.session_id and self.new_session_id:
            self.session_id = self.new_session_id
            self.on_event({"type": "session", "session_id": self.session_id})

    def result(self, status):
        return {"status": status, "session_id": self.session_id, "text": "".join(self.chunks), "usage": self.usage}
