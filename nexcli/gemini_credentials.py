"""Optional Gemini API key persistence through the desktop's Secret Service."""

import gi
from gi.repository import GLib

try:
    gi.require_version("Secret", "1")
    from gi.repository import Secret
except (ImportError, ValueError):
    Secret = None


ATTRIBUTES = {"provider": "gemini"}


def _schema():
    return Secret.Schema.new(
        "io.github.CodexDesktop.ProviderKey",
        Secret.SchemaFlags.NONE,
        {"provider": Secret.SchemaAttributeType.STRING},
    )


def load_key() -> str | None:
    """Load a saved key on a worker thread."""
    if Secret is None:
        return None
    try:
        return Secret.password_lookup_sync(_schema(), ATTRIBUTES, None)
    except GLib.Error:
        return None


def save_key(value: str) -> bool:
    """Store the key in the user's default keyring on a worker thread."""
    if Secret is None or not value or "\0" in value:
        return False
    try:
        return Secret.password_store_sync(
            _schema(), ATTRIBUTES, Secret.COLLECTION_DEFAULT,
            "NexCLI Gemini API key", value, None,
        )
    except GLib.Error:
        return False


def forget_key() -> bool:
    """Remove the saved key from the user's keyring on a worker thread."""
    if Secret is None:
        return False
    try:
        return Secret.password_clear_sync(_schema(), ATTRIBUTES, None)
    except GLib.Error:
        return False
