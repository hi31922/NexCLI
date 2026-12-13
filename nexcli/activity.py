"""Format the public activity fields in Codex app-server events."""

from .i18n import tr


STATUS = {
    "inProgress": "Running",
    "completed": "Completed",
    "failed": "Failed",
    "declined": "Declined",
    "interrupted": "Interrupted",
}

AGENT_ACTION = {
    "spawnAgent": "Start agent",
    "sendInput": "Send input to agent",
    "resumeAgent": "Resume agent",
    "wait": "Wait for agents",
    "closeAgent": "Close agent",
    "sendMessage": "Message agent",
    "followupTask": "Assign agent a follow-up",
    "interruptAgent": "Interrupt agent",
    "listAgents": "List agents",
}

AGENT_ACTIVITY = {
    "started": "Agent started",
    "interacted": "Agent updated",
    "interrupted": "Agent interrupted",
    "completed": "Agent completed",
}


def with_status(title, item):
    status = STATUS.get(item.get("status"))
    return f"{title} · {tr(status)}" if status else title


def file_changes(item):
    changes = []
    for change in item.get("changes", []):
        kind = change.get("kind") or {}
        path = change.get("path")
        if not path:
            continue
        if kind.get("move_path"):
            changes.append(tr("Move {path} → {destination}", path=path, destination=kind['move_path']))
        else:
            action = {"add": tr("Add"), "delete": tr("Delete"), "update": tr("Edit")}.get(kind.get("type"), tr("Change"))
            changes.append(f"{action} {path}")
    return "\n".join(changes)


def activity_item(item):
    """Return a heading and body, or None for a non-activity item."""
    kind = item.get("type")
    if kind == "reasoning":
        summary = "\n\n".join(part.strip() for part in item.get("summary", []) if part.strip())
        return (tr("Thinking"), summary) if summary else None
    if kind == "plan":
        return tr("Plan"), item.get("text") or ""
    if kind == "commandExecution":
        command = (item.get("command") or "").strip()
        if len(command) > 500:
            command = command[:497] + "…"
        title = with_status(tr("Command"), item)
        if item.get("exitCode"):
            title += tr(" (exit {code})", code=item['exitCode'])
        return title, command
    if kind == "fileChange":
        return with_status(tr("File changes"), item), file_changes(item)
    if kind in ("mcpToolCall", "dynamicToolCall"):
        owner = item.get("server") or item.get("namespace")
        name = " / ".join(part for part in (owner, item.get("tool")) if part)
        return with_status(tr("Tool"), item), name
    if kind == "webSearch":
        action = item.get("action") or {}
        if action.get("type") == "openPage":
            return tr("Open web page"), action.get("url") or ""
        if action.get("type") == "findInPage":
            return tr("Find on web page"), action.get("pattern") or ""
        queries = action.get("queries") or []
        return tr("Web search"), "\n".join(queries) or action.get("query") or item.get("query") or ""
    if kind == "collabAgentToolCall":
        title = tr(AGENT_ACTION.get(item.get("tool"), "Agent action"))
        return with_status(title, item), item.get("model") or ""
    if kind == "subAgentActivity":
        title = tr(AGENT_ACTIVITY.get(item.get("kind"), "Agent activity"))
        return title, item.get("agentPath") or ""
    if kind == "imageView":
        return tr("View image"), item.get("path") or ""
    if kind == "imageGeneration":
        return with_status(tr("Image generation"), item), item.get("savedPath") or ""
    if kind == "contextCompaction":
        return tr("Summarize earlier context"), ""
    if kind == "sleep":
        return tr("Wait"), tr("{duration:g} seconds", duration=item.get('durationMs', 0) / 1000)
    return None


def plan_update(params):
    """Format the latest plan snapshot, including each step's status."""
    markers = {"pending": "○", "inProgress": "→", "completed": "✓"}
    lines = [
        f"{markers.get(step.get('status'), '○')} {step['step']}"
        for step in params.get("plan", [])
    ]
    sections = (params.get("explanation"), "\n".join(lines))
    return "\n\n".join(section for section in sections if section)
