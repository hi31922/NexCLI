#!/usr/bin/python3
"""A GTK desktop client for local coding agents."""

import datetime
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from . import APP_ID, APP_NAME
from .activity import activity_item, plan_update
from .antigravity import AntigravityProvider
from .antigravity_models import list_models as list_antigravity_models
from .claude_models import list_models as list_claude_models, with_saved_model
from .antigravity_usage import AntigravityUsageAdapter, antigravity_usage_context
from .chat_scroll import ChatScroll
from .cloud import CLOUD, CloudClient, account_scope, bridge_path, cloud_input, cloud_turn
from .codex_client import CodexClient
from .desktop import GLOBAL_SHORTCUT_LABEL, set_shortcut_enabled, shortcut_state
from .downloads import file_links, stage_download
from .gemini_api import GeminiApiError, GeminiApiProvider, list_models as list_gemini_models
from .gemini_credentials import forget_key, load_key, save_key
from .grok_build import GrokBuildProvider
from .i18n import LANGUAGES, LANGUAGE_NAMES, set_language, tr
from .local_state import IMAGE_TYPES, LocalState, codex_input
from .permissions import CLAUDE_MODES, MODES, WORKSPACE_MODES, permission_overrides, permission_request_summary
from .providers import CliProvider
from .question_dialog import QuestionDialog
from .turn_errors import turn_error_text
from .usage import (ClaudeUsageAdapter, CodexUsageAdapter, GeminiUsageAdapter, GrokUsageAdapter,
                    cli_context, fingerprint)


PROVIDERS = {"codex": "Codex", CLOUD: "Codex Cloud", "claude": "Claude Code", "gemini-api": "Gemini API", "grok": "Grok Build",
             "antigravity": "Antigravity", "gemini": "Gemini CLI"}
CODEX_PROVIDERS = ("codex", CLOUD)
ACTIVE_PROVIDERS = (*CODEX_PROVIDERS, "claude", "gemini-api", "grok", "antigravity")
CLI_USAGE_ADAPTERS = {"claude": ClaudeUsageAdapter, "grok": GrokUsageAdapter, "antigravity": AntigravityUsageAdapter}
SOURCE_DIR = Path(__file__).resolve().parent


def dispatch(callback, *args):
    def invoke():
        callback(*args)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(invoke)


def label(text="", css=None, wrap=False):
    widget = Gtk.Label(label=text, xalign=0, wrap=wrap)
    if wrap:
        widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if css:
        widget.add_css_class(css)
    return widget


def button(text=None, *, icon=None, tip=None, css="flat", action=None):
    widget = Gtk.Button()
    if text is not None:
        widget.set_label(text)
    elif icon:
        widget.set_icon_name(icon)
    if css:
        widget.add_css_class(css)
    if tip:
        widget.set_tooltip_text(tip)
        widget.update_property([Gtk.AccessibleProperty.LABEL], [tip])
    if action:
        widget.connect("clicked", lambda _button: action())
    return widget


def clear(box):
    while child := box.get_first_child():
        box.remove(child)


def error_text(error):
    return error.get("message", str(error)) if isinstance(error, dict) else str(error)


def assistant_text(item):
    moderation = item.get("moderation") or {}
    display = moderation.get("display") or {}
    mode = display.get("mode")
    if mode in {"hide", "block"} or (moderation.get("moderated") and mode != "show"):
        return tr("This response is unavailable.")
    return item["text"]


def short_path(path):
    if not path:
        return tr("Choose folder")
    path = Path(path)
    return path.name or str(path)


@dataclass
class Chat:
    provider: str
    cwd: str = ""
    id: str | None = None
    title: str = ""
    messages: list = field(default_factory=list)
    draft: str = ""
    files: list = field(default_factory=list)
    loading: bool = False
    read_client: object = None
    older_cursor: str | None = None
    read_error: str = ""
    stream_lost: bool = False
    resumed: bool = False
    turn_id: str | None = None
    turn_failure: tuple | None = None
    turn_message_start: int = 0
    adapter: object = None
    previous_session: str | None = None
    buffering: bool = False
    commentary_items: set = field(default_factory=set)
    summary_parts: dict = field(default_factory=dict)
    mcp_items: set = field(default_factory=set)
    access_mode: str | None = None
    command_network: bool = False
    uses_custom_permissions: bool = False

    def add(self, role, text, item_id=None, title=""):
        message = {"role": role, "text": text, "id": item_id or uuid.uuid4().hex}
        if title:
            message["title"] = title
        self.messages.append(message)
        return message

    def add_item(self, item):
        kind = item["type"]
        if kind == "userMessage":
            lines = []
            for part in item.get("content", []):
                if part["type"] == "text":
                    lines.append(part["text"])
                elif part["type"] == "localImage":
                    lines.append(tr("[Image: {name}]", name=Path(part['path']).name))
                elif part["type"] == "image":
                    lines.append(tr("[Image]"))
            self.add("user", "\n".join(lines), item.get("id"))
        elif kind == "agentMessage":
            commentary = item.get("phase") == "commentary"
            self.add("activity" if commentary else "assistant", assistant_text(item),
                     item.get("id"), tr("Progress") if commentary else "")
        elif formatted := activity_item(item):
            title, text = formatted
            self.add("activity", text, item["id"], title)


class Window(Adw.ApplicationWindow):
    def __init__(self, app, state):
        set_language(state.settings.get("language", "system"))
        super().__init__(application=app, title=APP_NAME, default_width=1160, default_height=790)
        self.add_css_class("chat-window")
        self.state = state
        self.prefs = state.settings
        active_provider = self.prefs.get("provider", "codex")
        if active_provider == "gemini":
            active_provider = "gemini-api"
        self.chat = Chat(active_provider if active_provider in ACTIVE_PROVIDERS else "codex")
        self.chats = {}
        self.running = None
        self.client = None
        self.cloud = None
        self.cloud_scope = None
        self.cloud_error = ""
        self.cloud_refresh_source = 0
        self.history_filter = "all"
        self.question_dialogs = {}
        self.ready = False
        self.account = None
        self.account_checked = False
        self.account_request = 0
        self.login_url = None
        self.login_id = None
        self.rates = None
        self.usage_error = ""
        self.usage_dialog = None
        self.usage_box = None
        self.usage_timer = 0
        self.usage_display_key = None
        self.usage_snapshots = {}
        self.usage_errors = {}
        self.usage_pending = {}
        self.usage_attempts = {}
        self.gemini_usage = {}
        self.antigravity_models = {}
        self.antigravity_models_pending = set()
        self.claude_models = {}
        self.claude_models_pending = set()
        self.models = []
        self.gemini_key = None
        self.gemini_models = []
        self.gemini_remembered = bool(self.prefs.get("gemini_key_saved"))
        self.gemini_loaded = False
        self.gemini_busy = False
        self.gemini_message = ""
        self.refresh_gemini_dialog = None
        self.closing = False
        self.recent = []
        self.next_cursor = None
        self.history_request = 0
        self.history_cwd = None
        self.message_labels = {}
        self.pending_paints = {}
        self.paint_source = 0
        self.rendered_chat = None
        self.updating_picks = False

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        layout = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toasts.set_child(layout)
        self.header = Gtk.HeaderBar(show_title_buttons=True)
        self.header.add_css_class("chat-header")
        self.header.set_title_widget(Gtk.Label(label=""))
        layout.append(self.header)
        self.header.pack_start(button(icon="sidebar-show-symbolic", tip=tr("Toggle sidebar"), action=self.toggle_sidebar))
        self.heading = label(tr("New chat"))
        self.heading.set_ellipsize(Pango.EllipsizeMode.END)
        self.heading.set_max_width_chars(36)
        self.header.pack_start(self.heading)
        self.connection = button(tr("Connect"), action=self.connect_or_settings)
        self.header.pack_end(self.connection)

        self.split = Adw.OverlaySplitView(show_sidebar=True, min_sidebar_width=216, max_sidebar_width=265)
        self.split.set_vexpand(True)
        layout.append(self.split)
        self.split.set_sidebar(self.build_sidebar())
        self.split.set_content(self.build_chat())
        breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760px"))
        breakpoint.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(breakpoint)

        self.install_actions()
        self.render_chat()
        self.connect("notify::is-active", self.on_window_active)
        self.connect("close-request", self.on_close)

    def build_sidebar(self):
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        sidebar.add_css_class("sidebar")
        for side in ("top", "bottom", "start", "end"):
            getattr(sidebar, f"set_margin_{side}")(0)
        pad = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=12, margin_start=12, margin_end=12)
        sidebar.append(pad)
        new = button(css="new-chat", action=self.new_chat, tip=tr("New chat (Ctrl+N)"))
        row = Gtk.Box(spacing=8)
        row.append(Gtk.Image.new_from_icon_name("list-add-symbolic"))
        title = label(tr("New chat"))
        title.set_hexpand(True)
        row.append(title)
        row.append(label("Ctrl+N", "keyhint"))
        new.set_child(row)
        pad.append(new)
        cloud = button(css="flat", tip=tr("New cloud chat"), action=lambda: self.new_chat(CLOUD))
        cloud.add_css_class("sidebar-action")
        row = Gtk.Box(spacing=8)
        row.append(Gtk.Image.new_from_icon_name("weather-overcast-symbolic"))
        row.append(label(tr("New cloud chat")))
        cloud.set_child(row)
        pad.append(cloud)
        history_header = Gtk.Box(spacing=4)
        self.recent_heading = label(tr("RECENT CHATS"), "section-label")
        self.recent_heading.set_margin_start(5)
        self.recent_heading.set_hexpand(True)
        history_header.append(self.recent_heading)
        history_header.append(button(icon="view-refresh-symbolic", tip=tr("Refresh chats"), action=self.refresh_chats))
        pad.append(history_header)
        filters = Gtk.Box(homogeneous=True, spacing=3)
        filters.add_css_class("chat-filters")
        self.history_filters = {}
        for key, caption in (("all", tr("All")), ("local", tr("Local")), ("cloud", tr("Cloud"))):
            toggle = Gtk.ToggleButton(label=caption)
            toggle.add_css_class("flat")
            if key == "all":
                toggle.set_active(True)
            else:
                toggle.set_group(self.history_filters["all"])
            toggle.connect("toggled", self.filter_history, key)
            self.history_filters[key] = toggle
            filters.append(toggle)
        pad.append(filters)
        self.history = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_start=12, margin_end=12)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.history_scroll = ChatScroll(scroll, follow_end=False)
        scroll.set_child(self.history)
        sidebar.append(scroll)
        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3,
                         margin_bottom=12, margin_start=12, margin_end=12)
        for caption, icon, fn in ((tr("Usage"), "power-profile-performance-symbolic", self.show_usage),
                                  (tr("Settings"), "emblem-system-symbolic", self.show_settings)):
            control = button(css="flat", tip=caption, action=fn)
            control.add_css_class("sidebar-action")
            content = Gtk.Box(spacing=9)
            content.append(Gtk.Image.new_from_icon_name(icon))
            content.append(label(caption))
            control.set_child(content)
            footer.append(control)
        sidebar.append(footer)
        return sidebar

    def build_chat(self):
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        strip = Gtk.Box(spacing=6)
        strip.add_css_class("workspace-strip")
        pane.append(strip)
        self.project = button(tr("Choose folder"), tip=tr("Choose a project folder"), css="flat", action=self.choose_project)
        self.project.add_css_class("selection")
        strip.append(self.project)
        spacer = Gtk.Box(hexpand=True)
        strip.append(spacer)
        self.provider = Gtk.DropDown.new_from_strings([PROVIDERS[key] for key in ACTIVE_PROVIDERS])
        self.provider.set_tooltip_text(tr("Provider"))
        self.provider.connect("notify::selected", self.change_provider)
        strip.append(self.provider)
        self.model = Gtk.DropDown.new_from_strings([tr("Default model")])
        self.model.set_tooltip_text(tr("Model"))
        self.model.connect("notify::selected", self.change_model)
        strip.append(self.model)
        self.effort = Gtk.DropDown.new_from_strings([tr("Default thinking")])
        self.effort.set_tooltip_text(tr("Thinking level"))
        self.effort.connect("notify::selected", self.change_effort)
        strip.append(self.effort)

        self.scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.chat_scroll = ChatScroll(self.scroll)
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(self.scroll, "messages")
        self.empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9,
                             valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER, margin_start=25, margin_end=25)
        self.empty_title = label(tr("Start a new chat"), "empty-title", wrap=True)
        self.empty_title.set_xalign(.5)
        self.empty_copy = label("", "empty-copy", wrap=True)
        self.empty_copy.set_xalign(.5)
        self.empty.append(self.empty_title)
        self.empty.append(self.empty_copy)
        self.stack.add_named(self.empty, "empty")
        pane.append(self.stack)

        fill = Adw.Clamp(maximum_size=840, tightening_threshold=680)
        self.messages = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=25,
                                margin_top=25, margin_bottom=25, margin_start=22, margin_end=22)
        fill.set_child(self.messages)
        self.scroll.set_child(fill)

        composer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7,
                           margin_start=17, margin_end=17, margin_top=5, margin_bottom=5)
        composer.add_css_class("composer")
        self.files_bar = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=5, row_spacing=5)
        composer.append(self.files_bar)
        input_stack = Gtk.Overlay()
        self.input = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8,
                                  left_margin=8, right_margin=8, accepts_tab=False)
        self.input.update_property([Gtk.AccessibleProperty.LABEL], [tr("Message")])
        self.input.get_buffer().connect("changed", self.input_changed)
        self.input_preedit = False
        self.input.connect("preedit-changed", self.input_preedit_changed)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.input_key_pressed)
        self.input.add_controller(keys)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                      max_content_height=175, min_content_height=49)
        scroller.set_child(self.input)
        input_stack.set_child(scroller)
        self.placeholder = label(tr("Message…"), "muted")
        self.placeholder.set_margin_start(8)
        self.placeholder.set_margin_top(8)
        self.placeholder.set_halign(Gtk.Align.START)
        self.placeholder.set_valign(Gtk.Align.START)
        self.placeholder.set_can_target(False)
        input_stack.add_overlay(self.placeholder)
        composer.append(input_stack)
        actions = Gtk.Box(spacing=6)
        self.attach = button(icon="mail-attachment-symbolic", tip=tr("Attach images or files"), action=self.choose_files)
        actions.append(self.attach)
        actions.append(self.build_access_menu())
        self.status = label("", "composer-note")
        self.status.set_hexpand(True)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        actions.append(self.status)
        self.stop = button(icon="media-playback-stop-symbolic", tip=tr("Stop response"), action=self.stop_turn)
        actions.append(self.stop)
        self.send = button(icon="go-up-symbolic", tip=tr("Send message (Enter)"), css="send", action=self.send_turn)
        actions.append(self.send)
        composer.append(actions)
        composer_clamp = Adw.Clamp(maximum_size=840, tightening_threshold=680)
        composer_clamp.set_child(composer)
        pane.append(composer_clamp)
        hint = label(tr("Enter to send · Shift+Enter for a new line"), "composer-note")
        hint.set_halign(Gtk.Align.CENTER)
        hint.set_margin_bottom(10)
        pane.append(hint)
        return pane

    def build_access_menu(self):
        self.access = Gtk.MenuButton(tooltip_text=tr("Codex permissions"))
        self.access.add_css_class("access-selector")
        self.access_menu = Gtk.Popover()
        self.access.set_popover(self.access_menu)
        menu = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       margin_top=5, margin_bottom=5, margin_start=5, margin_end=5)
        self.access_menu.set_child(menu)
        self.access_rows = {}
        choices = [("codex", mode, text) for mode, text in MODES.items()]
        choices += [("claude", mode, text) for mode, text in CLAUDE_MODES.items()]
        for provider, mode, (title, description) in choices:
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            row.append(label(tr(title)))
            detail = label(tr(description), "access-description", wrap=True)
            detail.set_max_width_chars(44)
            row.append(detail)
            control = button(tip=tr(title), action=lambda key=mode: self.select_access(key))
            control.set_child(row)
            menu.append(control)
            self.access_rows[provider, mode] = control
        self.network_row = Adw.SwitchRow(
            title=tr("Internet access for commands"),
            subtitle=tr("Let shell commands connect without a network approval."),
        )
        self.network_options = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, margin_top=4)
        self.network_options.add_css_class("boxed-list")
        self.network_options.append(self.network_row)
        menu.append(self.network_options)
        self.network_handler = self.network_row.connect("notify::active", self.change_command_network)
        return self.access

    def current_access(self, chat):
        if chat.provider == "claude":
            return chat.access_mode if chat.access_mode in CLAUDE_MODES else "read-only"
        return chat.access_mode or self.default_access()

    def default_access(self):
        mode = self.prefs.get("access_mode", self.prefs.get("sandbox"))
        if isinstance(mode, str) and mode in MODES and mode not in {"full-access", "custom"}:
            return mode
        return "workspace-write"

    def custom_can_apply(self, chat):
        # An existing thread can retain the approval policy from its previous turn.
        return not chat.id or chat.uses_custom_permissions

    def select_access(self, mode):
        if self.running or self.chat.provider not in {"codex", "claude"}:
            return
        if mode == "custom" and not self.custom_can_apply(self.chat):
            return
        self.chat.access_mode = mode
        self.access_menu.popdown()
        self.refresh_access()

    def change_command_network(self, row, _property):
        if not self.running and self.current_access(self.chat) in WORKSPACE_MODES:
            self.chat.command_network = row.get_active()
        self.refresh_access()

    def refresh_access(self):
        mode = self.current_access(self.chat)
        menu_provider = "claude" if self.chat.provider == "claude" else "codex"
        modes = CLAUDE_MODES if menu_provider == "claude" else MODES
        title, description = (tr(message) for message in modes[mode])
        network = self.chat.command_network and mode in WORKSPACE_MODES
        self.access.set_visible(self.chat.provider in {"codex", "claude"})
        for (provider, _mode), control in self.access_rows.items():
            control.set_visible(provider == menu_provider)
        self.access.set_sensitive(self.running is None)
        self.access.set_label(tr("{title} · Internet on", title=title) if network else title)
        self.access.set_tooltip_text(description)
        self.access_rows["codex", "custom"].set_sensitive(self.custom_can_apply(self.chat))
        self.network_options.set_visible(mode in WORKSPACE_MODES)
        self.network_row.handler_block(self.network_handler)
        self.network_row.set_active(network)
        self.network_row.handler_unblock(self.network_handler)

    def install_actions(self):
        app = self.get_application()
        for name, accelerator, callback in (
            ("new-chat", "<Control>n", self.new_chat),
            ("settings", "<Control>comma", self.show_settings),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_args, fn=callback: fn())
            self.add_action(action)
            app.set_accels_for_action("win." + name, [accelerator])

    def toggle_sidebar(self):
        self.split.set_show_sidebar(not self.split.get_show_sidebar())

    def notify(self, message):
        self.toasts.add_toast(Adw.Toast(title=str(message), timeout=6))

    def save_settings(self):
        try:
            self.state.save_settings()
        except OSError as error:
            self.notify(tr("Could not save settings: {error}", error=error))

    def new_chat(self, provider=None):
        if provider is None and self.history_filter == "cloud":
            provider = CLOUD
        if provider is None and self.history_filter == "local" and self.chat.provider == CLOUD:
            provider = "codex"
        provider = provider or self.chat.provider
        self.chat = Chat(provider if provider in ACTIVE_PROVIDERS else "gemini-api")
        if self.history_filter != "all" and (provider == CLOUD) != (self.history_filter == "cloud"):
            self.history_filters["all"].set_active(True)
        self.prefs["provider"] = self.chat.provider
        self.save_settings()
        self.render_chat()
        if provider == CLOUD and not self.cloud:
            self.connect_cloud()
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        self.input.grab_focus()

    def change_provider(self, *_args):
        if self.updating_picks:
            return
        position = self.provider.get_selected()
        if position < len(ACTIVE_PROVIDERS):
            provider = ACTIVE_PROVIDERS[position]
            if provider != self.chat.provider:
                self.new_chat(provider)
                self.refresh_recent()

    def selected_settings(self):
        return self.prefs["picks"].setdefault(self.chat.provider, {})

    def adapter_for(self, provider, history=()):
        if provider == "gemini-api":
            return GeminiApiProvider(self.gemini_key, self.gemini_models, history)
        if provider == "grok":
            return GrokBuildProvider(self.prefs["commands"].get(provider) or None)
        if provider == "antigravity":
            return AntigravityProvider(self.prefs["commands"].get(provider) or None)
        command = self.prefs["commands"].get(provider) or None
        if provider == "claude":
            _, config = self.claude_models.get(command, (0, None))
            saved = self.prefs["picks"].get(provider, {}).get("model")
            return CliProvider(provider, command, config=with_saved_model(config, saved))
        return CliProvider(provider, command)

    def refresh_claude_models(self):
        """Replace the built-in Claude choices with the ones the installed CLI reports."""
        command = self.prefs["commands"].get("claude") or None
        if command in self.claude_models_pending or not self.adapter_for("claude").available:
            return
        checked, cached = self.claude_models.get(command, (None, None))
        if checked is not None and time.monotonic() - checked < 300:
            return
        self.claude_models_pending.add(command)

        def received(config, failed):
            self.claude_models_pending.discard(command)
            if self.closing:
                return
            self.claude_models[command] = (time.monotonic(), config or cached)
            if self.chat.provider != "claude" or command != (self.prefs["commands"].get("claude") or None):
                return
            if config and config != cached:
                self.refresh_picks()
                self.refresh_status()
            elif failed and checked is None:
                self.notify(tr("Could not load Claude models from the CLI. Showing the built-in list."))

        def work():
            try:
                config = list_claude_models(command)
            except (OSError, RuntimeError, ValueError):
                dispatch(received, None, True)
            else:
                dispatch(received, config, False)

        threading.Thread(target=work, daemon=True).start()

    def refresh_antigravity_models(self):
        command = self.prefs["commands"].get("antigravity") or None
        key = self.usage_key("antigravity")
        if key in self.antigravity_models_pending or not self.adapter_for("antigravity").available:
            return
        cached = self.antigravity_models.get(key)
        if cached and time.monotonic() - cached[0] < 120:
            return
        self.antigravity_models_pending.add(key)

        def received(models, failed):
            self.antigravity_models_pending.discard(key)
            if self.closing or key != self.usage_key("antigravity"):
                return
            self.antigravity_models[key] = (time.monotonic(), models or (cached[1] if cached else {}))
            if self.chat.provider == "antigravity":
                self.refresh_picks()
                self.refresh_status()
                if failed:
                    self.notify(tr("Could not load Antigravity models. Check the CLI sign-in."))

        def work():
            try:
                models = list_antigravity_models(command)
            except (OSError, RuntimeError, ValueError):
                dispatch(received, {}, True)
            else:
                dispatch(received, models, False)

        threading.Thread(target=work, daemon=True).start()

    def refresh_picks(self):
        self.updating_picks = True
        provider = self.chat.provider
        self.provider.set_selected(
            ACTIVE_PROVIDERS.index(provider) if provider in ACTIVE_PROVIDERS else Gtk.INVALID_LIST_POSITION
        )
        pick = self.selected_settings()
        if provider in CODEX_PROVIDERS:
            models = self.models if provider == "codex" else self.cloud.models if self.cloud else []
            self.options = {entry["model"]: entry for entry in models}
        elif self.chat.provider == "gemini-api":
            self.options = {name: {"displayName": caption} for name, caption in self.gemini_models}
        elif provider == "antigravity":
            _, self.options = self.antigravity_models.get(self.usage_key(provider), (0, {}))
            pinned = pick.get("model")
            if isinstance(pinned, str) and pinned and pinned not in self.options:
                self.options = {**self.options, pinned: {"displayName": f"{pinned} · {tr('Unavailable')}"}}
        elif self.chat.provider not in ACTIVE_PROVIDERS:
            self.options = {}
        else:
            adapter = self.adapter_for(self.chat.provider)
            self.options = {
                name: {"displayName": tr(caption), "isDefault": name == getattr(adapter, "default_model", "sonnet"), "supportedReasoningEfforts": [
                    {"reasoningEffort": effort} for effort in adapter.efforts_for(name)
                ]}
                for name, caption in adapter.models
            }
        self.model_ids = [None, *self.options]
        self.model.set_model(Gtk.StringList.new([tr("Default model"), *(
            entry.get("displayName") or name for name, entry in self.options.items()
        )]))
        model = pick.get("model")
        self.model.set_selected(self.model_ids.index(model) if model in self.model_ids else 0)
        self.model.set_sensitive(bool(self.options))
        self.refresh_effort()
        self.updating_picks = False

    def current_model(self):
        return self.model_ids[self.model.get_selected()]

    def model_entry(self):
        return self.options.get(self.current_model()) or next(
            (entry for entry in self.options.values() if entry.get("isDefault")), {}
        )

    def refresh_effort(self):
        self.effort_ids = [None, *(
            option["reasoningEffort"] for option in self.model_entry().get("supportedReasoningEfforts", [])
        )]
        self.effort.set_model(Gtk.StringList.new([tr("Default thinking"), *(
            tr(effort.capitalize()) for effort in self.effort_ids[1:]
        )]))
        effort = self.selected_settings().get("effort")
        self.effort.set_selected(self.effort_ids.index(effort) if effort in self.effort_ids else 0)
        self.effort.set_sensitive(len(self.effort_ids) > 1)

    def change_model(self, *_args):
        if self.updating_picks:
            return
        self.selected_settings()["model"] = self.current_model()
        self.updating_picks = True
        self.refresh_effort()
        self.updating_picks = False
        self.save_settings()
        self.refresh_status()
        self.update_usage_provider()

    def change_effort(self, *_args):
        if not self.updating_picks:
            self.selected_settings()["effort"] = self.effort_ids[self.effort.get_selected()]
            self.save_settings()

    def render_chat(self):
        self.render_chat_header()
        self.refresh_picks()
        if self.chat.provider == "gemini-api":
            self.load_gemini_account()
        elif self.chat.provider == "antigravity":
            self.refresh_antigravity_models()
        elif self.chat.provider == "claude":
            self.refresh_claude_models()
        self.input.get_buffer().set_text(self.chat.draft)
        self.render_files()
        self.render_messages()
        self.render_recent()
        self.refresh_status()
        self.update_usage_provider()

    def render_chat_header(self):
        self.heading.set_label(self.chat.title or tr("New chat"))
        self.project.set_visible(self.chat.provider != CLOUD)
        if self.chat.provider == CLOUD:
            return
        selected_folder = self.chat.cwd or str(self.state.workspace_path(self.chat.provider))
        self.project.set_label(short_path(selected_folder))
        project_caption = self.project.get_child()
        project_caption.set_max_width_chars(24)
        project_caption.set_ellipsize(Pango.EllipsizeMode.END)
        self.project.set_tooltip_text(selected_folder or tr("Choose a project folder"))
        self.project.set_sensitive(not self.chat.cwd and self.chat is not self.running)

    def render_messages(self):
        chat_changed = self.rendered_chat is not self.chat
        self.rendered_chat = self.chat
        if self.paint_source:
            GLib.source_remove(self.paint_source)
            self.paint_source = 0
        self.pending_paints.clear()
        clear(self.messages)
        self.message_labels.clear()
        if self.chat.older_cursor and not self.chat.read_error:
            self.messages.append(button(tr("Load earlier messages"), action=self.load_earlier))
        for message in self.chat.messages:
            self.add_message_widget(message)
        if self.chat.provider == CLOUD and self.chat.read_error:
            self.messages.append(label(self.chat.read_error, "muted", wrap=True))
            self.messages.append(button(tr("Retry"), action=self.refresh_chats))
        self.stack.set_visible_child_name("messages" if self.messages.get_first_child() else "empty")
        self.empty_title.set_label(tr("Opening chat…") if self.chat.loading else tr("Start a new chat"))
        description = (tr("Messages run in Codex Cloud. Your local folder stays on this device.")
                       if self.chat.provider == CLOUD else tr("Ask a question or work in a project folder."))
        self.empty_copy.set_label("" if self.chat.loading else description)
        if chat_changed:
            self.chat_scroll.follow_latest()

    def add_message_widget(self, message):
        role = message["role"]
        activity = role in {"activity", "status", "error"}
        group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4 if activity else 7)
        if activity:
            group.add_css_class("activity-message")
        if role == "error":
            group.add_css_class("error-message")
        title = message.get("title") or {
            "user": tr("You"), "assistant": PROVIDERS[self.chat.provider],
            "status": tr("Activity"), "activity": tr("Activity"),
            "error": tr("Error"),
        }[role]
        heading = label(title, "message-role", wrap=activity)
        group.append(heading)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        if role == "user":
            body.add_css_class("user-message")
        elif role == "assistant":
            body.add_css_class("assistant-message")
        group.append(body)
        self.message_labels[message["id"]] = (heading, body)
        self.paint_message(message)
        self.messages.append(group)

    def paint_message(self, message):
        widgets = self.message_labels.get(message["id"])
        if widgets is None:
            return
        heading, box = widgets
        if title := message.get("title"):
            heading.set_label(title)
        text = message["text"]
        formatted = message["role"] == "assistant" and "```" in text and self.chat is not self.running
        downloadable = (message["role"] == "assistant" and self.chat.provider == CLOUD
                        and self.chat is not self.running and bool(self.chat.id))
        if getattr(box, "_presentation", None) == (text, formatted, downloadable):
            return
        box._presentation = (text, formatted, downloadable)
        links = list(file_links(text)) if downloadable else []
        for item in links:
            if item.kind == "data":
                text = text.replace(item.source, item.name)
        if not formatted:
            node = box.get_first_child()
            if not links and isinstance(node, Gtk.Label) and node.get_next_sibling() is None:
                node.set_label(text)
                return
            blocks = [text]
        else:
            blocks = re.split(r"(?m)^\x60{3}[^\n]*\n?", text)
        clear(box)
        for index, block in enumerate(blocks):
            block = block.strip("\n")
            if not block:
                continue
            node = label(block, "code-block" if index % 2 else None, wrap=True)
            node.set_selectable(True)
            box.append(node)
        for item in links:
            control = button(css="download-button", tip=item.name)
            content = Gtk.Box(spacing=7)
            content.append(Gtk.Image.new_from_icon_name("folder-download-symbolic"))
            caption = label(tr("Download") + " · " + item.name)
            caption.set_max_width_chars(42)
            caption.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            content.append(caption)
            control.set_child(content)
            control.set_halign(Gtk.Align.START)
            control.connect("clicked", self.save_cloud_file, self.chat, message["id"], item)
            box.append(control)

    def save_cloud_file(self, control, chat, message_id, item):
        client, cloud, scope = self.client, self.cloud, self.cloud_scope
        if not cloud or not cloud.connected or not scope or not chat.id:
            self.notify(tr("Cloud sign-in changed. Reconnect to Codex."))
            return
        dialog = Gtk.FileDialog(title=tr("Save As"), accept_label=tr("Save"))
        dialog.set_initial_name(item.name)
        downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if downloads and Path(downloads).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(downloads))

        def current():
            return (not self.closing and self.client is client and self.cloud is cloud
                    and cloud.connected and self.cloud_scope == scope)

        def complete(destination, pending):
            control.set_sensitive(True)
            if not current():
                if pending:
                    pending.unlink(missing_ok=True)
                return
            if pending:
                try:
                    pending.replace(destination)
                except OSError:
                    pending.unlink(missing_ok=True)
                    self.notify(tr("Could not save the file. Choose another folder."))
                else:
                    self.notify(tr("Saved {name}", name=destination.name))
            elif item.kind in ("sandbox", "file"):
                self.offer_cloud_copy(chat, item)
            else:
                self.notify(tr("Download failed. Check the link or try another folder."))

        def start(destination, token=None):
            def work():
                try:
                    pending = stage_download(item, destination, chat.id, message_id, scope[1], token)
                except Exception:
                    pending = None
                dispatch(complete, destination, pending)

            if current():
                self.notify(tr("Downloading {name}…", name=item.name))
                threading.Thread(target=work, daemon=True).start()

        def selected(_dialog, result):
            try:
                path = dialog.save_finish(result).get_path()
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.notify(error.message)
                return
            if not path:
                self.notify(tr("Choose a folder on this computer."))
                return
            if not current():
                self.notify(tr("Cloud sign-in changed. Reconnect to Codex."))
                return
            destination = Path(path)
            control.set_sensitive(False)
            if item.kind not in ("sandbox", "file"):
                start(destination)
                return

            def authenticated(auth, error):
                if not current():
                    return
                if error or not auth or auth.get("authMethod") != "chatgpt" or not auth.get("authToken"):
                    complete(destination, None)
                    return
                start(destination, auth["authToken"])

            def identified(result, error):
                if not current():
                    return
                if error or not result or account_scope(result) != scope:
                    control.set_sensitive(True)
                    self.notify(tr("Cloud sign-in changed. Reconnect to Codex."))
                    return
                client.call("getAuthStatus", {"includeToken": True, "refreshToken": False}, authenticated)

            client.call("account/read", {"refreshToken": False}, identified)

        dialog.save(self, None, selected)

    def offer_cloud_copy(self, chat, item):
        prompt = tr("Please provide {name} as a fresh downloadable HTTPS file link or a small inline data link.",
                    name=item.name)
        dialog = Adw.AlertDialog(heading=tr("File unavailable"),
                                 body=tr("Cloud could not provide this file. You can ask for a fresh copy."))
        dialog.add_response("cancel", tr("Cancel"))
        dialog.add_response("draft", tr("Draft request"))
        dialog.set_close_response("cancel")

        def draft(_dialog, response):
            if response == "draft" and self.chat is chat and not self.closing and self.input.get_editable():
                buffer = self.input.get_buffer()
                buffer.insert(buffer.get_end_iter(), ("\n" if chat.draft else "") + prompt)
                self.input.grab_focus()

        dialog.connect("response", draft)
        dialog.present(self)

    def queue_paint(self, message):
        self.pending_paints[message["id"]] = message
        if not self.paint_source:
            self.paint_source = GLib.timeout_add(16, self.paint_pending_messages)

    def paint_pending_messages(self):
        self.paint_source = 0
        messages, self.pending_paints = self.pending_paints, {}
        for message in messages.values():
            self.paint_message(message)
        return GLib.SOURCE_REMOVE

    def render_files(self):
        while child := self.files_bar.get_first_child():
            self.files_bar.remove(child)
        for filename in self.chat.files:
            chip = Gtk.Box(spacing=3)
            chip.add_css_class("file-chip")
            name = label(Path(filename).name)
            name.set_max_width_chars(24)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            chip.set_tooltip_text(filename)
            chip.append(name)
            chip.append(button(icon="window-close-symbolic", tip=tr("Remove {name}", name=Path(filename).name),
                               action=lambda path=filename: self.remove_file(path)))
            self.files_bar.append(chip)
        self.files_bar.set_visible(bool(self.chat.files))
        self.refresh_status()

    def remove_file(self, filename):
        self.chat.files.remove(filename)
        self.render_files()

    def choose_files(self):
        target = self.chat
        dialog = Gtk.FileDialog(title=tr("Attach images or files"), accept_label=tr("Add files"))
        if target.provider == CLOUD:
            dialog.set_title(tr("Attach images"))
            images = Gtk.FileFilter()
            images.set_name(tr("Attach images"))
            for mime in IMAGE_TYPES:
                images.add_mime_type(mime)
            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(images)
            dialog.set_filters(filters)

        def selected(_dialog, result):
            try:
                files = dialog.open_multiple_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.notify(error.message)
                return
            for file in files:
                path = file.get_path()
                if path and Path(path).is_file():
                    if path not in target.files:
                        target.files.append(path)
                else:
                    self.notify(tr("Choose a file stored on this computer."))
            if target is self.chat:
                self.render_files()

        dialog.open_multiple(self, None, selected)

    def choose_project(self):
        provider = self.chat.provider
        dialog = Gtk.FileDialog(title=tr("Choose a project folder"), accept_label=tr("Select folder"))
        current = self.state.workspace_path(provider)
        if current.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(current)))

        def selected(_dialog, result):
            try:
                path = dialog.select_folder_finish(result).get_path()
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.notify(error.message)
                return
            if not path:
                self.notify(tr("Choose a folder stored on this computer."))
                return
            self.state.set_project(provider, path)
            self.save_settings()
            if self.chat.provider == provider:
                self.render_chat_header()
            self.refresh_recent()

        dialog.select_folder(self, None, selected)

    def input_changed(self, buffer):
        self.chat.draft = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        self.refresh_status()

    def input_preedit_changed(self, _input, text):
        self.input_preedit = bool(text)

    def input_key_pressed(self, _controller, keyval, _keycode, state):
        modifiers = state & Gtk.accelerator_get_default_mod_mask()
        if keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) or modifiers or self.input_preedit:
            return Gdk.EVENT_PROPAGATE
        self.send_turn()
        return Gdk.EVENT_STOP

    def refresh_status(self):
        if not hasattr(self, "status") or not hasattr(self, "placeholder"):
            return
        self.placeholder.set_visible(not self.chat.draft)
        self.refresh_access()
        running_here = self.running is self.chat
        if self.chat.provider == "codex":
            available = self.ready and bool(self.account)
        elif self.chat.provider == CLOUD:
            available = bool(self.cloud and self.cloud.connected)
        elif self.chat.provider == "gemini-api":
            available = bool(self.gemini_key and self.gemini_models) and not self.gemini_busy
        elif self.chat.provider in ACTIVE_PROVIDERS:
            available = self.adapter_for(self.chat.provider).available
        else:
            available = False
        missing_model = (self.chat.provider == "antigravity" and self.current_model() is not None
                         and not self.model_entry().get("nativeModel"))
        self.send.set_sensitive(
            available and not self.running and not self.chat.loading and not self.chat.read_error and not missing_model
            and bool(self.chat.draft.strip() or self.chat.files)
        )
        self.stop.set_visible(self.running is not None)
        self.stop.set_sensitive(bool(self.running and (self.running.turn_id or self.running.adapter)))
        status = ""
        if running_here:
            status = tr("Sending…") if self.chat.provider in CODEX_PROVIDERS and not self.chat.turn_id else tr("Working…")
        elif self.running:
            status = tr("Another chat is running")
        elif self.chat.provider == CLOUD:
            if self.cloud and not self.cloud.connected:
                status = tr("Connecting to Codex Cloud…")
            elif not available:
                status = self.cloud_error or tr("Connect to start chatting")
            elif self.chat.loading:
                status = tr("Opening chat…")
            elif self.chat.read_error:
                status = tr("Refresh this chat before replying.")
            else:
                status = tr("Cloud workspace")
        elif self.chat.provider == "gemini-api" and self.gemini_busy:
            status = tr("Checking Gemini connection…")
        elif self.chat.provider not in ACTIVE_PROVIDERS:
            status = tr("Read-only")
        elif not available:
            status = (tr("Connect to start chatting") if self.chat.provider in {"codex", "gemini-api"}
                      else tr("Set up this provider in Settings"))
        elif missing_model:
            if self.usage_key("antigravity") in self.antigravity_models_pending:
                status = tr("Loading Antigravity models…")
            else:
                status = tr("The selected Antigravity model is unavailable. Choose another model.")
        self.status.set_label(status)
        self.status.set_tooltip_text(status or None)
        self.connection.set_visible(self.chat.provider in ACTIVE_PROVIDERS)
        sending = running_here and self.chat.provider == CLOUD and not self.chat.turn_id
        self.input.set_editable(self.chat.provider in ACTIVE_PROVIDERS and not sending)
        self.attach.set_sensitive(self.chat.provider in ACTIVE_PROVIDERS and not sending)
        self.files_bar.set_sensitive(not sending)
        self.attach.set_tooltip_text(tr("Attach images") if self.chat.provider == CLOUD else tr("Attach images or files"))
        if self.chat.provider in {*CODEX_PROVIDERS, "gemini-api"}:
            self.connection.set_label(tr("Connected") if available else tr("Connect"))
        else:
            self.connection.set_label(tr("CLI installed") if available else tr("Set up"))

    def connect_or_settings(self):
        if self.chat.provider == "gemini-api":
            self.show_gemini_connection()
        elif self.chat.provider == CLOUD and not self.cloud:
            self.connect_cloud()
        elif self.chat.provider not in CODEX_PROVIDERS or (self.ready and self.account):
            self.show_settings()
        elif self.ready and self.account_checked:
            self.sign_in()
        elif self.ready:
            self.refresh_account(offer_login=True)
        elif not self.client:
            self.connect_codex()

    def run_gemini_operation(self, work, callback):
        self.gemini_busy = True
        self.gemini_message = ""
        self.refresh_status()
        if self.refresh_gemini_dialog:
            self.refresh_gemini_dialog()

        def completed(result, error):
            self.gemini_busy = False
            if self.closing:
                return
            if error:
                self.gemini_message = error
            else:
                callback(result)
            if self.chat.provider == "gemini-api":
                self.refresh_picks()
            self.refresh_status()
            if self.refresh_gemini_dialog:
                self.refresh_gemini_dialog()
            self.update_usage_provider()

        def worker():
            try:
                result = work()
            except GeminiApiError as error:
                dispatch(completed, None, str(error))
            except Exception:
                dispatch(completed, None, tr("Could not check the Gemini connection."))
            else:
                dispatch(completed, result, None)

        threading.Thread(target=worker, daemon=True).start()

    def load_gemini_account(self):
        if self.gemini_loaded:
            return
        self.gemini_loaded = True
        if not self.gemini_remembered:
            return

        def work():
            key = load_key()
            if not key:
                raise GeminiApiError(tr("Could not read the saved Gemini key. Unlock the keyring or enter the key again."))
            try:
                return key, list_gemini_models(key), ""
            except GeminiApiError as error:
                return key, [], str(error)

        def loaded(result):
            self.gemini_key, self.gemini_models, self.gemini_message = result

        self.run_gemini_operation(work, loaded)

    def set_gemini_remembered(self, remembered):
        self.gemini_remembered = remembered
        self.prefs["gemini_key_saved"] = remembered
        self.save_settings()

    def show_gemini_connection(self):
        if self.refresh_gemini_dialog:
            return
        if self.running and self.running.provider == "gemini-api":
            self.notify(tr("Stop the Gemini response before changing the API key."))
            return
        self.load_gemini_account()
        dialog = self.dialog("Gemini API", tr("Enter a Google AI Studio API key."))
        dialog.add_response("close", tr("Close"))
        dialog.set_close_response("close")
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        dialog.set_extra_child(content)
        entry = Gtk.PasswordEntry(placeholder_text=tr("Gemini API key"), show_peek_icon=True)
        entry.update_property([Gtk.AccessibleProperty.LABEL], [tr("Gemini API key")])
        content.append(entry)
        status = label("", "muted", wrap=True)
        status.set_max_width_chars(44)
        content.append(status)
        actions = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        content.append(actions)

        def update():
            connect.set_sensitive(not self.gemini_busy and bool(entry.get_text().strip() or self.gemini_key))
            forget.set_sensitive(not self.gemini_busy and bool(self.gemini_key or self.gemini_remembered))
            entry.set_sensitive(not self.gemini_busy)
            if self.gemini_busy:
                message = tr("Checking Gemini connection…")
            elif self.gemini_message:
                message = self.gemini_message
            elif self.gemini_key and self.gemini_models:
                message = (tr("Connected. The key is saved in your system keyring.") if self.gemini_remembered else
                           tr("Connected. The key is available until you close the app."))
            else:
                message = tr("The app checks the model list to verify the key.")
            status.set_label(message)

        def test_key():
            key = entry.get_text().strip() or self.gemini_key
            if not key or self.gemini_busy:
                return
            remembered = self.gemini_remembered

            def work():
                models = list_gemini_models(key)
                saved = save_key(key)
                if remembered and not saved:
                    raise GeminiApiError(tr("Could not update the key in the system keyring. Unlock it or remove the old key first."))
                return models, saved

            def connected(result):
                self.gemini_key = key
                self.gemini_models, saved = result
                self.set_gemini_remembered(saved)
                if self.refresh_gemini_dialog is update:
                    entry.set_text("")

            self.run_gemini_operation(work, connected)

        def remove_key():
            remembered = self.gemini_remembered

            def work():
                return not remembered or forget_key()

            def removed(cleared):
                self.gemini_key = None
                self.gemini_models = []
                self.set_gemini_remembered(False)
                if self.refresh_gemini_dialog is update:
                    entry.set_text("")
                self.gemini_message = (tr("Gemini key removed from the app.") if cleared else
                                       tr("Gemini was disconnected. Remove the old key from your system keyring to delete the saved copy."))

            self.run_gemini_operation(work, removed)

        forget = button(tr("Remove key"), action=remove_key)
        connect = button(tr("Verify and connect"), css="suggested-action", action=test_key)
        actions.append(forget)
        actions.append(connect)
        entry.connect("changed", lambda _entry: update())
        entry.connect("activate", lambda _entry: test_key())

        def closed(_dialog):
            self.refresh_gemini_dialog = None
            entry.set_text("")

        self.refresh_gemini_dialog = update
        dialog.connect("closed", closed)
        update()
        dialog.present(self)

    def codex_command(self):
        command = self.prefs["commands"].get("codex") or shutil.which("codex")
        fallback = Path.home() / ".local/npm/bin/codex"
        if not command and fallback.is_file():
            command = str(fallback)
        if not command:
            self.notify(tr("Install Codex CLI or set its executable path in Settings."))
            return None
        return str(Path(command).expanduser())

    def connect_cloud(self):
        if self.closing or self.cloud:
            return
        if not self.ready:
            self.connect_codex()
            return
        if not self.account:
            if self.account_checked:
                self.sign_in()
            else:
                self.refresh_account(offer_login=True)
            return
        if not self.cloud_scope or not all(self.cloud_scope):
            self.cloud_error = tr("Sign in with ChatGPT to use Codex Cloud.")
            self.render_recent()
            self.refresh_status()
            return
        executable = bridge_path()
        if not executable:
            self.cloud_error = tr("Codex Cloud is missing. Run cloud-bridge/build.sh to install it.")
            self.render_recent()
            self.refresh_status()
            return

        def disconnected(reason):
            if self.cloud is client and not self.closing:
                self.clear_cloud(reason, keep_draft=not client.login_changed)
                self.render_chat()

        def started(error):
            if self.cloud is not client or self.closing:
                return
            if error:
                disconnected(error_text(error))
                return
            self.refresh_status()
            client.refresh(self.render_recent)
            if self.chat.provider == CLOUD and self.chat.id:
                self.read_cloud_thread(self.chat)
            self.refresh_models(client)

        self.cloud_error = ""
        client = CloudClient(executable, dispatch, self.on_cloud_event, disconnected)
        self.cloud = client
        self.render_recent()
        self.refresh_status()
        client.start_for(self.cloud_scope, started)

    def clear_cloud(self, reason="", *, keep_draft=False):
        client, self.cloud = self.cloud, None
        if client:
            client.close()
        if self.cloud_refresh_source:
            GLib.source_remove(self.cloud_refresh_source)
            self.cloud_refresh_source = 0
        self.cloud_error = reason
        if self.running and self.running.provider == CLOUD:
            self.finish(self.running, reason or tr("Cloud disconnected. Refresh before resending."))
        for key in list(self.chats):
            if key[0] == CLOUD:
                self.chats.pop(key)
        if self.chat.provider == CLOUD:
            previous = self.chat
            self.chat = Chat(CLOUD)
            # A transport failure must not turn a follow-up into a new chat.
            # Keep only unsent input while the original account is active.
            if keep_draft and self.cloud_scope and (previous.draft or previous.files):
                self.chat.draft = previous.draft
                self.chat.files = list(previous.files)
                if previous.id:
                    self.chat.id = previous.id
                    self.chat.read_error = tr("Cloud disconnected. Refresh before resending.")
                    self.chats[(CLOUD, previous.id)] = self.chat

    def on_cloud_event(self, method, params):
        if not self.cloud or self.closing:
            return
        if method in {"cloud/changed", "cloud/reconnected", "thread/name/updated"}:
            if method == "cloud/reconnected":
                chat = self.chats.get((CLOUD, params.get("threadId")))
                if chat and chat.stream_lost and chat is self.chat and chat is not self.running:
                    self.read_cloud_thread(chat)
            if not self.cloud_refresh_source:
                self.cloud_refresh_source = GLib.timeout_add(800, self.refresh_cloud_list)
        elif method == "cloud/streamLost":
            chat = self.running
            if (chat and chat.provider == CLOUD and chat.id == params.get("threadId")
                    and chat.turn_id and (not params.get("turnId") or chat.turn_id == params["turnId"])):
                chat.stream_lost = True
                chat.read_error = tr("Cloud disconnected. Refresh before resending.")
                self.finish(chat)
                if self.chat is chat:
                    self.render_messages()
        elif method == "cloud/needsAttention":
            self.notify(tr("This task needs your approval in Codex Cloud."))
        elif method == "warning":
            self.notify(params.get("message") or tr("Some cloud messages could not be displayed."))
        elif self.running and self.running.provider == CLOUD and self.running.turn_id:
            self.on_turn_event(CLOUD, method, params)

    def refresh_cloud_list(self):
        self.cloud_refresh_source = 0
        if self.cloud and self.cloud.connected and not self.cloud.loading:
            self.cloud.refresh(self.render_recent)
        return GLib.SOURCE_REMOVE

    def connect_codex(self):
        if self.client:
            return
        command = self.codex_command()
        if not command:
            return
        client = CodexClient(command, dispatch, self.on_event, self.on_request, self.disconnected)
        self.client = client
        self.connection.set_sensitive(False)

        def started(_result, error):
            if self.client is not client:
                return
            self.connection.set_sensitive(True)
            if error:
                self.disconnected(error_text(error))
                return
            self.ready = True
            self.refresh_account(offer_login=True)
            self.refresh_models()
            if self.chat.provider == "codex" and self.chat.loading:
                self.read_thread(self.chat)

        client.start(started)

    def disconnected(self, error):
        client, self.client = self.client, None
        if client:
            client.close()
        self.ready = False
        self.account = None
        self.cloud_scope = None
        self.clear_cloud()
        self.account_checked = False
        self.account_request += 1
        self.login_url = None
        self.login_id = None
        self.rates = None
        self.models = []
        self.recent = []
        self.next_cursor = None
        self.history_request += 1
        for chat in self.chats.values():
            if chat.provider == "codex":
                chat.resumed = False
                chat.read_client = None
        for key in list(self.usage_pending):
            if key[0] == "codex":
                self.usage_pending.pop(key)
        if self.running and self.running.provider == "codex":
            self.finish(self.running, error)
        self.connection.set_sensitive(True)
        self.render_chat()
        if error:
            self.notify(error_text(error))

    def refresh_account(self, offer_login=False):
        if not self.ready:
            return
        self.account_request += 1
        request = self.account_request
        client = self.client

        def received(result, error):
            if self.closing or client is not self.client or request != self.account_request:
                return
            if error:
                self.notify(error_text(error))
                return
            account = result.get("account")
            scope = account_scope(result) if (account or {}).get("type") == "chatgpt" else None
            if self.cloud_scope != scope:
                if self.cloud_scope:
                    self.clear_cloud()
                    self.render_chat()
                self.cloud_scope = scope
            if self.account != account:
                self.rates = None
                self.usage_error = ""
            self.account = account
            self.account_checked = True
            if self.account and not self.prefs.get("connect_on_launch"):
                self.prefs["connect_on_launch"] = True
                self.save_settings()
            self.refresh_status()
            self.refresh_recent()
            self.update_usage_provider()
            if self.cloud_scope and all(self.cloud_scope):
                self.connect_cloud()
            if self.account:
                self.refresh_usage()
            else:
                self.rates = None
                self.usage_error = ""
            if not self.account and offer_login:
                dialog = self.dialog(tr("Connect Codex"), tr("Sign in with ChatGPT in your browser to connect this app."))
                dialog.add_response("cancel", tr("Cancel"))
                dialog.add_response("signin", tr("Continue in browser"))
                dialog.set_response_appearance("signin", Adw.ResponseAppearance.SUGGESTED)
                dialog.connect("response::signin", lambda *_args: self.sign_in())
                dialog.present(self)

        client.call("account/read", {"refreshToken": False}, received)

    def refresh_models(self, client=None):
        client = client or self.client
        models = []

        def received(result, error):
            if self.closing or (client is not self.client and client is not self.cloud):
                return
            if error:
                if client is self.client or self.chat.provider == CLOUD:
                    self.notify(tr("Could not load models: {error}", error=error_text(error)))
                return
            models.extend(entry for entry in result.get("data", []) if entry.get("model"))
            cursor = result.get("nextCursor")
            if cursor:
                client.call("model/list", {"cursor": cursor}, received)
                return
            if client is self.cloud:
                client.models = models
            else:
                self.models = models
            if (self.chat.provider == CLOUD) == (client is self.cloud):
                self.refresh_picks()

        client.call("model/list", {}, received)

    def sign_in(self):
        if self.login_url:
            self.open_url(self.login_url)
            return
        self.connection.set_sensitive(False)

        def pending(result, error):
            self.connection.set_sensitive(True)
            if error:
                self.notify(error_text(error))
                return
            uri = result.get("authUrl") or result.get("verificationUrl")
            if not uri:
                self.notify(tr("Codex did not provide a sign-in link."))
                return
            self.login_url = uri
            self.login_id = result.get("loginId")
            self.open_url(uri)

        self.client.call("account/login/start", {"type": "chatgpt"}, pending)

    def open_url(self, uri):
        if not uri.startswith(("https://", "http://localhost:")):
            self.notify(tr("Codex returned an invalid sign-in URL."))
            return
        launcher = Gtk.UriLauncher(uri=uri)

        def opened(_launcher, result):
            try:
                launcher.launch_finish(result)
            except GLib.Error as error:
                self.notify(error.message)

        launcher.launch(self, None, opened)

    def on_window_active(self, *_args):
        if not self.closing and self.is_active() and self.history_filter != "local" and self.cloud:
            self.cloud.refresh_if_stale(self.render_recent)

    def filter_history(self, toggle, key):
        if not toggle.get_active():
            return
        self.history_filter = key
        self.history_scroll.adjustment.set_value(0)
        if key == "cloud" and not self.cloud and self.ready and self.account:
            self.connect_cloud()
        elif key != "local" and self.cloud:
            self.cloud.refresh_if_stale(self.render_recent)
        self.render_recent()

    def refresh_chats(self):
        if self.history_filter != "cloud":
            self.refresh_recent()
        if self.cloud and self.cloud.connected:
            self.cloud.refresh(self.render_recent)
            if self.chat.provider == CLOUD and self.chat.id and self.chat is not self.running:
                self.read_cloud_thread(self.chat)
        elif not self.cloud:
            if self.ready and self.account:
                self.refresh_account()
            else:
                self.connect_cloud()

    def refresh_recent(self, more=False):
        if not (self.ready and self.account_checked and self.account):
            self.render_recent()
            return
        self.history_request += 1
        request = self.history_request
        params = {"sortKey": "updated_at", "limit": 35}
        if self.account.get("type") == "chatgpt":
            params["currentAccountOnly"] = True
        if not self.prefs.get("all_projects"):
            params["cwd"] = str(self.state.workspace_path("codex"))
        if params.get("cwd") != self.history_cwd:
            self.history_cwd = params.get("cwd")
            self.recent = []
            self.next_cursor = None
        more = more and bool(self.next_cursor)
        if more:
            params["cursor"] = self.next_cursor
        self.render_recent()

        def received(result, error):
            if self.history_request != request:
                return
            if error:
                self.notify(tr("Could not load recent chats: {error}", error=error_text(error)))
                return
            rows = result.get("data", [])
            if more:
                known = {row["id"] for row in self.recent}
                rows = [*self.recent, *(row for row in rows if row["id"] not in known)]
            self.recent = rows
            self.next_cursor = result.get("nextCursor")
            self.render_recent()

        self.client.call("thread/list", params, received)

    def render_recent(self):
        clear(self.history)
        entries = []
        local = self.history_filter != "cloud"
        remote = self.history_filter != "local"
        cloud = self.cloud if remote else None
        for provider, rows in (("codex", self.recent if local else []), (CLOUD, cloud.rows if cloud else [])):
            for row in rows:
                title = row.get("name") or row.get("preview") or tr("Untitled chat")
                entries.append((row.get("recencyAt") or row.get("updatedAt") or 0, provider,
                                row["id"], title, (row.get("cwd") or "") if provider == "codex" else ""))
        for key, row in self.state.history.items():
            provider = row["provider"]
            if not local or provider not in PROVIDERS or provider == CLOUD:
                continue
            if not self.prefs.get("all_projects") and row["cwd"] != str(self.state.workspace_path(provider)):
                continue
            entries.append((row["updated"], provider, key, row["title"], row["cwd"]))
        cloud_error = self.cloud_error or (cloud.list_error if cloud else "")
        if remote and cloud_error:
            note = label(cloud_error, "muted", wrap=True)
            note.set_max_width_chars(25)
            self.history.append(note)
            self.history.append(button(tr("Retry"), action=self.refresh_chats))
        if cloud and (not cloud.connected or cloud.loading):
            self.history.append(label(tr("Loading cloud chats…"), "muted", wrap=True))
        for _updated, provider, key, title, cwd in sorted(entries, reverse=True):
            title = title.strip().splitlines()[0] if title.strip() else tr("Untitled chat")
            if provider == CLOUD and self.chat.provider == CLOUD and self.chat.id == key and title != self.chat.title:
                self.chat.title = title
                self.render_chat_header()
            control = button(action=lambda kind=provider, chat_id=key, name=title, directory=cwd:
                             self.open_chat(kind, chat_id, name, directory), tip=f"{title} · {PROVIDERS[provider]}",
                             css="flat")
            control.add_css_class("history-row")
            if self.chat.id == key and self.chat.provider == provider:
                control.add_css_class("active")
            content = Gtk.Box(spacing=8)
            icon = Gtk.Image.new_from_icon_name("weather-overcast-symbolic" if provider == CLOUD
                                               else "chat-message-new-symbolic")
            if provider == CLOUD:
                icon.add_css_class("cloud-icon")
            content.append(icon)
            caption = label(title)
            caption.set_ellipsize(Pango.EllipsizeMode.END)
            caption.set_hexpand(True)
            content.append(caption)
            control.set_child(content)
            self.history.append(control)
        if not entries and not (remote and cloud_error) and not (cloud and (not cloud.connected or cloud.loading)):
            caption = tr("Connect to see saved Codex chats") if not self.ready else tr("No recent chats")
            if self.history_filter == "cloud":
                caption = tr("No cloud chats yet") if cloud else tr("Sign in with ChatGPT to use Codex Cloud.")
            self.history.append(label(caption, "muted", wrap=True))
        if local and self.next_cursor:
            self.history.append(button(tr("Load more local chats"), action=lambda: self.refresh_recent(more=True)))
        if cloud and cloud.cursor and not cloud.loading:
            self.history.append(button(tr("Load more cloud chats"), action=lambda: cloud.refresh(self.render_recent, more=True)))

    def open_chat(self, provider, key, title, cwd):
        if provider == CLOUD and not (self.cloud and self.cloud.connected):
            return
        chat = self.chats.get((provider, key))
        if chat is None:
            chat = Chat(provider, cwd, key, title)
            if provider in CODEX_PROVIDERS:
                chat.loading = True
            else:
                chat.messages = list(self.state.history[key]["messages"])
                chat.previous_session = self.state.history[key].get("session")
            self.chats[(provider, key)] = chat
        self.chat = chat
        if provider == "codex" and chat.loading and self.ready:
            self.read_thread(chat)
        elif provider == CLOUD and self.running is not chat:
            chat.title = title
            self.read_cloud_thread(chat)
        if provider in ACTIVE_PROVIDERS:
            self.prefs["provider"] = provider
            self.save_settings()
        self.render_chat()
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        self.input.grab_focus()

    def load_earlier(self):
        if self.chat.older_cursor and self.running is not self.chat:
            self.read_cloud_thread(self.chat, older=True)

    def read_cloud_thread(self, chat, older=False):
        client = self.cloud
        if not client or not client.connected or chat.read_client is not None:
            return
        chat.loading = True
        chat.read_client = client
        chat.read_error = ""
        self.refresh_status()

        def received(items, cursor, error):
            if self.closing or self.cloud is not client or chat.read_client is not client:
                return
            chat.read_client = None
            chat.loading = False
            if error:
                if older:
                    self.notify(error_text(error))
                else:
                    chat.read_error = error_text(error)
            else:
                chat.stream_lost = False
                existing = chat.messages if older else []
                seen = {message["id"] for message in existing}
                chat.messages = []
                for item in items:
                    if item.get("id") not in seen:
                        chat.add_item(item)
                        seen.add(item.get("id"))
                chat.messages.extend(existing)
                chat.older_cursor = cursor
            if self.chat is chat:
                scroll = self.chat_scroll
                offset = scroll.end() - scroll.adjustment.get_value()
                self.render_messages()
                if older:
                    def restore(_widget, _clock):
                        if not self.closing and self.chat is chat:
                            scroll.adjustment.set_value(max(0, scroll.end() - offset))
                        return GLib.SOURCE_REMOVE
                    self.scroll.add_tick_callback(restore)
                else:
                    scroll.follow_latest()
                self.refresh_status()

        client.read_page(chat.id, chat.older_cursor if older else None, received)

    def read_thread(self, chat):
        client = self.client
        if not client or chat.read_client is client:
            return
        chat.read_client = client

        def received(result, error):
            if self.closing or self.client is not client or chat.read_client is not client:
                return
            chat.read_client = None
            chat.loading = False
            if error:
                chat.add("status", error_text(error))
                self.chats.pop((chat.provider, chat.id), None)
            else:
                thread = result["thread"]
                chat.cwd = thread.get("cwd") or chat.cwd
                chat.title = thread.get("name") or chat.title
                for turn in thread.get("turns", []):
                    for item in turn.get("items", []):
                        chat.add_item(item)
                    if turn.get("status") == "failed":
                        chat.add("error", turn_error_text(turn.get("error")))
            if self.chat is chat:
                self.render_chat()

        client.call("thread/read", {"threadId": chat.id, "includeTurns": True}, received)

    def send_turn(self):
        if not self.send.get_sensitive():
            return
        chat = self.chat
        if chat.provider == "codex" and self.current_access(chat) == "custom" and not self.custom_can_apply(chat):
            self.notify(tr("Choose Custom permissions before the first message in a new chat."))
            return
        prompt = chat.draft.strip()
        files = tuple(chat.files)
        model = self.current_model()
        effort = self.effort_ids[self.effort.get_selected()]
        if chat.provider == "codex":
            model_entry = self.model_entry()
            model = model or model_entry.get("model")
            effort = effort or model_entry.get("defaultReasoningEffort")
        elif chat.provider == "antigravity" and model:
            model_entry = self.model_entry()
            model = model_entry["variants"].get(effort, model_entry["nativeModel"])
            # The CLI lists each supported effort as its own model slug.
            effort = None
        try:
            cwd = "" if chat.provider == CLOUD else chat.cwd or self.state.workspace(chat.provider)
            if chat.provider != CLOUD and not Path(cwd).is_dir():
                raise ValueError(tr("This chat's project folder is no longer available."))
            if chat.provider in CODEX_PROVIDERS:
                modalities = self.model_entry().get("inputModalities")
                prepare = cloud_input if chat.provider == CLOUD else codex_input
                parts = prepare(prompt or "Review the attached files.", files,
                                modalities is None or "image" in modalities)
            else:
                for path in files:
                    if not Path(path).is_file():
                        raise ValueError(tr("{name} is no longer available.", name=Path(path).name))
        except (OSError, ValueError) as error:
            self.notify(error)
            return
        chat.cwd = cwd
        chat.turn_id = None
        chat.turn_failure = None
        chat.turn_message_start = len(chat.messages)
        chat.buffering = False
        chat.commentary_items.clear()
        chat.summary_parts.clear()
        chat.mcp_items.clear()
        self.running = chat
        if chat.provider == CLOUD:
            self.refresh_status()
            self.send_cloud(chat, model, effort, parts, prompt, files)
            return
        self.append_sent_message(chat, prompt, files)
        if chat.provider == "codex":
            self.send_codex(chat, model, effort, parts)
        else:
            self.send_provider(chat, model, effort, prompt, files)
        self.refresh_status()

    def append_sent_message(self, chat, prompt, files, message_id=None):
        chat.draft = ""
        chat.files.clear()
        chat.title = chat.title or (prompt.splitlines()[0][:85] if prompt else Path(files[0]).name)
        display = prompt
        if files:
            display = "\n\n".join(filter(None, (prompt, "\n".join(f"[{Path(path).name}]" for path in files))))
        message = chat.add("user", display, message_id)
        if self.chat is not chat:
            return
        self.render_chat_header()
        self.input.get_buffer().set_text("")
        self.render_files()
        self.add_message_widget(message)
        self.stack.set_visible_child_name("messages")
        self.chat_scroll.follow_latest()

    def send_cloud(self, chat, model, effort, parts, prompt, files):
        client = self.cloud
        original_id = chat.id

        def opened(result, error):
            if self.closing or self.cloud is not client or self.running is not chat:
                return
            if error:
                self.finish(chat, error)
                return
            thread = result.get("thread") or {}
            key = thread.get("id")
            if not key or (original_id and key != original_id):
                self.finish(chat, tr("Cloud returned a different chat. Your message was not sent."))
                return
            if (thread.get("status") or {}).get("type") == "active":
                self.finish(chat, tr("This cloud chat is busy. Refresh when it finishes, then send your draft."))
                return
            if thread.get("canAcceptDirectInput") is False:
                self.finish(chat, tr("This cloud chat is read-only."))
                return
            chat.id = key
            self.chats[(CLOUD, key)] = chat
            params = cloud_turn(key, parts, model, effort)

            def accepted(response, failure):
                if self.closing or self.cloud is not client or self.running is not chat:
                    return
                turn = (response or {}).get("turn") or {}
                if failure or not turn.get("id"):
                    if not failure or failure.get("code") != -32602:
                        chat.read_error = tr("Cloud could have accepted this message. Refresh before resending.")
                    self.finish(chat, failure or chat.read_error)
                    if self.chat is chat:
                        self.render_messages()
                    return
                chat.turn_id = turn["id"]
                self.append_sent_message(chat, prompt, files, params["clientUserMessageId"])
                row = {"id": key, "name": chat.title, "updatedAt": int(time.time())}
                client.rows = [row, *(other for other in client.rows if other["id"] != key)]
                self.render_recent()
                self.refresh_status()
                if turn.get("status") in {"completed", "failed", "interrupted"}:
                    self.on_turn_event(CLOUD, "turn/completed", {"threadId": key, "turn": turn})
                    self.read_cloud_thread(chat)

            client.call("turn/start", params, accepted)

        # Activate only on Send. Browsing history must never switch away from
        # the reply stream of a different chat that is still running.
        if original_id:
            client.call("thread/resume", {"threadId": original_id, "excludeTurns": True}, opened)
        else:
            params = {"serviceName": "codex_cloud"}
            if model:
                params["model"] = model
            client.call("thread/start", params, opened)

    def send_codex(self, chat, model, effort, parts):
        mode = self.current_access(chat)
        chat.access_mode = mode
        chat.uses_custom_permissions = mode == "custom"
        thread_permissions, turn_permissions = permission_overrides(mode, chat.command_network)

        def start_turn():
            params = {
                "threadId": chat.id,
                "input": parts,
                "cwd": chat.cwd,
                "summary": "auto",
                **turn_permissions,
            }
            if model:
                params["model"] = model
            if effort:
                params["effort"] = effort

            def accepted(result, error):
                if self.running is not chat:
                    return
                if error:
                    self.finish(chat, error)
                    return
                chat.turn_id = result["turn"]["id"]
                self.refresh_status()

            self.client.call("turn/start", params, accepted)

        if chat.resumed:
            start_turn()
            return

        request = {
            "cwd": chat.cwd,
            **thread_permissions,
        }
        if chat.id:
            request.update(threadId=chat.id, excludeTurns=True)
        elif model:
            request["model"] = model

        def opened(result, error):
            if self.running is not chat:
                return
            if error:
                self.finish(chat, error)
                return
            chat.id = result["thread"]["id"]
            chat.resumed = True
            self.chats[("codex", chat.id)] = chat
            start_turn()

        self.client.call("thread/resume" if chat.id else "thread/start", request, opened)

    def send_provider(self, chat, model, effort, prompt, files):
        if not chat.id:
            chat.id = uuid.uuid4().hex
            self.chats[(chat.provider, chat.id)] = chat
        adapter = self.adapter_for(chat.provider, chat.messages[:-1])
        if chat.provider == "claude":
            adapter.access_mode = self.current_access(chat)
        chat.adapter = adapter
        assistant_id = uuid.uuid4().hex
        usage_account = fingerprint(self.gemini_key) if chat.provider == "gemini-api" else None

        def event(update):
            if update["type"] == "text":
                self.stream_text(chat, assistant_id, update["text"])
            elif update["type"] == "session":
                chat.previous_session = update["session_id"]
            elif update["type"] in {"usage_request", "usage_observation"} and usage_account:
                self.gemini_usage.setdefault(usage_account, GeminiUsageAdapter()).record(update)
                if self.usage_dialog and self.chat.provider == "gemini-api":
                    self.refresh_selected_usage()

        def done(result, error):
            notice = None
            if result:
                chat.previous_session = result.get("session_id") or chat.previous_session
                if result.get("text"):
                    self.stream_text(chat, assistant_id, result["text"], replace=True)
                if result.get("status") == "interrupted":
                    notice = tr("Response stopped.")
            self.finish(chat, error, notice=notice)

        def run():
            try:
                result = adapter.send(prompt, chat.cwd, session_id=chat.previous_session, model=model,
                                      effort=effort, attachments=files,
                                      on_event=lambda update: dispatch(event, update))
            except Exception as error:
                dispatch(done, None, str(error))
            else:
                dispatch(done, result, None)

        threading.Thread(target=run, daemon=True).start()

    def stream_text(self, chat, item_id, text, replace=False, *, role="assistant", title=""):
        message = next((item for item in reversed(chat.messages) if item["id"] == item_id), None)
        if message is None:
            message = chat.add(role, text, item_id, title)
            if self.chat is chat:
                self.add_message_widget(message)
        else:
            changed_style = message["role"] != role
            message["role"] = role
            if title:
                message["title"] = title
            else:
                message.pop("title", None)
            message["text"] = text if replace else message["text"] + text
            if self.chat is chat:
                if changed_style:
                    self.render_messages()
                elif replace:
                    self.pending_paints.pop(item_id, None)
                    self.paint_message(message)
                else:
                    self.queue_paint(message)

    def stream_activity(self, chat, item_id, title, text, replace=True):
        self.stream_text(chat, item_id, text, replace, role="activity", title=title)

    def stream_codex_message(self, chat, item_id, text, replace=False):
        if item_id in chat.commentary_items:
            self.stream_activity(chat, item_id, tr("Progress"), text, replace)
        else:
            self.stream_text(chat, item_id, text, replace)

    def on_codex_item(self, chat, item, completed):
        item_id = item["id"]
        kind = item["type"]
        if kind == "mcpToolCall":
            chat.mcp_items.add(item_id)
        if kind == "agentMessage":
            phase = item.get("phase")
            if phase == "commentary":
                chat.commentary_items.add(item_id)
            elif phase:
                chat.commentary_items.discard(item_id)
            if completed:
                self.stream_codex_message(chat, item_id, assistant_text(item), replace=True)
            return
        if kind == "reasoning" and completed:
            chat.summary_parts.pop(item_id, None)
        formatted = activity_item(item)
        if formatted:
            title, text = formatted
            self.stream_activity(chat, item_id, title, text)
        elif kind == "reasoning" and not completed:
            self.stream_activity(chat, item_id, tr("Thinking"), "", replace=False)

    def finish(self, chat, error=None, *, notice=None):
        if self.running is not chat:
            return
        for request_id, (thread_id, _) in list(self.question_dialogs.items()):
            if thread_id == chat.id:
                self.close_question(request_id, thread_id)
        if error is not None or notice:
            status_message = (chat.add("error", turn_error_text(error)) if error is not None
                              else chat.add("status", notice))
            if self.chat is chat:
                self.add_message_widget(status_message)
                self.stack.set_visible_child_name("messages")
        self.running = None
        chat.turn_id = None
        chat.turn_failure = None
        chat.adapter = None
        chat.commentary_items.clear()
        chat.summary_parts.clear()
        if chat.provider not in CODEX_PROVIDERS and chat.id:
            self.state.history[chat.id] = {"provider": chat.provider, "cwd": chat.cwd,
                                           "title": chat.title, "messages": chat.messages,
                                           "session": chat.previous_session, "updated": int(time.time())}
            try:
                self.state.save_history()
            except OSError as save_error:
                self.notify(tr("Could not save chat: {error}", error=save_error))
        if self.chat is chat:
            for message in chat.messages[chat.turn_message_start:]:
                self.pending_paints.pop(message["id"], None)
                self.paint_message(message)
        self.refresh_status()
        if chat.provider == CLOUD:
            if self.cloud and self.cloud.connected:
                self.cloud.refresh(self.render_recent)
        else:
            self.refresh_recent()
        if chat.provider in CODEX_PROVIDERS and self.ready and self.account:
            self.refresh_usage()
        elif chat.provider == "antigravity" and self.chat is chat:
            self.refresh_selected_usage()

    def stop_turn(self):
        chat = self.running
        if chat is None:
            return
        if chat.adapter:
            chat.adapter.stop()
        elif chat.turn_id and self.ready:
            client = self.cloud if chat.provider == CLOUD else self.client
            client.call("turn/interrupt", {"threadId": chat.id, "turnId": chat.turn_id},
                        lambda _result, error: self.notify(error_text(error)) if error else None)

    def on_event(self, method, params):
        if method == "serverRequest/resolved":
            self.close_question(params["requestId"], params["threadId"])
            return
        if method == "account/login/completed":
            if self.login_id and params.get("loginId") != self.login_id:
                return
            self.login_url = None
            self.login_id = None
            if params.get("success"):
                self.refresh_account()
                self.refresh_models()
                self.notify(tr("Codex connected."))
            else:
                self.notify(params.get("error") or tr("Sign-in did not complete."))
            return
        if method == "account/updated":
            self.usage_pending.pop(self.usage_key("codex"), None)
            self.account = None
            self.account_checked = False
            self.cloud_scope = None
            self.clear_cloud()
            self.rates = None
            self.history_request += 1
            self.recent = []
            self.next_cursor = None
            self.render_chat()
            self.refresh_account()
            return
        if method == "account/rateLimits/updated":
            if self.account:
                self.rates = CodexUsageAdapter.merge(self.rates, params["rateLimits"])
                self.usage_error = ""
                key = self.usage_key("codex")
                self.usage_snapshots[key] = CodexUsageAdapter.parse(self.rates)
                self.usage_errors.pop(key, None)
                self.render_usage()
            return
        self.on_turn_event("codex", method, params)

    def on_turn_event(self, provider, method, params):
        chat = self.running
        if chat is None or chat.provider != provider or params.get("threadId") != chat.id:
            return
        event_turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
        if chat.turn_id and event_turn_id and chat.turn_id != event_turn_id:
            return
        if method == "turn/started":
            chat.turn_id = params["turn"]["id"]
            self.refresh_status()
        elif method == "model/safetyBuffering/updated":
            chat.buffering = params.get("showBufferingUi", False)
        elif method == "item/agentMessage/delta" and not chat.buffering:
            self.stream_codex_message(chat, params["itemId"], params["delta"])
        elif method in {"item/started", "item/completed"}:
            self.on_codex_item(chat, params["item"], method == "item/completed")
        elif method == "item/reasoning/summaryTextDelta":
            parts = chat.summary_parts.setdefault(params["itemId"], {})
            index = params["summaryIndex"]
            parts[index] = parts.get(index, "") + params["delta"]
            text = "\n\n".join(parts[key] for key in sorted(parts))
            self.stream_activity(chat, params["itemId"], tr("Thinking"), text)
        elif method == "item/plan/delta":
            self.stream_activity(chat, params["itemId"], tr("Plan"), params["delta"], replace=False)
        elif method == "turn/plan/updated":
            self.stream_activity(chat, f"{params['turnId']}:checklist", tr("Plan"), plan_update(params))
        elif method == "item/fileChange/patchUpdated":
            self.on_codex_item(chat, {
                "type": "fileChange", "id": params["itemId"], "status": "inProgress",
                "changes": params["changes"],
            }, completed=False)
        elif method == "turn/completed":
            turn = params["turn"]
            turn_id = turn["id"]
            status = turn["status"]
            if status == "completed":
                self.finish(chat)
            elif status == "failed":
                error = turn.get("error")
                if not error and chat.turn_failure and chat.turn_failure[0] == turn_id:
                    error = chat.turn_failure[1]
                self.finish(chat, error or {})
            elif status == "interrupted":
                self.finish(chat, notice=tr("Response interrupted."))
        elif method == "error" and params.get("willRetry") is False:
            turn_id = params.get("turnId")
            if turn_id and chat.turn_id in (None, turn_id):
                chat.turn_failure = (turn_id, params.get("error"))

    def on_request(self, request_id, method, params):
        client = self.client
        if not client:
            return
        chat = self.running
        turn_id = params.get("turnId")
        if not chat or chat.provider != "codex" or params.get("threadId") != chat.id or not turn_id or (chat.turn_id and chat.turn_id != turn_id):
            client.decline(request_id, method)
            return
        if method == "item/tool/requestUserInput":
            if params.get("itemId") in chat.mcp_items or not params.get("questions"):
                client.decline(request_id, method)
            elif request_id not in self.question_dialogs:
                self.show_question(client, chat, request_id, turn_id, params["questions"])
            return
        command_request = method == "item/commandExecution/requestApproval"
        file_request = method == "item/fileChange/requestApproval"
        permission_request = method == "item/permissions/requestApproval"
        if permission_request:
            title = tr("Allow additional access?")
            requested = params.get("permissions")
            details = permission_request_summary(requested)
            if details is None:
                client.decline(request_id, method)
                return
        elif command_request:
            network = params.get("networkApprovalContext") or {}
            host = network.get("host")
            command = params.get("command")
            if not host and not command:
                client.decline(request_id, method)
                return
            title = tr("Allow network access?") if host else tr("Allow command?")
            parts = [tr("Destination: {host} ({protocol})", host=host, protocol=network.get('protocol'))] if host else []
            if command:
                parts.extend((tr("Working folder: {folder}", folder=params.get('cwd') or chat.cwd), command))
            details = "\n\n".join(parts)
        elif file_request:
            title = tr("Allow file changes?")
            target = params.get("grantRoot")
            details = (tr("Codex requested permission to apply changes in {target}.", target=target) if target else
                       tr("Codex requested permission to apply the file changes shown in this chat."))
        else:
            client.decline(request_id, method)
            return
        if params.get("reason"):
            details += "\n\n" + params["reason"]
        dialog = self.dialog(title)
        description = label(details, wrap=True)
        description.set_selectable(True)
        description.set_max_width_chars(52)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    max_content_height=320, propagate_natural_height=True)
        scroll.set_child(description)
        dialog.set_extra_child(scroll)
        dialog.add_response("decline", tr("Decline"))
        dialog.add_response("allow", tr("Allow for this turn") if permission_request else tr("Allow once"))
        dialog.set_default_response("decline")
        dialog.set_close_response("decline")

        def responded(_dialog, response):
            if self.client is not client:
                return
            if response != "allow" or self.running is not chat or chat.turn_id != turn_id:
                client.decline(request_id, method)
            elif permission_request:
                client.reply(request_id, {"permissions": requested, "scope": "turn"})
            else:
                client.reply(request_id, {"decision": "accept"})

        dialog.connect("response", responded)
        dialog.present(self)

    def show_question(self, client, chat, request_id, turn_id, questions):
        dialog = QuestionDialog(questions)
        self.question_dialogs[request_id] = (chat.id, dialog)

        def responded(_dialog, response):
            if self.question_dialogs.pop(request_id, None) is None or self.client is not client:
                return
            if self.running is not chat or chat.turn_id not in (None, turn_id):
                return
            answers = dialog.answers() if response == "send" else None
            client.reply(request_id, {"answers": answers or {}})

        dialog.connect("response", responded)
        dialog.present(self)

    def close_question(self, request_id, thread_id):
        pending = self.question_dialogs.get(request_id)
        if pending and pending[0] == thread_id:
            _, dialog = self.question_dialogs.pop(request_id)
            dialog.force_close()

    def dialog(self, title, body=""):
        return Adw.AlertDialog(heading=title, body=body, body_use_markup=False)

    def usage_key(self, provider=None):
        provider = provider or self.chat.provider
        if provider in CODEX_PROVIDERS:
            return "codex", fingerprint((self.account, self.cloud_scope, id(self.client), self.ready))
        if provider == "gemini-api":
            model = self.prefs["picks"].get(provider, {}).get("model")
            try:
                model = self.adapter_for(provider)._model(model)
            except GeminiApiError:
                model = model or "Gemini API"
            return provider, fingerprint(self.gemini_key), model
        if provider == "antigravity":
            return provider, antigravity_usage_context(self.prefs["commands"].get(provider) or None)
        return provider, cli_context(provider, self.prefs["commands"].get(provider))

    def refresh_usage(self, callback=None):
        """Keep the existing Codex RPC and guard it against account changes."""
        if not self.ready or not self.account:
            if callback:
                callback()
            self.update_usage_provider()
            return
        key = self.usage_key("codex")
        if key in self.usage_pending:
            return
        client = self.client
        ticket = object()
        self.usage_pending[key] = ticket
        self.usage_attempts[key] = time.time()

        def received(result, error):
            if self.usage_pending.get(key) is not ticket:
                return
            self.usage_pending.pop(key, None)
            if self.closing or client is not self.client or key != self.usage_key("codex"):
                return
            self.rates = result if not error else None
            self.usage_error = error_text(error) if error else ""
            if error:
                self.usage_snapshots.pop(key, None)
                self.usage_errors[key] = self.usage_error
            else:
                self.usage_snapshots[key] = CodexUsageAdapter.parse(result or {})
                self.usage_errors.pop(key, None)
            self.render_usage()
            if callback:
                callback()

        client.call("account/rateLimits/read", None, received)

    def update_usage_provider(self):
        if not self.usage_dialog:
            return
        key = self.usage_key()
        if key != self.usage_display_key:
            self.usage_display_key = key
            self.render_usage()
            self.refresh_selected_usage()
        elif self.chat.provider in CODEX_PROVIDERS:
            self.usage_dialog.set_body(PROVIDERS[self.chat.provider])

    def refresh_selected_usage(self):
        if not self.usage_dialog or self.closing:
            return
        provider = self.chat.provider
        key = self.usage_key()
        if provider in CODEX_PROVIDERS:
            self.refresh_usage()
            self.render_usage()
            return
        if provider == "gemini-api":
            if self.gemini_key:
                adapter = self.gemini_usage.setdefault(key[1], GeminiUsageAdapter())
                self.usage_snapshots[key] = adapter.read(key[2])
            self.render_usage()
            return
        if provider not in CLI_USAGE_ADAPTERS or key in self.usage_pending:
            return
        ticket = object()
        self.usage_pending[key] = ticket
        self.usage_attempts[key] = time.time()
        executable = self.prefs["commands"].get(provider) or None
        self.render_usage()

        def received(snapshot, error):
            if self.usage_pending.get(key) is not ticket:
                return
            self.usage_pending.pop(key, None)
            if self.closing or key != self.usage_key(provider):
                return
            if error:
                self.usage_snapshots.pop(key, None)
                self.usage_errors[key] = error
            else:
                self.usage_snapshots[key] = snapshot
                self.usage_errors.pop(key, None)
            if self.usage_display_key == key:
                self.render_usage()

        def work():
            try:
                adapter = CLI_USAGE_ADAPTERS[provider](executable)
                snapshot = adapter.read()
            except RuntimeError as error:
                dispatch(received, None, str(error))
            except Exception:
                dispatch(received, None, tr("Usage response was unreadable."))
            else:
                dispatch(received, snapshot, None)

        threading.Thread(target=work, daemon=True).start()

    def render_usage(self):
        if not self.usage_dialog or self.closing:
            return
        key = self.usage_key()
        # Always derive the heading and content from the same current selection.
        provider = self.chat.provider
        self.usage_dialog.set_heading(tr("Remaining usage"))
        self.usage_dialog.set_body(PROVIDERS[provider])
        clear(self.usage_box)
        snapshot = self.usage_snapshots.get(key)
        error = self.usage_errors.get(key)
        if error:
            self.usage_box.append(label(error, "muted", wrap=True))
        if key in self.usage_pending:
            self.usage_box.append(label(tr("Loading account limits…"), "muted"))
        if snapshot is None:
            self.usage_box.append(label(tr("Unavailable"), "muted"))
            if provider in CODEX_PROVIDERS and not (self.ready and self.account):
                self.usage_box.append(label(tr("Connect your Codex ChatGPT account to see its limits."), "muted", wrap=True))
            elif provider == "gemini-api" and not self.gemini_key:
                self.usage_box.append(label(tr("Connect to start chatting"), "muted", wrap=True))
            return
        now = time.time()
        if snapshot.note:
            self.usage_box.append(label(snapshot.note, "muted", wrap=True))
        if provider != "gemini-api":
            updated = datetime.datetime.fromtimestamp(snapshot.updated).strftime(tr("%b %d, %H:%M"))
            caption = tr("Cached usage · updated {updated}", updated=updated)
            if now - snapshot.updated > 120:
                caption = tr("Stale cached usage · updated {updated}", updated=updated)
            self.usage_box.append(label(caption, "muted", wrap=True))
        for row in snapshot.rows:
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            expired = row.resets_at is not None and row.resets_at <= now
            title = " · ".join(filter(None, (row.name, row.period)))
            if row.local:
                title += " · " + tr("Locally measured")
            section.append(label(title, wrap=True))
            if row.remaining is not None and not expired:
                section.append(label(tr("{remaining}% left", remaining=f"{round(row.remaining, 2):g}")))
                progress = Gtk.ProgressBar(fraction=row.remaining / 100)
                progress.add_css_class("usage-bar")
                section.append(progress)
            elif row.remaining_count is not None and not expired:
                section.append(label(tr("{remaining} left", remaining=row.remaining_count)))
            else:
                section.append(label(tr("Unavailable") if row.used is None else tr(
                    "Used {used} · Maximum {maximum}", used=row.used,
                    maximum=row.maximum if row.maximum is not None else tr("Unavailable")), "muted", wrap=True))
            if row.resets_at is not None:
                reset = datetime.datetime.fromtimestamp(row.resets_at).strftime(tr("%b %d, %H:%M"))
                section.append(label(tr("Resets {reset}", reset=reset), "muted"))
                seconds = max(0, int(row.resets_at - now))
                days, seconds = divmod(seconds, 86400)
                hours, seconds = divmod(seconds, 3600)
                minutes, seconds = divmod(seconds, 60)
                countdown = f"{hours:02}:{minutes:02}:{seconds:02}"
                if days:
                    countdown = tr("{days}d {clock}", days=days, clock=countdown)
                section.append(label(tr("Reset reached; awaiting updated usage.") if expired else tr(
                    "Resets in {countdown}", countdown=countdown), "muted"))
            else:
                section.append(label(tr("Reset time unavailable"), "muted"))
            self.usage_box.append(section)
        if not snapshot.rows:
            self.usage_box.append(label(tr("Unavailable"), "muted"))

    def usage_tick(self):
        if not self.usage_dialog or self.closing:
            self.usage_timer = 0
            return GLib.SOURCE_REMOVE
        previous_key = self.usage_display_key
        self.update_usage_provider()
        key = self.usage_key()
        if key != previous_key:
            return GLib.SOURCE_CONTINUE
        if self.chat.provider == "gemini-api" or time.time() - self.usage_attempts.get(key, 0) >= 60:
            self.refresh_selected_usage()
        else:
            self.render_usage()
        return GLib.SOURCE_CONTINUE

    def show_usage(self):
        if self.usage_dialog:
            self.usage_dialog.present(self)
            return
        dialog = self.dialog(tr("Remaining usage"))
        self.usage_dialog = dialog
        self.usage_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    max_content_height=330, propagate_natural_height=True)
        scroll.set_child(self.usage_box)
        dialog.set_extra_child(scroll)
        dialog.add_response("close", tr("Close"))
        dialog.set_close_response("close")

        def closed(*_args):
            self.usage_dialog = None
            self.usage_box = None
            self.usage_display_key = None
            if self.usage_timer:
                GLib.source_remove(self.usage_timer)
                self.usage_timer = 0

        dialog.connect("response", closed)
        self.update_usage_provider()
        self.usage_timer = GLib.timeout_add_seconds(1, self.usage_tick)
        dialog.present(self)

    def show_settings(self):
        dialog = Adw.PreferencesDialog(title=tr("Settings"))
        page = Adw.PreferencesPage()
        dialog.add(page)
        general = Adw.PreferencesGroup(title=tr("General"))
        page.add(general)
        language = Adw.ComboRow(
            title=tr("Language"),
            subtitle=tr("Takes effect when you reopen the app."),
            model=Gtk.StringList.new([tr("System language"), *LANGUAGE_NAMES.values()]),
        )
        preference = self.prefs.get("language", "system")
        language.set_selected(LANGUAGES.index(preference) if preference in LANGUAGES else 0)
        general.add(language)

        def change_language(row, _property):
            selected = row.get_selected()
            if selected < len(LANGUAGES):
                self.prefs["language"] = LANGUAGES[selected]
                self.save_settings()

        language.connect("notify::selected", change_language)
        workspace = Adw.PreferencesGroup(title=tr("Workspace"))
        page.add(workspace)
        projects = Adw.SwitchRow(title=tr("Show chats across projects"),
                                 subtitle=tr("Turn off to show chats in each provider’s default folder."),
                                 active=self.prefs.get("all_projects", True))
        workspace.add(projects)

        def set_all(row, *_args):
            self.prefs["all_projects"] = row.get_active()
            self.save_settings()
            self.refresh_recent()

        projects.connect("notify::active", set_all)
        provider = self.chat.provider
        default_folder = Adw.ActionRow(
            title=f"{PROVIDERS[provider]} · {tr('Default project folder')}",
            subtitle=str(self.state.workspace_path(provider)),
        )
        reset_folder = button(tr("Reset"), css="flat")
        reset_folder.set_valign(Gtk.Align.CENTER)
        reset_folder.set_sensitive(bool(self.state.project_for(provider)))

        def reset_project():
            self.state.set_project(provider, None)
            default_folder.set_subtitle(str(self.state.workspace_path(provider)))
            reset_folder.set_sensitive(False)
            self.save_settings()
            if self.chat.provider == provider:
                self.render_chat_header()
            self.refresh_recent()

        reset_folder.connect("clicked", lambda _widget: reset_project())
        default_folder.add_suffix(reset_folder)
        workspace.add(default_folder)

        shortcut_row = Adw.SwitchRow(title=tr("Global new chat shortcut"),
                                     subtitle=tr("{shortcut} opens a new chat from any app.", shortcut=GLOBAL_SHORTCUT_LABEL))
        status = shortcut_state()
        shortcut_row.set_active(status == "enabled")
        shortcut_row.set_sensitive(status != "unavailable")
        if status == "unavailable":
            shortcut_row.set_subtitle(tr("Available in a Hyprland session using a Lua configuration."))
        workspace.add(shortcut_row)

        def set_shortcut(row, _property):
            try:
                set_shortcut_enabled(row.get_active())
            except (OSError, RuntimeError) as error:
                shortcut_row.set_subtitle(str(error))
                row.handler_block(shortcut_handler)
                row.set_active(shortcut_state() == "enabled")
                row.handler_unblock(shortcut_handler)
            else:
                shortcut_row.set_subtitle(tr("{shortcut} opens a new chat from any app.", shortcut=GLOBAL_SHORTCUT_LABEL))

        shortcut_handler = shortcut_row.connect("notify::active", set_shortcut)

        codex = Adw.PreferencesGroup(title="Codex")
        page.add(codex)
        account_title = tr("Sign in with ChatGPT")
        account_description = tr("Use the account connected to Codex CLI.")
        if self.account:
            account_title = tr("Connected account")
            account_description = self.account.get("email") or self.account["type"]
        account = Adw.ActionRow(title=account_title, subtitle=account_description)
        connect = button(tr("Disconnect") if self.ready and self.account else tr("Connect"), css="flat")
        connect.set_valign(Gtk.Align.CENTER)

        def manage_connection():
            dialog.close()
            if self.ready and self.account:
                if self.running and self.running.provider in CODEX_PROVIDERS:
                    self.notify(tr("Stop the running Codex response before disconnecting."))
                else:
                    self.prefs["connect_on_launch"] = False
                    self.save_settings()
                    self.disconnected("")
            elif self.ready and self.account_checked:
                self.sign_in()
            elif self.ready:
                self.refresh_account(offer_login=True)
            else:
                self.connect_codex()

        connect.connect("clicked", lambda _button: manage_connection())
        account.add_suffix(connect)
        codex.add(account)

        modes = [mode for mode in MODES if mode not in {"full-access", "custom"}]
        access = Adw.ComboRow(title=tr("Default access"),
                              subtitle=tr("New chats start with this permission mode."),
                              model=Gtk.StringList.new([tr(MODES[mode][0]) for mode in modes]))
        access.set_selected(modes.index(self.default_access()))
        codex.add(access)

        def set_access(row, *_args):
            self.prefs["access_mode"] = modes[row.get_selected()]
            self.save_settings()
            self.refresh_access()

        access.connect("notify::selected", set_access)

        gemini = Adw.PreferencesGroup(title="Gemini API")
        page.add(gemini)
        key_row = Adw.ActionRow(title=tr("Gemini API key"), subtitle=tr("Connect with a Google AI Studio key."))

        def configure_gemini():
            dialog.close()
            self.show_gemini_connection()

        key_button = button(tr("Manage"), action=configure_gemini)
        key_button.set_valign(Gtk.Align.CENTER)
        key_row.add_suffix(key_button)
        gemini.add(key_row)

        other = Adw.PreferencesGroup(title=tr("Provider executables"),
                                     description=tr("Set the path to each installed CLI. Leave blank to use PATH."))
        page.add(other)
        for provider in ("codex", "claude", "grok", "antigravity"):
            name = PROVIDERS[provider]
            row = Adw.EntryRow(title=tr("{name} executable", name=name), show_apply_button=True,
                               text=self.prefs["commands"].get(provider, ""))
            other.add(row)
            row.connect("apply", lambda entry, key=provider: self.set_executable(key, entry.get_text().strip()))
        how = Adw.ActionRow(title="Claude Code",
                            subtitle=tr("Sign in separately with each CLI before using it here."))
        other.add(how)
        other.add(Adw.ActionRow(title="Grok Build", subtitle=tr(
            "Sign in with grok login. The default installation in ~/.grok/bin is detected automatically. Grok uses read-only tools here."
        )))
        other.add(Adw.ActionRow(title="Antigravity", subtitle=tr(
            "Sign in with agy login. Model quotas require a Google account sign-in."
        )))
        dialog.present(self)

    def set_executable(self, provider, path):
        if provider == "codex" and self.client:
            if self.running and self.running.provider in CODEX_PROVIDERS:
                self.notify(tr("Stop the running Codex response before changing its executable."))
                return
            self.disconnected("")
        self.prefs["commands"][provider] = path
        self.save_settings()
        if provider == self.chat.provider == "antigravity":
            self.refresh_picks()
            self.refresh_antigravity_models()
        elif provider == self.chat.provider == "claude":
            self.refresh_picks()
            self.refresh_claude_models()
        self.refresh_status()
        self.update_usage_provider()

    def on_close(self, _window):
        self.closing = True
        if self.cloud_refresh_source:
            GLib.source_remove(self.cloud_refresh_source)
            self.cloud_refresh_source = 0
        if self.cloud:
            self.cloud.close()
            self.cloud = None
        if self.usage_timer:
            GLib.source_remove(self.usage_timer)
            self.usage_timer = 0
        if self.paint_source:
            GLib.source_remove(self.paint_source)
            self.paint_source = 0
        self.chat_scroll.close()
        self.history_scroll.close()
        self.pending_paints.clear()
        if self.running and self.running.adapter:
            self.running.adapter.stop()
        if self.client:
            self.client.close()
        return False


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.window = None
        self.state = None
        self.add_main_option("new-chat", ord("n"), GLib.OptionFlags.NONE,
                             GLib.OptionArg.NONE, tr("Open a new chat"), None)

    def do_startup(self):
        GLib.set_application_name(APP_NAME)
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        display = Gdk.Display.get_default()
        if display:
            styles = Gtk.CssProvider()
            styles.load_from_path(str(SOURCE_DIR / "style.css"))
            Gtk.StyleContext.add_provider_for_display(display, styles, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def show_window(self):
        if not Gdk.Display.get_default():
            raise RuntimeError(tr("Open this app from a graphical Linux session."))
        if self.window is None:
            if self.state is None:
                self.state = LocalState()
            self.window = Window(self, self.state)
            self.window.connect("destroy", self.clear_window)
            if self.state.settings.get("connect_on_launch"):
                self.window.connect_codex()
        self.window.present()

    def do_activate(self):
        self.show_window()

    def clear_window(self, window):
        if self.window is window:
            self.window = None

    def do_command_line(self, command_line):
        try:
            self.show_window()
        except (OSError, RuntimeError) as error:
            print(error, file=sys.stderr)
            return 1
        if command_line.get_options_dict().contains("new-chat") and self.window:
            self.window.new_chat()
        return 0
