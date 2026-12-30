"""Codex and Claude Code permission modes and supported access requests."""

import json

from .i18n import tr


MODES = {
    "workspace-write": ("Ask for approval", "Edit the project. Ask before going outside the sandbox."),
    "untrusted": ("Ask before commands", "Ask before commands Codex considers untrusted."),
    "auto-review": ("Approve for me", "Let Codex review requests to go outside the sandbox."),
    "read-only": ("Read-only", "Read files with no edits or permission escalation."),
    "full-access": ("Full access", "Run with your account’s filesystem and network access without approval prompts."),
    "custom": ("Custom (config.toml)", "Use your Codex configuration. Select before the first message."),
}
CLAUDE_MODES = {
    "read-only": ("Read-only", "Claude can read and search files. It cannot edit files or run commands."),
    "edit-files": ("Edit files", "Claude can edit files in the project folder without asking. It cannot run commands."),
    "full-access": ("Full access", "Claude can edit any file and run any command from your account without asking."),
}
WORKSPACE_MODES = {"workspace-write", "untrusted", "auto-review"}


def claude_permission_args(mode):
    """Return the Claude CLI flags for a mode, treating unknown modes as read-only."""
    if mode == "full-access":
        return ["--permission-mode", "bypassPermissions", "--tools", "default"]
    if mode == "edit-files":
        return ["--permission-mode", "acceptEdits", "--tools", "Read,Glob,Grep,Edit,Write"]
    return ["--permission-mode", "plan", "--tools", "Read,Glob,Grep"]


def permission_overrides(mode, network=False):
    """Return the overrides for opening a thread and starting a turn."""
    if not isinstance(mode, str) or mode not in MODES:
        mode = "workspace-write"
    if mode == "custom":
        return {}, {}

    approval = "on-request"
    reviewer = "user"
    if mode == "full-access":
        sandbox, policy, approval = "danger-full-access", {"type": "dangerFullAccess"}, "never"
    elif mode == "read-only":
        sandbox, policy, approval = "read-only", {"type": "readOnly", "networkAccess": False}, "never"
    else:
        sandbox = "workspace-write"
        policy = {"type": "workspaceWrite", "networkAccess": network is True}
        if mode == "untrusted":
            approval = "untrusted"
        elif mode == "auto-review":
            reviewer = "auto_review"

    shared = {"approvalPolicy": approval, "approvalsReviewer": reviewer}
    thread = {"sandbox": sandbox, **shared}
    if sandbox == "workspace-write":
        thread["config"] = {
            "sandbox_workspace_write": {
                "network_access": policy["networkAccess"],
                "writable_roots": [],
            },
        }
    return thread, {"sandboxPolicy": policy, **shared}


def _path_line(access, path):
    if not isinstance(path, str) or not path.startswith("/") or not path.isprintable():
        return None
    if access == "read":
        verb = tr("Read")
    elif access == "write":
        verb = tr("Read and write")
    else:
        return None
    return f"{verb} {json.dumps(path, ensure_ascii=False)}"


def permission_request_summary(profile):
    """Describe every grant in a plain access request, or return None."""
    if not isinstance(profile, dict) or profile.keys() - {"network", "fileSystem"}:
        return None
    lines = []
    network = profile.get("network")
    if network is not None:
        if not isinstance(network, dict) or network.keys() - {"enabled"}:
            return None
        if network.get("enabled") is True:
            lines.append(tr("Access the network"))
        elif network.get("enabled") is not None:
            return None

    filesystem = profile.get("fileSystem")
    if filesystem is not None:
        if not isinstance(filesystem, dict) or filesystem.keys() - {"entries", "read", "write", "globScanMaxDepth"}:
            return None
        if filesystem.get("globScanMaxDepth") is not None:
            return None
        entries = filesystem.get("entries")
        if entries is not None:
            if not isinstance(entries, list) or filesystem.get("read") or filesystem.get("write"):
                return None
            for entry in entries:
                if not isinstance(entry, dict) or entry.keys() != {"access", "path"}:
                    return None
                path = entry["path"]
                if not isinstance(path, dict) or path.keys() != {"type", "path"} or path["type"] != "path":
                    return None
                line = _path_line(entry["access"], path["path"])
                if line is None:
                    return None
                lines.append(line)
        else:
            for access in ("read", "write"):
                paths = filesystem.get(access)
                if paths is None:
                    continue
                if not isinstance(paths, list):
                    return None
                for path in paths:
                    line = _path_line(access, path)
                    if line is None:
                        return None
                    lines.append(line)

    summary = "\n".join(lines)
    return summary if 0 < len(summary) <= 4000 else None
