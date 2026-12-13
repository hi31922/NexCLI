"""Private desktop settings and history for providers without local thread listing."""

import json
import mimetypes
import os
import tempfile
from pathlib import Path

from .i18n import tr


def xdg_path(variable, fallback):
    base = Path(os.environ.get(variable) or Path.home() / fallback)
    legacy = base / "codex-desktop"
    # Keep existing paths, including the workspace referenced by saved threads.
    return legacy if legacy.is_dir() else base / "nexcli"


class LocalState:
    def __init__(self):
        self.config_file = xdg_path("XDG_CONFIG_HOME", ".config") / "settings.json"
        self.data_dir = xdg_path("XDG_DATA_HOME", ".local/share")
        self.history_file = self.data_dir / "provider-chats.json"
        stored = self.read(self.config_file, {})
        legacy_project = stored.pop("project", None)
        if "projects" not in stored and isinstance(legacy_project, str) and legacy_project:
            # The old shared default belonged to the original Codex workspace.
            stored["projects"] = {"codex": legacy_project}
        self.settings = {
            "provider": "codex",
            "projects": {},
            "all_projects": True,
            "connect_on_launch": False,
            "sandbox": "workspace-write",
            "commands": {},
            "picks": {},
            **stored,
        }
        for setting, entry_type in (("commands", str), ("picks", dict), ("projects", str)):
            entries = self.settings[setting]
            self.settings[setting] = ({key: value for key, value in entries.items() if isinstance(value, entry_type)}
                                      if isinstance(entries, dict) else {})
        self.history = self.read(self.history_file, {})

    @staticmethod
    def read(path, fallback):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return fallback
        except (OSError, ValueError) as error:
            raise RuntimeError(tr("Could not read {name}: {error}", name=path.name, error=error)) from error
        if not isinstance(data, dict):
            raise RuntimeError(tr("{name} must contain a JSON object.", name=path.name))
        return data

    @staticmethod
    def write(path, data):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=path.parent, mode="w", encoding="utf-8", delete=False
        ) as file:
            temporary = Path(file.name)
            try:
                json.dump(data, file, ensure_ascii=False, indent=2)
                file.flush()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    def save_settings(self):
        self.write(self.config_file, self.settings)

    def save_history(self):
        self.write(self.history_file, self.history)

    def project_for(self, provider):
        return self.settings["projects"].get(provider) or ""

    def set_project(self, provider, path):
        if path:
            self.settings["projects"][provider] = path
        else:
            self.settings["projects"].pop(provider, None)

    def workspace_path(self, provider):
        """Return the effective folder for display and history queries."""
        project = self.project_for(provider)
        return Path(project) if project else Path.home()

    def workspace(self, provider):
        directory = self.workspace_path(provider)
        if not directory.is_dir():
            raise ValueError(tr("The selected project folder is missing. Choose another folder."))
        return str(directory)


IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def is_image(path):
    return mimetypes.guess_type(path)[0] in IMAGE_TYPES


def codex_input(text, files, image_allowed):
    parts = []
    references = []
    for filename in files:
        path = Path(filename)
        if not path.is_file():
            raise ValueError(tr("{name} is missing or is no longer a regular file.", name=path.name))
        if is_image(path):
            if not image_allowed:
                raise ValueError(tr("This model does not accept images. Choose another model."))
            if path.stat().st_size > MAX_IMAGE_BYTES:
                raise ValueError(tr("{name} exceeds the 20 MB image limit.", name=path.name))
            parts.append({"type": "localImage", "path": str(path)})
        else:
            references.append(str(path))
    if references:
        text += "\n\nAttached local files (read these paths as needed):\n" + "\n".join(
            json.dumps(path, ensure_ascii=False) for path in references
        )
    if text.strip():
        parts.insert(0, {"type": "text", "text": text.strip(), "text_elements": []})
    return parts
