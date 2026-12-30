"""Read-only usage adapters and account-scoped snapshots for the shared dialog."""

from dataclasses import dataclass, field
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo

from .i18n import tr


@dataclass
class UsageRow:
    name: str
    period: str = ""
    remaining: float | None = None
    used: int | None = None
    maximum: int | None = None
    resets_at: float | None = None
    local: bool = False
    remaining_count: int | None = None


@dataclass
class UsageSnapshot:
    rows: list = field(default_factory=list)
    note: str = ""
    updated: float = field(default_factory=time.time)


def number(value):
    if type(value) is int or (isinstance(value, float) and math.isfinite(value)):
        return value
    return None


def timestamp(value):
    numeric = number(value)
    if numeric is not None:
        return numeric if 0 < numeric < 253402300799 else None
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return timestamp(parsed.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return None


def remaining(used):
    value = number(used)
    return max(0, min(100, 100 - value)) if value is not None else None


def period_label(minutes, secondary=False):
    if not number(minutes) or minutes <= 0:
        return tr("Longer window") if secondary else tr("Current window")
    if minutes == 7 * 24 * 60:
        return tr("Weekly")
    if minutes % (24 * 60) == 0:
        return tr("{count}-day", count=minutes // (24 * 60))
    if minutes % 60 == 0:
        return tr("{count}-hour", count=minutes // 60)
    return tr("{count}-minute", count=minutes)


class CodexUsageAdapter:
    @staticmethod
    def merge(previous, update):
        """A rolling notification only updates fields supplied for its limit."""
        previous = previous or {}
        primary = previous.get("rateLimits") or {}
        primary_id = primary.get("limitId") or "codex"
        snapshots = dict(previous.get("rateLimitsByLimitId") or {})
        limit_id = update.get("limitId") or "codex"
        before = snapshots.get(limit_id) or (primary if limit_id == primary_id else {})
        merged = {**before, **{key: value for key, value in update.items() if value is not None}}
        for key in ("primary", "secondary"):
            if isinstance(update.get(key), dict):
                merged[key] = {**(before.get(key) or {}),
                               **{name: value for name, value in update[key].items() if value is not None}}
        merged["limitId"] = limit_id
        snapshots[limit_id] = merged
        if not primary or limit_id == primary_id:
            primary = merged
        return {"rateLimits": primary, "rateLimitsByLimitId": snapshots}

    @staticmethod
    def parse(payload):
        payload = payload if isinstance(payload, dict) else {}
        primary = payload.get("rateLimits")
        primary = primary if isinstance(primary, dict) else {}
        snapshots = payload.get("rateLimitsByLimitId")
        snapshots = dict(snapshots) if isinstance(snapshots, dict) else {}
        primary_id = primary.get("limitId") or "codex"
        if primary and primary_id not in snapshots:
            snapshots[primary_id] = primary
        rows = []
        for snapshot in snapshots.values():
            if not isinstance(snapshot, dict):
                continue
            name = snapshot.get("limitName") or snapshot.get("limitId") or "Codex"
            for key in ("primary", "secondary"):
                window = snapshot.get(key)
                if isinstance(window, dict):
                    rows.append(UsageRow(name, period_label(window.get("windowDurationMins"), key == "secondary"),
                                         remaining(window.get("usedPercent")), resets_at=timestamp(window.get("resetsAt"))))
        return UsageSnapshot(rows)


def fingerprint(value):
    """Opaque identity only. Credentials never enter snapshots or widgets."""
    return hashlib.sha256(str(value).encode()).hexdigest()


def cli_context(provider, executable):
    home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok") if provider == "grok" else Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    paths = [home / "auth.json"] if provider == "grok" else [home / ".credentials.json"]
    stamps = []
    for path in paths:
        try:
            stat = path.stat()
            stamps.append((str(path), stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
        except OSError:
            stamps.append((str(path), None))
    variables = ("XAI_API_KEY",) if provider == "grok" else (
        "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_BASE_URL")
    return fingerprint((executable, stamps, [(key, os.environ.get(key)) for key in variables]))


def cli_read(args, timeout=20, cwd=None, stdin=subprocess.DEVNULL):
    """Bound captured output and kill the process group on a timeout."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(args, stdin=stdin, stdout=output, stderr=errors,
                                   cwd=cwd, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise RuntimeError(tr("Usage request timed out.")) from None
        output.seek(0)
        data = output.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise RuntimeError(tr("Usage response was unreadable."))
        # CLI stderr can contain account details and billing links. Keep it out of the UI.
        if code:
            raise RuntimeError(tr("Usage is unavailable. Check the CLI sign-in and supported version."))
        return data.decode("utf-8", "replace")


class ClaudeUsageAdapter:
    def __init__(self, executable=None):
        self.executable = os.path.expanduser(executable or "claude")

    def read(self):
        executable = shutil.which(self.executable)
        if not executable:
            raise RuntimeError(tr("Set up this provider in Settings"))
        version = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", cli_read([executable, "--version"]))
        if not version or tuple(map(int, version.groups())) < (2, 1, 273):
            raise RuntimeError(tr("Claude Code 2.1.273 or later is required for a structured /usage report."))
        help_text = cli_read([executable, "--help"])
        if "--safe-mode" not in help_text:
            raise RuntimeError(tr("This Claude Code version cannot isolate a read-only /usage query. Run /usage inside Claude Code."))
        auth = json.loads(cli_read([executable, "auth", "status"]))
        if not auth.get("loggedIn"):
            raise RuntimeError(tr("Usage is unavailable. Check the CLI sign-in and supported version."))
        # /usage is a built-in local command, documented with SDKUsageReport.
        # Safe mode keeps subscription authentication and disables customizations.
        with tempfile.TemporaryDirectory(prefix="nexcli-usage-") as cwd:
            text = cli_read([executable, "--safe-mode", "--print", "/usage", "--output-format", "stream-json",
                             "--verbose", "--no-session-persistence", "--tools", "",
                             "--strict-mcp-config", "--settings", '{"disableAllHooks":true}'], cwd=cwd)
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("usage_report"), dict):
                # Recheck identity because the user may switch accounts during retrieval.
                after = json.loads(cli_read([executable, "auth", "status"]))
                if auth != after:
                    raise RuntimeError(tr("The provider account changed. Refreshing usage…"))
                return self.parse(event["usage_report"])
        raise RuntimeError(tr("Claude Code did not return a supported /usage report."))

    @staticmethod
    def parse(report):
        rows = []
        limits = (report.get("rate_limits") or {}).get("limits") or []
        for meter in limits:
            if not isinstance(meter, dict):
                continue
            kind = meter.get("kind")
            if kind == "session":
                period = tr("5-hour session")
            elif kind in {"weekly_all", "weekly_scoped"}:
                period = tr("Weekly")
            else:
                period = str(meter.get("group") or kind or tr("Current window"))
            scope = meter.get("scope") or {}
            names = [(scope.get(key) or {}).get("display_name") for key in ("model", "surface")]
            name = " · ".join(name for name in names if isinstance(name, str) and name) or "Claude Code"
            rows.append(UsageRow(name, period, remaining(meter.get("percent")), resets_at=timestamp(meter.get("resets_at"))))
        return UsageSnapshot(rows)


class GrokUsageAdapter:
    def __init__(self, executable=None):
        from .grok_build import GrokBuildProvider
        self.executable = GrokBuildProvider(executable)._resolve_executable()

    def read(self):
        if not self.executable:
            raise RuntimeError(tr("Set up this provider in Settings"))
        try:
            payload = json.loads(cli_read([self.executable, "usage", "--json"]))
        except RuntimeError:
            raise RuntimeError(tr("Grok Build cannot report plan usage on this CLI connection. Check the CLI sign-in; /usage may be available inside Grok.")) from None
        return self.parse(payload)

    @staticmethod
    def parse(payload):
        # Accept only explicit quota percentages and periods from the CLI.
        # Monetary/credit balances are deliberately excluded.
        if payload.get("status") != "ok":
            raise RuntimeError(tr("Grok Build cannot report plan usage on this CLI connection. Check the CLI sign-in; /usage may be available inside Grok."))
        period = payload.get("period")
        period_name = {"weekly": tr("Weekly"), "monthly": tr("Monthly")}.get(period, tr("Current window"))
        rows = [UsageRow("Grok Build", period_name, remaining(payload.get("usedPercent")),
                         resets_at=timestamp(payload.get("resetsAt")))]
        return UsageSnapshot(rows, tr("Some usage information is unavailable.") if payload.get("partialFailure") else "")


class GeminiUsageAdapter:
    """Only observed requests. An API key cannot read project-wide quota metrics."""
    def __init__(self):
        self.requests = {}

    def record(self, event):
        request_id = event["request_id"]
        if event["type"] == "usage_request":
            self.requests[request_id] = {"at": event["at"], "model": event["model"], "usage": None}
        elif request_id in self.requests:
            usage = event.get("usage")
            self.requests[request_id]["usage"] = usage if isinstance(usage, dict) else None

    def read(self, model, now=None):
        now = now if now is not None else time.time()
        pacific = ZoneInfo("America/Los_Angeles")
        local = dt.datetime.fromtimestamp(now, pacific)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), pacific).timestamp()
        # Retain today's observations plus the rolling minute across midnight.
        self.requests = {key: value for key, value in self.requests.items() if value["at"] >= min(start.timestamp(), now - 60)}
        rows = []
        observed = [value for value in self.requests.values() if value["model"] == model]
        for period, since, token_field in (("minute", now - 60, "promptTokenCount"), ("day", start.timestamp(), "totalTokenCount")):
            if period == "day":
                values = [value for value in observed if value["at"] >= since]
            else:
                values = [value for value in observed if value["at"] > since]
            counts = [number((value["usage"] or {}).get(token_field)) for value in values]
            total = int(sum(counts)) if all(value is not None for value in counts) else None
            reset = end if period == "day" else None
            rows.append(UsageRow(model or "Gemini API", "RPM" if period == "minute" else "RPD", used=len(values), resets_at=reset, local=True))
            rows.append(UsageRow(model or "Gemini API", "TPM" if period == "minute" else "TPD", used=total, resets_at=reset, local=True))
        rows.append(UsageRow("Gemini API", tr("Project-wide quotas")))
        return UsageSnapshot(rows, tr("Locally measured in NexCLI since app startup, for this API key and model. Project totals and maximum allowances are unavailable. TPM counts observed input tokens; TPD counts observed total tokens and may not match a model's quota rules. Daily observations reset at midnight Pacific time."), now)
