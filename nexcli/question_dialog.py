"""Codex app-server question form."""

from gi.repository import Adw, Gtk, Pango

from .i18n import tr


def wrapped_label(value):
    return Gtk.Label(label=value, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)


class QuestionDialog(Adw.AlertDialog):
    def __init__(self, questions):
        super().__init__(heading=tr("Codex has a question"), body_use_markup=False)
        self.fields = {}
        self.add_response("cancel", tr("Cancel"))
        self.add_response("send", tr("Send answers"))
        self.set_response_appearance("send", Adw.ResponseAppearance.SUGGESTED)
        self.set_close_response("cancel")
        self.set_default_response("send")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=440,
                                    propagate_natural_height=True)
        scroll.set_child(content)
        self.set_extra_child(scroll)
        for question in questions:
            content.append(self.question_fields(question))
        self.update_send()

    def question_fields(self, question):
        group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        for value, css in ((question["header"], "heading"), (question["question"], None)):
            caption = wrapped_label(value)
            if css:
                caption.add_css_class(css)
            group.append(caption)

        choices = []
        first = None
        for option in question.get("options") or ():
            check = Gtk.CheckButton()
            if first is None:
                first = check
            else:
                check.set_group(first)
            choice = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            choice.append(wrapped_label(option["label"]))
            if option["description"]:
                detail = wrapped_label(option["description"])
                detail.add_css_class("dim-label")
                choice.append(detail)
            check.set_child(choice)
            check.connect("toggled", lambda *_: self.update_send())
            group.append(check)
            choices.append((check, option["label"]))

        other = None
        field = None
        if not choices or question.get("isOther"):
            placeholder = tr("Write your own answer")
            field = Gtk.PasswordEntry(placeholder_text=placeholder) if question.get("isSecret") else Gtk.Entry(placeholder_text=placeholder)
            field.connect("changed", lambda *_: self.update_send())
            if choices:
                other = Gtk.CheckButton(label=placeholder, group=first)
                group.append(other)

                def show_other(button):
                    field.set_visible(button.get_active())
                    if button.get_active():
                        field.grab_focus()
                    self.update_send()

                other.connect("toggled", show_other)
                field.set_visible(False)
            group.append(field)

        self.fields[question["id"]] = (choices, other, field)
        return group

    def answers(self):
        result = {}
        for question_id, (choices, other, field) in self.fields.items():
            value = next((title for button, title in choices if button.get_active()), None)
            if value is None and field is not None and (other is None or other.get_active()):
                note = field.get_text().strip()
                if note:
                    value = "user_note: " + note
            if value is None:
                return None
            result[question_id] = {"answers": [value]}
        return result or None

    def update_send(self):
        self.set_response_enabled("send", bool(self.answers()))
