"""Animate wheel steps and keep the live chat end in view."""

import math

from gi.repository import Gdk, Gtk


class ChatScroll:
    def __init__(self, view, *, follow_end=True):
        self.view = view
        self.adjustment = view.get_vadjustment()
        self.follow_end = follow_end
        self.following = follow_end
        self.wheel_target = None
        self.tick_id = 0
        self.frame_time = 0
        self.writing = False
        self.closed = False

        self.adjustment.connect("changed", self.schedule)
        self.adjustment.connect("value-changed", self.on_position_changed)
        view.connect("map", self.schedule)
        view.connect("unmap", self.stop)

        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        scroll.connect("scroll", self.on_scroll)
        view.add_controller(scroll)

    def end(self):
        return max(self.adjustment.get_lower(), self.adjustment.get_upper() - self.adjustment.get_page_size())

    def follow_latest(self):
        self.wheel_target = None
        self.following = True
        self.schedule()

    def schedule(self, *_args):
        if (not self.closed and (self.following or self.wheel_target is not None)
                and not self.tick_id and self.view.get_mapped()):
            self.tick_id = self.view.add_tick_callback(self.advance)

    def on_position_changed(self, adjustment):
        if not self.writing:
            self.following = self.follow_end and self.end() - adjustment.get_value() <= 1
            self.stop()

    def on_scroll(self, controller, dx, dy):
        if dy == 0:
            return False
        lower, upper = self.adjustment.get_lower(), self.end()
        if upper <= lower:
            return False
        modifiers = Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK
        if dx or controller.get_current_event_state() & modifiers:
            return False
        if controller.get_unit() != Gdk.ScrollUnit.WHEEL or not self.animations_enabled():
            # GTK owns pixel scrolling, momentum and reduced-motion events.
            self.following = self.follow_end and dy > 0 and upper - self.adjustment.get_value() <= 1
            self.stop()
            return False

        current = self.adjustment.get_value()
        if dy > 0 and self.following and self.tick_id:
            return True
        base = current if self.wheel_target is None else self.wheel_target
        if dy * (base - current) < 0:
            # A direction change starts from the visible position, not the queued one.
            base = current
        step = max(self.adjustment.get_step_increment(), min(self.adjustment.get_page_size() * .18, 90))
        target = max(lower, min(upper, base + dy * step))
        if self.wheel_target is None and target == current:
            # Consume wheel steps at the bounds so GTK cannot accumulate overshoot.
            return True
        if dy > 0 and self.follow_end and target == upper:
            self.follow_latest()
            return True
        self.following = False
        self.wheel_target = target
        self.schedule()
        return True

    def animations_enabled(self):
        return self.view.get_settings().get_property("gtk-enable-animations")

    def advance(self, _view, clock):
        target = self.end()
        if self.wheel_target is not None:
            target = max(self.adjustment.get_lower(), min(target, self.wheel_target))
        current = self.adjustment.get_value()
        gap = target - current
        now = clock.get_frame_time()
        seconds = min((now - self.frame_time) / 1_000_000, 0.05) if self.frame_time else 1 / 60
        self.frame_time = now
        done = abs(gap) <= 1 or not self.animations_enabled()
        speed = .035 if self.wheel_target is not None else .045
        position = target if done else current + gap * (1 - math.exp(-seconds / speed))
        self.writing = True
        try:
            self.adjustment.set_value(position)
        finally:
            self.writing = False
        if done:
            self.following = self.follow_end and self.end() - target <= 1
            self.wheel_target = None
            self.tick_id = 0
            self.frame_time = 0
        return not done

    def stop(self, *_args):
        self.wheel_target = None
        if self.tick_id:
            self.view.remove_tick_callback(self.tick_id)
            self.tick_id = 0
            self.frame_time = 0

    def close(self):
        self.closed = True
        self.stop()
