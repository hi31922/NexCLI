"""Direct Gemini Developer API client for desktop chat."""

import base64
import http.client
import json
import mimetypes
from pathlib import Path
import re
import socket
import time
import uuid
from threading import Lock
from urllib.parse import urlencode

from .i18n import tr


HOST = "generativelanguage.googleapis.com"
MODEL_ID = re.compile(r"gemini-[a-z0-9][a-z0-9.-]*")
FLASH_VERSION = re.compile(r"gemini-(\d+(?:\.\d+)*)(?:-flash)$")
MAX_JSON = 4 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 12 * 1024 * 1024
MAX_TEXT_BYTES = 256 * 1024
INLINE_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
NON_CHAT_VARIANTS = {"audio", "computer", "embedding", "image", "live", "robotics", "tts"}


class GeminiApiError(RuntimeError):
    pass


def _key(value):
    key = value.strip() if isinstance(value, str) else ""
    if not key or len(key) > 2048 or any(not 33 <= ord(character) <= 126 for character in key):
        raise GeminiApiError(tr("Enter a valid Gemini API key."))
    return key


def _connection():
    return http.client.HTTPSConnection(HOST, timeout=30)


def _headers(key):
    return {"x-goog-api-key": key, "Accept": "application/json"}


def _check_status(status):
    if status == 200:
        return
    if status == 400:
        raise GeminiApiError(tr("Gemini rejected the request as invalid."))
    if status in {401, 403}:
        raise GeminiApiError(tr("Gemini rejected the request. Check the API key and its permissions."))
    if status == 404:
        raise GeminiApiError(tr("The selected Gemini model is unavailable. Refresh the model list."))
    if status == 429:
        raise GeminiApiError(tr("Gemini's API quota or rate limit was reached."))
    if status == 503:
        raise GeminiApiError(tr("Gemini is temporarily unavailable. Try again shortly."))
    if status in {408, 504}:
        raise GeminiApiError(tr("The Gemini request timed out."))
    raise GeminiApiError(tr("Gemini returned HTTP {status}.", status=status))


def _decode(data):
    try:
        value = json.loads(data)
    except (UnicodeError, ValueError, RecursionError):
        raise GeminiApiError(tr("Gemini returned an unreadable response.")) from None
    if not isinstance(value, dict):
        raise GeminiApiError(tr("Gemini returned an unreadable response."))
    return value


def list_models(api_key):
    """Check access and return text-generation models without sending a prompt."""
    headers = _headers(_key(api_key))
    models = {}
    cursor = None
    seen = set()
    try:
        while True:
            query = {"pageSize": "100"}
            if cursor:
                query["pageToken"] = cursor
            connection = _connection()
            try:
                connection.request("GET", "/v1beta/models?" + urlencode(query), headers=headers)
                with connection.getresponse() as response:
                    _check_status(response.status)
                    payload = response.read(MAX_JSON + 1)
            finally:
                connection.close()
            if len(payload) > MAX_JSON:
                raise GeminiApiError(tr("Gemini returned an unreadable response."))
            data = _decode(payload)
            page = data.get("models", [])
            if not isinstance(page, list):
                raise GeminiApiError(tr("Gemini returned an unreadable response."))
            for model in page:
                if not isinstance(model, dict) or not isinstance(model.get("name"), str):
                    continue
                model_id = model["name"].removeprefix("models/")
                methods = model.get("supportedGenerationMethods")
                if (MODEL_ID.fullmatch(model_id) and isinstance(methods, list) and "generateContent" in methods
                        and not NON_CHAT_VARIANTS.intersection(model_id.split("-"))):
                    display_name = model.get("displayName")
                    models.setdefault(model_id, display_name if isinstance(display_name, str) and display_name else model_id)
            cursor = data.get("nextPageToken")
            if not cursor:
                if not models:
                    raise GeminiApiError(tr("No Gemini chat models are available for this API key."))
                return list(models.items())
            if not isinstance(cursor, str) or cursor in seen or len(seen) >= 50:
                raise GeminiApiError(tr("Gemini returned an unreadable response."))
            seen.add(cursor)
    except (OSError, http.client.HTTPException):
        # Do not forward exception text or server bodies, which may echo credentials.
        raise GeminiApiError(tr("Could not reach the Gemini API.")) from None


def _history(messages):
    contents = []
    user_text = None
    for message in messages:
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        if message.get("role") == "user":
            user_text = text
        elif message.get("role") == "assistant" and user_text is not None:
            contents.extend((
                {"role": "user", "parts": [{"text": user_text}]},
                {"role": "model", "parts": [{"text": text}]},
            ))
            user_text = None
    return contents


def _attachments(paths):
    parts = []
    remaining = MAX_ATTACHMENT_BYTES
    for filename in paths:
        path = Path(filename)
        media_type = mimetypes.guess_type(path.name)[0]
        limit = remaining if media_type in INLINE_TYPES else min(remaining, MAX_TEXT_BYTES)
        try:
            if not path.is_file():
                raise OSError
            with path.open("rb") as file:
                data = file.read(limit + 1)
        except OSError:
            raise GeminiApiError(tr("Couldn't read {name} as a file.", name=path.name)) from None
        if len(data) > remaining:
            raise GeminiApiError(tr("Gemini attachments exceed the combined 12 MiB limit."))
        if len(data) > limit:
            raise GeminiApiError(tr("{name} exceeds the 256 KiB text attachment limit.", name=path.name))
        remaining -= len(data)
        if media_type in INLINE_TYPES:
            parts.append({"inlineData": {"mimeType": media_type, "data": base64.b64encode(data).decode("ascii")}})
        else:
            try:
                content = data.decode("utf-8")
                if "\0" in content:
                    raise UnicodeError
            except UnicodeError:
                raise GeminiApiError(
                    tr("{name} is unsupported. Attach UTF-8 text, a PDF, or a supported image.", name=path.name)
                ) from None
            parts.append({"text": f"Attached file {path.name}:\n{content}"})
    return parts


def _events(response):
    lines = []
    size = 0
    while True:
        line = response.readline(MAX_JSON + 1)
        if len(line) > MAX_JSON:
            raise GeminiApiError(tr("Gemini returned an unreadable response."))
        if not line or line in {b"\n", b"\r\n", b"\r"}:
            if lines:
                yield _decode(b"\n".join(lines))
                lines.clear()
                size = 0
            if not line:
                return
        elif line.startswith(b"data:"):
            item = line[5:].strip()
            size += len(item) + 1
            if size > MAX_JSON:
                raise GeminiApiError(tr("Gemini returned an unreadable response."))
            lines.append(item)


class GeminiApiProvider:
    """Stream text through the official API while keeping history local."""

    efforts = ()

    def __init__(self, api_key, models=(), history=()):
        self._api_key = api_key
        self.models = list(models)
        self._history = _history(history)
        self._lock = Lock()
        self._socket = None
        self._running = False
        self._stopped = False

    @property
    def available(self):
        return bool(self._api_key and self.models)

    def stop(self):
        with self._lock:
            self._stopped = True
            if self._socket is not None:
                try:
                    # Wake the worker if it is blocked reading an SSE event.
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def send(self, prompt, cwd, session_id=None, model=None, effort=None, attachments=(), on_event=None):
        on_event = on_event or (lambda _event: None)
        chunks = []
        usage = None
        connection = None
        request_id = uuid.uuid4().hex
        requested = False
        with self._lock:
            if self._running:
                raise GeminiApiError(tr("Gemini API already has a turn running."))
            self._running = True
        try:
            if not self._stopped:
                key = _key(self._api_key)
                model = self._model(model)
                parts = [{"text": prompt or "Review the attached files."}, *_attachments(attachments)]
                contents = [*self._history, {"role": "user", "parts": parts}]
                data = json.dumps({"contents": contents}, ensure_ascii=False).encode("utf-8")
                if len(data) > 20 * 1024 * 1024:
                    raise GeminiApiError(tr("The Gemini request is too large. Remove attachments or start a new chat."))
                connection = _connection()
                connection.connect()
                with self._lock:
                    self._socket = connection.sock
                if not self._stopped:
                    headers = {**_headers(key), "Accept": "text/event-stream", "Content-Type": "application/json"}
                    requested = True
                    on_event({"type": "usage_request", "request_id": request_id, "at": time.time(), "model": model})
                    connection.request("POST", f"/v1beta/models/{model}:streamGenerateContent?alt=sse",
                                       body=data, headers=headers)
                    with connection.getresponse() as response:
                        _check_status(response.status)
                        completed = False
                        for event in _events(response):
                            if self._stopped:
                                break
                            usage = event.get("usageMetadata") or usage
                            completed = self._receive(event, chunks, on_event) or completed
                    if not self._stopped and not completed:
                        raise GeminiApiError(tr("The Gemini response ended before it was complete."))
                    if not self._stopped and not chunks:
                        raise GeminiApiError(tr("Gemini returned no text. Try another model or a different prompt."))
        except (OSError, http.client.HTTPException):
            if not self._stopped:
                raise GeminiApiError(tr("Could not reach the Gemini API.")) from None
        except GeminiApiError:
            if not self._stopped:
                raise
        finally:
            if requested:
                on_event({"type": "usage_observation", "request_id": request_id, "usage": usage})
            if connection is not None:
                connection.close()
            with self._lock:
                stopped = self._stopped
                self._socket = None
                self._running = False
                self._stopped = False
        return {"status": "interrupted" if stopped else "completed", "session_id": None,
                "text": "".join(chunks), "usage": usage}

    def _model(self, model):
        ids = [identifier for identifier, _title in self.models]
        if not model:
            stable_flash = [
                (tuple(map(int, match.group(1).split("."))), identifier)
                for identifier in ids if (match := FLASH_VERSION.fullmatch(identifier))
            ]
            if stable_flash:
                model = max(stable_flash)[1]
            elif "gemini-flash-latest" in ids:
                model = "gemini-flash-latest"
            elif ids:
                model = ids[0]
        if not model or model not in ids or not MODEL_ID.fullmatch(model):
            raise GeminiApiError(tr("The selected Gemini model is unavailable. Refresh the model list."))
        return model

    @staticmethod
    def _receive(event, chunks, on_event):
        if failure := event.get("error"):
            if isinstance(failure, dict):
                status = failure.get("code")
                if type(status) is not int or not 400 <= status < 600:
                    status = {
                        "INVALID_ARGUMENT": 400, "UNAUTHENTICATED": 401, "PERMISSION_DENIED": 403,
                        "NOT_FOUND": 404, "RESOURCE_EXHAUSTED": 429, "UNAVAILABLE": 503,
                        "DEADLINE_EXCEEDED": 504,
                    }.get(failure.get("status"))
                if status is not None:
                    _check_status(status)
            raise GeminiApiError(tr("Gemini could not complete the request."))
        if (event.get("promptFeedback") or {}).get("blockReason"):
            raise GeminiApiError(tr("Gemini blocked this prompt."))
        candidates = event.get("candidates") or []
        if not candidates:
            return False
        candidate = candidates[0]
        finish = candidate.get("finishReason")
        if finish and finish not in {"STOP", "MAX_TOKENS", "FINISH_REASON_UNSPECIFIED"}:
            raise GeminiApiError(tr("Gemini could not complete the request."))
        for part in (candidate.get("content") or {}).get("parts") or []:
            text = part.get("text")
            if isinstance(text, str) and text and not part.get("thought"):
                chunks.append(text)
                on_event({"type": "text", "text": text})
        return finish in {"STOP", "MAX_TOKENS"}
