"""Optional headless adapters for the user's installed Claude and Gemini CLIs."""

import base64
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading

from .i18n import tr
from .permissions import claude_permission_args


class ProviderError(RuntimeError):
    pass


BASE_EFFORTS = ("low", "medium", "high")
EXTENDED_EFFORTS = (*BASE_EFFORTS, "xhigh", "max")
LEGACY_MAX_EFFORTS = (*BASE_EFFORTS, "max")


PROVIDERS = {
    "claude": {
        "label": "Claude Code",
        "models": [
            ("claude-fable-5-2", "Claude Fable 5.2"),
            ("claude-opus-5-6", "Claude Opus 5.6"),
            ("claude-sonnet-5-6", "Claude Sonnet 5.6"),
            ("claude-opus-5-5", "Claude Opus 5.5"),
            ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
            ("claude-haiku-5-5", "Claude Haiku 5.5"),
            ("claude-opus-5", "Claude Opus 5"),
            ("claude-opus-4-8", "Claude Opus 4.8"),
            ("claude-opus-4-7", "Claude Opus 4.7"),
            ("claude-opus-4-6", "Claude Opus 4.6"),
            ("claude-sonnet-5", "Claude Sonnet 5"),
            ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
            ("claude-haiku-4-5-20251001", "Claude Haiku 4.5"),
            ("opus", "Opus (automatic version)"),
            ("sonnet", "Sonnet (automatic version)"),
            ("haiku", "Haiku (automatic version)"),
        ],
        "efforts": BASE_EFFORTS,
        "model_efforts": {
            "claude-fable-5-2": EXTENDED_EFFORTS,
            "claude-opus-5-6": EXTENDED_EFFORTS,
            "claude-sonnet-5-6": EXTENDED_EFFORTS,
            "claude-opus-5-5": EXTENDED_EFFORTS,
            "claude-sonnet-5-5": EXTENDED_EFFORTS,
            "claude-haiku-5-5": EXTENDED_EFFORTS,
            "claude-opus-5": EXTENDED_EFFORTS,
            "claude-opus-4-8": EXTENDED_EFFORTS,
            "claude-opus-4-7": EXTENDED_EFFORTS,
            "claude-opus-4-6": LEGACY_MAX_EFFORTS,
            "claude-sonnet-5": EXTENDED_EFFORTS,
            "claude-sonnet-4-6": LEGACY_MAX_EFFORTS,
            "claude-haiku-4-5-20251001": (),
        },
    },
    "gemini": {
        "label": "Gemini CLI",
        "models": [
            ("gemini-3.1-pro-preview", "Gemini 3.1 Pro"),
            ("gemini-3-pro-preview", "Gemini 3 Pro"),
            ("gemini-3-flash-preview", "Gemini 3 Flash"),
            ("gemini-2.5-pro", "Gemini 2.5 Pro"),
            ("gemini-2.5-flash", "Gemini 2.5 Flash"),
        ],
        "efforts": [],
    },
}
CLAUDE_IMAGES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
ATTACHMENT_LIMIT = 12 * 1024 * 1024
CLAUDE_TEXT_LIMIT = 256 * 1024


class CliProvider:
    def __init__(self, name, executable=None, *, config=None, access_mode="read-only"):
        self.name = name
        self.access_mode = access_mode
        self.executable = os.path.expanduser(executable or name)
        if config is None:
            config = PROVIDERS[name]
        self.label = config["label"]
        self.models = config["models"]
        self.efforts = config["efforts"]
        self.model_efforts = config.get("model_efforts", {})
        self.default_model = config.get("default_model", "sonnet")
        self._lock = threading.Lock()
        self._process = None
        self._running = False
        self._stopped = False

    @property
    def available(self):
        return shutil.which(self.executable) is not None

    def efforts_for(self, model):
        return self.model_efforts.get(model, self.efforts)

    def stop(self):
        """Cancel a running turn, including CLI subprocesses in its process group."""
        with self._lock:
            self._stopped = True
            process = self._process
            if process is not None and process.returncode is None:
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
            if process is self._process and process.returncode is None:
                self._signal_group(process, signal.SIGKILL)

    def send(self, prompt, cwd, session_id=None, model=None, effort=None, attachments=(), on_event=None):
        """Send one turn on the caller's worker thread and emit text and session events."""
        on_event = on_event or (lambda event: None)
        with self._lock:
            if self._running:
                raise ProviderError(tr("{provider} already has a turn running.", provider=self.label))
            if self._stopped:
                self._stopped = False
                return self._output(session_id, on_event).result("interrupted")
            self._running = True
        try:
            executable = shutil.which(self.executable)
            if not executable:
                raise ProviderError(tr("{provider} was not found. Set its executable path in Settings.", provider=self.label))
            with tempfile.TemporaryDirectory(prefix="codexdesktop-attachments-") as staging:
                args, input_text = self._command(prompt, session_id, model, effort, attachments, Path(staging))
                return self._run([os.path.abspath(executable), *args], input_text, cwd, session_id, on_event)
        finally:
            with self._lock:
                self._process = None
                self._running = False
                self._stopped = False

    def _command(self, prompt, session_id, model, effort, attachments, staging):
        files = [Path(path) for path in attachments]
        for path in files:
            if not path.is_file():
                raise ProviderError(tr("Couldn't read {name} as a file.", name=path.name))
        if self.name == "claude":
            args = [
                "--print", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--include-partial-messages",
                *claude_permission_args(self.access_mode), "--strict-mcp-config", "--disallowedTools", "mcp__*",
                "--disable-slash-commands", "--settings", '{"disableAllHooks":true}',
            ]
            if effort in self.efforts_for(model):
                args.extend(("--effort", effort))
            content = [{"type": "text", "text": prompt or "Review the attached files."}]
            for path in files:
                content.append(self._claude_attachment(path))
            input_text = json.dumps({
                "type": "user",
                "message": {"role": "user", "content": content},
                "parent_tool_use_id": None,
                "session_id": session_id or "default",
            })
        else:
            args = ["--output-format", "stream-json", "--approval-mode", "default"]
            # Leading slash commands could otherwise change CLI permissions or settings.
            input_text = "User request:\n" + (prompt or "Review the attached files.")
            if files:
                args.extend(("--include-directories", str(staging)))
                references = [
                    self._stage_gemini_attachment(path, staging, index)
                    for index, path in enumerate(files, 1)
                ]
                input_text += "\n\nAttached files:\n" + "\n".join(references)

        if model and model != "default":
            args.append(f"--model={model}")
        if session_id:
            args.append(f"--resume={session_id}")
        return args, input_text + "\n"

    @staticmethod
    def _claude_attachment(path):
        media_type, _ = mimetypes.guess_type(path.name)
        if media_type in CLAUDE_IMAGES or media_type == "application/pdf":
            file_type = "document" if media_type == "application/pdf" else "image"
            with path.open("rb") as attachment:
                data = attachment.read(ATTACHMENT_LIMIT + 1)
            if len(data) > ATTACHMENT_LIMIT:
                raise ProviderError(tr("{name} exceeds the 12 MiB attachment limit.", name=path.name))
            return {
                "type": file_type,
                "source": {
                    "type": "base64", "media_type": media_type,
                    "data": base64.b64encode(data).decode("ascii"),
                },
            }
        try:
            with path.open("rb") as attachment:
                data = attachment.read(CLAUDE_TEXT_LIMIT + 1)
            if len(data) > CLAUDE_TEXT_LIMIT:
                raise ProviderError(tr("{name} exceeds the 256 KiB text attachment limit.", name=path.name))
            content = data.decode("utf-8")
            if "\0" in content:
                raise UnicodeError()
        except UnicodeError as error:
            raise ProviderError(
                tr("{name} is unsupported. Attach UTF-8 text, PDF, PNG, JPEG, GIF, or WebP.", name=path.name)
            ) from error
        return {"type": "text", "text": f"Attached file {path.name}:\n{content}"}

    @staticmethod
    def _stage_gemini_attachment(path, staging, index):
        name = re.sub(r"[^A-Za-z0-9._-]", "_", path.name)[:160]
        target = staging / f"{index}-{name}"
        with path.open("rb") as attachment:
            data = attachment.read(ATTACHMENT_LIMIT + 1)
        if len(data) > ATTACHMENT_LIMIT:
            raise ProviderError(tr("{name} exceeds the 12 MiB attachment limit.", name=path.name))
        target.write_bytes(data)
        return "@" + str(target).replace(" ", "\\ ")

    def _output(self, session_id, on_event):
        return _TurnOutput(self.name, session_id, on_event)

    def _run(self, args, input_text, cwd, session_id, on_event):
        state = self._output(session_id, on_event)
        with tempfile.TemporaryFile(mode="w+b") as errors:
            with self._lock:
                if self._stopped:
                    return state.result("interrupted")
                process = subprocess.Popen(
                    args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                    text=True, encoding="utf-8", errors="replace", start_new_session=True,
                )
                self._process = process
            writer = threading.Thread(target=self._write_input, args=(process, input_text), daemon=True)
            writer.start()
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
            finally:
                writer.join()
            with self._lock:
                stopped = self._stopped
            if stopped or state.cancelled:
                return state.result("interrupted")
            if return_code or state.failed or not state.finished:
                errors.seek(max(0, errors.seek(0, os.SEEK_END) - 8192))
                details = state.error or errors.read().decode("utf-8", "replace").strip()
                raise ProviderError(details or tr("{provider} stopped before finishing. Exit code {code}.", provider=self.label, code=return_code))
        return state.result("completed")

    @staticmethod
    def _write_input(process, text):
        try:
            with process.stdin:
                process.stdin.write(text)
        except OSError:
            # A CLI that fails to initialize may close its input before reading.
            pass


class _TurnOutput:
    def __init__(self, name, session_id, on_event):
        self.name = name
        self.session_id = session_id
        self._pending_session_id = session_id
        self.on_event = on_event
        self.chunks = []
        self.usage = None
        self.error = ""
        self.failed = False
        self.finished = False
        self.cancelled = False
        self._claude_streamed = False
        self._claude_error = ""

    def result(self, status):
        # Startup events may name a session before the CLI has saved any history.
        if (status == "completed" or self.chunks) and self._pending_session_id != self.session_id:
            self.session_id = self._pending_session_id
            self.on_event({"type": "session", "session_id": self.session_id})
        return {
            "status": status, "session_id": self.session_id,
            "text": "".join(self.chunks), "usage": self.usage,
        }

    def _append(self, text):
        if isinstance(text, str) and text:
            self.chunks.append(text)
            self.on_event({"type": "text", "text": text})

    def add(self, event):
        session_id = event.get("session_id")
        if isinstance(session_id, str) and session_id:
            self._pending_session_id = session_id
        if self.name == "claude":
            self._add_claude(event)
        else:
            self._add_gemini(event)

    def _add_claude(self, event):
        event_type = event.get("type")
        if event_type == "stream_event" and not event.get("parent_tool_use_id"):
            delta = event.get("event", {}).get("delta", {})
            if delta.get("type") == "text_delta":
                self._claude_streamed = True
                self._append(delta.get("text"))
        elif event_type == "assistant" and not event.get("parent_tool_use_id"):
            if event.get("error"):
                self._claude_error = "\n".join(
                    part["text"] for part in event.get("message", {}).get("content", [])
                    if part.get("type") == "text" and isinstance(part.get("text"), str)
                )
                self._claude_streamed = False
                return
            self._claude_error = ""
            if not self._claude_streamed:
                for part in event.get("message", {}).get("content", []):
                    if part.get("type") == "text":
                        self._append(part.get("text"))
            self._claude_streamed = False
        elif event_type == "result":
            self.finished = True
            self.usage = event.get("usage")
            self.failed = event.get("is_error", False) or event.get("subtype", "success") != "success"
            if self.failed:
                self.error = event.get("result") or "\n".join(event.get("errors") or []) or self._claude_error
            elif not self.chunks:
                self._append(event.get("result"))

    def _add_gemini(self, event):
        event_type = event.get("type")
        if event_type == "message" and event.get("role") == "assistant":
            self._append(event.get("content"))
        elif event_type == "error":
            self.error = event.get("message", "")
        elif event_type == "result":
            self.finished = True
            self.usage = event.get("stats")
            self.failed = event.get("status", "success") != "success"
            error = event.get("error") or {}
            self.error = error.get("message", self.error)
