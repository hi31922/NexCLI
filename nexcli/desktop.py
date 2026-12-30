"""Freedesktop launcher and opt-in Hyprland shortcut."""

import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import tempfile

from . import APP_ID, APP_NAME
from .i18n import tr


GLOBAL_SHORTCUT_LABEL = "Super+Shift+N"
PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
SHORTCUT_DESCRIPTION = f"New {APP_NAME} chat"
SHORTCUT_KEY = "SUPER + SHIFT + n"
SHIFT_SUPER_MASK = (1 << 0) | (1 << 6)
XKB_N_KEYCODE = 57
OWNED_SCRIPT = f"-- Managed by {APP_NAME}\n"
LEGACY_OWNED_SCRIPT = "-- Managed by Codex Desktop\n"
INCLUDE_MARKER = "-- Codex Desktop global shortcut"


def xdg_directory(variable, fallback):
    value = os.environ.get(variable)
    return Path(value) if value and Path(value).is_absolute() else Path.home() / fallback


def _executable_path():
    return Path.home() / ".local/bin/nexcli"


def provider_search_path():
    home = Path.home()
    paths = [
        str(home / ".local/bin"), str(home / ".local/npm/bin"),
        *os.environ.get("PATH", "").split(os.pathsep),
        "/usr/local/bin", "/usr/bin", "/bin", "/usr/local/sbin", "/usr/sbin", "/sbin",
    ]
    return os.pathsep.join(dict.fromkeys(path for path in paths if path))


def _application_command():
    launcher = PROJECT_DIR / "NexCLI"
    executable = launcher if launcher.is_file() and os.access(launcher, os.X_OK) else _executable_path()
    return ["/usr/bin/env", f"PATH={provider_search_path()}", str(executable)]


def _desktop_argument(value):
    escaped = value.replace("%", "%%")
    for character in '\\"`$':
        escaped = escaped.replace(character, "\\" + character)
    # Desktop Entry string escaping runs before Exec argument escaping.
    return '"' + escaped.replace("\\", "\\\\") + '"'


def install_desktop():
    data_dir = xdg_directory("XDG_DATA_HOME", ".local/share")
    desktop_file = data_dir / "applications" / f"{APP_ID}.desktop"
    icon = data_dir / "icons/hicolor/scalable/apps" / f"{APP_ID}.svg"
    executable = _executable_path()
    executable.parent.mkdir(parents=True, exist_ok=True)
    _write_text(executable, f"""#!/usr/bin/python3
import sys
sys.path.insert(0, {str(PROJECT_DIR)!r})
from nexcli.__main__ import main
raise SystemExit(main())
""")
    executable.chmod(0o755)
    command = " ".join(map(_desktop_argument, _application_command()))
    icon.parent.mkdir(parents=True, exist_ok=True)
    _write_text(icon, (PACKAGE_DIR / "icon.svg").read_text(encoding="utf-8"))
    desktop_file.parent.mkdir(parents=True, exist_ok=True)
    _write_text(desktop_file, f"""[Desktop Entry]
Type=Application
Name={APP_NAME}
Comment=Chat with Codex and work on local projects
Comment[tr]=Codex ile sohbet et ve yerel projelerinde çalış
Comment[fr]=Discutez avec Codex et travaillez sur vos projets locaux
Comment[ru]=Общайтесь с Codex и работайте над локальными проектами
Exec={command}
Icon={APP_ID}
StartupWMClass={APP_ID}
Terminal=false
StartupNotify=true
Categories=Development;
Actions=NewChat;

[Desktop Action NewChat]
Name=New Chat
Name[tr]=Yeni sohbet
Name[fr]=Nouvelle discussion
Name[ru]=Новый чат
Exec={command} --new-chat
""")
    return desktop_file


def _write_text(path, content):
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(content.encode("utf-8"))
            output.close()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _hyprland_config():
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or not shutil.which("hyprctl"):
        return None
    override = os.environ.get("HYPRLAND_CONFIG")
    config = Path(override) if override else xdg_directory("XDG_CONFIG_HOME", ".config") / "hypr/hyprland.lua"
    if config.is_absolute() and config.is_file() and config.suffix == ".lua":
        return config.resolve()
    return None


def shortcut_state():
    try:
        config = _hyprland_config()
        if config:
            text = config.read_text(encoding="utf-8")
            return "enabled" if INCLUDE_MARKER in text else "disabled"
    except (OSError, UnicodeError):
        pass
    return "unavailable"


def _hyprctl(*args):
    try:
        result = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=2, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(tr("Could not reach your Hyprland session.")) from error
    return result.stdout.strip()


def _global_n_bindings():
    try:
        bindings = json.loads(_hyprctl("-j", "binds"))
    except ValueError as error:
        raise RuntimeError(tr("Hyprland did not report its current shortcuts.")) from error
    if not isinstance(bindings, list):
        raise RuntimeError(tr("Hyprland did not report its current shortcuts."))
    return [bind for bind in bindings
            if isinstance(bind, dict) and bind.get("modmask") == SHIFT_SUPER_MASK
            and bind.get("submap", "") in ("", "reset")
            and (str(bind.get("key", "")).casefold() == "n" or bind.get("keycode") == XKB_N_KEYCODE)]


def set_shortcut_enabled(enabled):
    try:
        _set_shortcut_enabled(enabled)
    except (OSError, UnicodeError) as error:
        raise RuntimeError(tr("Could not update the Hyprland shortcut. {error}", error=error)) from error


def _set_shortcut_enabled(enabled):
    config = _hyprland_config()
    if config is None:
        raise RuntimeError(tr("The global shortcut requires a Hyprland session with a Lua config."))
    binding_path = config.parent / "codex-desktop-shortcuts.lua"
    include_line = f"dofile({json.dumps(str(binding_path), ensure_ascii=False)}) {INCLUDE_MARKER}"
    include_block = f"\n{include_line}\n"
    config_text = config.read_bytes().decode("utf-8")
    if INCLUDE_MARKER in config_text and include_line not in config_text.splitlines():
        raise RuntimeError(tr("The NexCLI shortcut include was edited in Hyprland’s config."))
    already_enabled = include_line in config_text.splitlines()
    if enabled == already_enabled:
        return

    if enabled and _global_n_bindings():
        raise RuntimeError(tr("{shortcut} is already assigned in Hyprland.", shortcut=GLOBAL_SHORTCUT_LABEL))

    previous_binding = binding_path.read_text(encoding="utf-8") if binding_path.exists() else None
    if enabled and previous_binding is not None and not previous_binding.startswith((OWNED_SCRIPT, LEGACY_OWNED_SCRIPT)):
        raise RuntimeError(tr("The file {name} already exists in your Hyprland config directory.", name=binding_path.name))

    if enabled:
        command = json.dumps(shlex.join([*_application_command(), "--new-chat"]), ensure_ascii=False)
        _write_text(binding_path, OWNED_SCRIPT +
                    f'hl.bind("{SHORTCUT_KEY}", hl.dsp.exec_cmd({command}), '
                    f'{{ description = "{SHORTCUT_DESCRIPTION}" }})\n')
        changed_config = config_text + include_block
    elif include_block in config_text:
        changed_config = config_text.replace(include_block, "", 1)
    else:
        changed_config = "".join(line for line in config_text.splitlines(keepends=True)
                                 if line.rstrip("\r\n") != include_line)

    try:
        if config.read_bytes().decode("utf-8") != config_text:
            raise RuntimeError(tr("Your Hyprland config changed while updating the shortcut. Try again."))
        _write_text(config, changed_config)
        if _hyprctl("reload", "config-only") != "ok":
            raise RuntimeError(tr("Hyprland did not reload its configuration."))
        if enabled and not any(bind.get("description") == SHORTCUT_DESCRIPTION for bind in _global_n_bindings()):
            raise RuntimeError(tr("Hyprland did not register the shortcut. Check which Lua config it is using."))
    except (OSError, RuntimeError):
        if enabled:
            if previous_binding is None:
                binding_path.unlink(missing_ok=True)
            else:
                _write_text(binding_path, previous_binding)
        if config.read_bytes().decode("utf-8") == changed_config:
            _write_text(config, config_text)
        try:
            _hyprctl("reload", "config-only")
        except RuntimeError:
            pass
        raise

    if not enabled and previous_binding is not None and previous_binding.startswith((OWNED_SCRIPT, LEGACY_OWNED_SCRIPT)):
        binding_path.unlink()
