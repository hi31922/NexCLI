"""Model and thinking choices reported by the installed Claude Code CLI."""

import json
import os
import shutil
import tempfile

from .providers import PROVIDERS
from .usage import cli_read


REQUEST_ID = "nexcli-models"


def parse_models(rows):
    """Build a CliProvider config from the CLI's list, or return None if it has no models."""
    models, efforts, automatic = {}, {}, {}
    default = default_efforts = None
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("value"), str) or not row["value"]:
            continue
        value = row["value"]
        # Full IDs keep a numbered choice on its version when an alias moves on.
        model = row.get("resolvedModel")
        if not isinstance(model, str) or not model:
            model = value
        levels = row.get("supportedEffortLevels")
        levels = tuple(level for level in levels if isinstance(level, str)) if isinstance(levels, list) else ()
        if value == "default":
            default, default_efforts = model, levels
            continue
        name = row.get("displayName")
        models.setdefault(model, name if isinstance(name, str) and name else model)
        efforts.setdefault(model, levels)
        if value != model and value.isalpha():
            automatic[value] = f"{value.capitalize()} (automatic version)"
            efforts[value] = levels
    if not models:
        return None
    if default and default != "default":
        models.setdefault(default, default)
        efforts.setdefault(default, default_efforts)
        # No model choice means the CLI's default, which has these levels.
        efforts[None] = default_efforts
    return {
        **PROVIDERS["claude"],
        "models": [*models.items(), *automatic.items()],
        "model_efforts": efforts,
        "default_model": default,
    }


def with_saved_model(config, saved):
    """Keep a saved choice selectable even when the current list omits it."""
    config = config or PROVIDERS["claude"]
    if not isinstance(saved, str) or not saved or saved in dict(config["models"]):
        return config
    caption = dict(PROVIDERS["claude"]["models"]).get(saved, saved)
    return {**config, "models": [*config["models"], (saved, caption)]}


def list_models(executable=None):
    """Ask the CLI to initialize and report its models. No prompt is sent."""
    command = shutil.which(os.path.expanduser(executable or "claude"))
    if not command:
        raise RuntimeError("Claude Code was not found.")
    request = {"type": "control_request", "request_id": REQUEST_ID, "request": {"subtype": "initialize"}}
    with tempfile.TemporaryDirectory(prefix="nexcli-models-") as cwd, tempfile.TemporaryFile() as stdin:
        stdin.write(json.dumps(request).encode() + b"\n")
        stdin.seek(0)
        text = cli_read([os.path.abspath(command), "--print", "--input-format", "stream-json",
                         "--output-format", "stream-json", "--verbose", "--no-session-persistence",
                         "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                         "--settings", '{"disableAllHooks":true}'], cwd=cwd, stdin=stdin)
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        response = event.get("response") if isinstance(event, dict) else None
        if not isinstance(response, dict) or response.get("request_id") != REQUEST_ID:
            continue
        details = response.get("response")
        config = parse_models(details.get("models")) if isinstance(details, dict) else None
        if config:
            return config
    raise RuntimeError("Claude Code did not report its models.")
