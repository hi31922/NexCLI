"""Antigravity's supported headless stream protocol."""

import json
import os
from pathlib import Path
import re
import shutil

from .i18n import tr
from .providers import CLAUDE_TEXT_LIMIT, CliProvider, ProviderError, _TurnOutput


EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
MODEL_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SESSION_SETTINGS = {
    "toolPermission": "request-review",
    "allowNonWorkspaceAccess": False,
    "useG1Credits": False,
    "permissions": {"deny": ["write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)"]},
}


def resolve_antigravity(executable=None):
    command = shutil.which(os.path.expanduser(executable or "agy"))
    if command is None and not executable:
        command = shutil.which(str(Path.home() / ".local/bin/agy"))
    return os.path.abspath(command) if command else None


class AntigravityProvider(CliProvider):
    def __init__(self, executable=None):
        resolved = resolve_antigravity(executable)
        super().__init__("antigravity", resolved or executable or "agy",
                         config={"label": "Antigravity", "models": (), "efforts": EFFORTS})

    def _command(self, prompt, session_id, model, effort, attachments, staging):
        args = [
            "--input-format", "stream-json", "--output-format", "stream-json",
            "--disable-slash-commands", "--sandbox", "--mode", "plan",
            "--settings", json.dumps(SESSION_SETTINGS),
        ]
        if model:
            if not MODEL_SLUG.fullmatch(model):
                raise ProviderError(tr("Invalid Antigravity model selection."))
            args.append(f"--model={model}")
        if effort in EFFORTS:
            args.append(f"--effort={effort}")
        if session_id:
            args.append(f"--conversation={session_id}")

        # Headless stdin supports text blocks only. Keep files and prompts off argv.
        content = [{"type": "text", "text": "User request:\n" + (prompt or "Review the attached files.")}]
        content.extend(_text_attachment(Path(filename)) for filename in attachments)
        return args, json.dumps({"event": "user", "message": {"content": content}}, ensure_ascii=False) + "\n"

    def _output(self, session_id, on_event):
        return _AntigravityOutput(self.name, session_id, on_event)


def _text_attachment(path):
    try:
        if not path.is_file():
            raise OSError
        with path.open("rb") as attachment:
            data = attachment.read(CLAUDE_TEXT_LIMIT + 1)
    except OSError:
        raise ProviderError(tr("Couldn't read {name} as a file.", name=path.name)) from None
    if len(data) > CLAUDE_TEXT_LIMIT:
        raise ProviderError(tr("{name} exceeds the 256 KiB text attachment limit.", name=path.name))
    try:
        text = data.decode("utf-8")
        if "\0" in text:
            raise UnicodeError
    except UnicodeError:
        raise ProviderError(tr("Antigravity only supports UTF-8 text attachments here. Could not attach {name}.",
                               name=path.name)) from None
    return {"type": "text", "text": f"Attached file {path.name}:\n{text}"}


class _AntigravityOutput(_TurnOutput):
    def __init__(self, name, session_id, on_event):
        super().__init__(name, session_id, on_event)
        self.response = None

    def add(self, event):
        if self.finished:
            return
        kind = event.get("event")
        if kind not in {"init", "step_update", "result"}:
            return
        payload = event.get(kind)
        if not isinstance(payload, dict):
            return
        session_id = payload.get("conversation_id") or event.get("conversation_id")
        if isinstance(session_id, str) and session_id:
            self._pending_session_id = session_id
        if kind == "step_update" and payload.get("step_type") == "agent_response":
            self._append(payload.get("text_delta"))
        elif kind == "result":
            self.finished = True
            status = payload.get("status")
            self.cancelled = status in {"CANCELED", "INTERRUPTED"}
            self.failed = status != "SUCCESS" and not self.cancelled
            self.usage = payload.get("usage")
            if self.failed:
                error = payload.get("error")
                self.error = error if isinstance(error, str) else ""
            else:
                response = payload.get("response")
                self.response = response if isinstance(response, str) and response else None

    def result(self, status):
        result = super().result(status)
        if self.response is not None:
            result["text"] = self.response
        return result
