"""Read model quotas through Antigravity's native, non-interactive command."""

import json
import os
from pathlib import Path

from .antigravity import resolve_antigravity
from .i18n import tr
from .usage import UsageRow, UsageSnapshot, cli_read, fingerprint, number, timestamp


def antigravity_usage_context(executable=None):
    """Invalidate cached quota when the CLI's account/config state changes."""
    directory = Path.home() / ".gemini" / "antigravity-cli"
    stamps = []
    for filename in ("antigravity-oauth-token-unified", "settings.json"):
        path = directory / filename
        try:
            info = path.stat()
        except OSError:
            stamps.append((str(path), None))
        else:
            stamps.append((str(path), info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size))
    # Keep secrets in the CLI. File metadata and an opaque fingerprint suffice
    # to separate snapshots for different local authentication configurations.
    environment = tuple(os.environ.get(variable) for variable in (
        "GEMINI_API_KEY", "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_LOCATION",
    ))
    return fingerprint((resolve_antigravity(executable), stamps, environment))


class AntigravityUsageAdapter:
    def __init__(self, executable=None):
        self.executable = resolve_antigravity(executable)

    def read(self):
        if not self.executable:
            raise RuntimeError(tr("Set up this provider in Settings"))
        return self.parse(json.loads(cli_read([self.executable, "usage", "--json"])))

    @staticmethod
    def parse(payload):
        if not isinstance(payload, dict):
            raise ValueError("Expected an Antigravity usage result")
        if payload.get("status") != "SUCCESS":
            raise RuntimeError(tr("Check your Antigravity CLI sign-in and version. Model quotas require Antigravity CLI 1.5.22 or later and are unavailable in API key mode."))
        command = payload.get("command")
        if not isinstance(command, dict) or command.get("name") != "usage":
            raise ValueError("Expected an Antigravity quota report")
        data = command.get("data")
        groups = data.get("groups") if isinstance(data, dict) else None
        if not isinstance(groups, list) and groups is not None:
            raise ValueError("Expected a list of Antigravity quota groups")

        periods = {"5h": tr("5-hour session"), "weekly": tr("Weekly")}
        rows = []
        for group in groups or []:
            if not isinstance(group, dict):
                continue
            name = group.get("name")
            name = name if isinstance(name, str) and name else "Antigravity"
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                continue
            for bucket in buckets:
                if not isinstance(bucket, dict) or bucket.get("disabled") is True:
                    continue
                window = bucket.get("window")
                bucket_name = bucket.get("name")
                period = bucket_name if isinstance(bucket_name, str) else ""
                if isinstance(window, str):
                    period = periods.get(window.casefold(), period)
                fraction = number(bucket.get("remaining_fraction"))
                count = bucket.get("remaining_amount")
                rows.append(UsageRow(
                    name, period,
                    remaining=100 * fraction if fraction is not None and 0 <= fraction <= 1 else None,
                    resets_at=timestamp(bucket.get("reset_time")),
                    remaining_count=count if type(count) is int and count >= 0 else None,
                ))
        return UsageSnapshot(rows, "" if rows else tr("Antigravity did not return any model quotas."))
