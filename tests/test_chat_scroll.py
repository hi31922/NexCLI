"""Check automatic scrolling against a running GTK frame clock."""

import time
import unittest
from unittest.mock import Mock

import gi
gi.require_version('Gdk', '4.0')
gi.require_version('Gtk', '4.0')
from gi.repository import Gdk, GLib, Gtk

from nexcli.chat_scroll import ChatScroll


def pump_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return
        time.sleep(.004)
    raise AssertionError('Scroll did not reach the expected state')


@unittest.skipUnless(Gdk.Display.get_default(), 'A GTK display is required')
class ChatScrollTests(unittest.TestCase):
    def setUp(self):
        self.window = Gtk.Window(default_width=320, default_height=260)
        self.view = Gtk.ScrolledWindow()
        self.content = Gtk.DrawingArea(content_height=200)
        self.view.set_child(self.content)
        self.window.set_child(self.view)
        self.scroll = ChatScroll(self.view)
        self.position = self.view.get_vadjustment()
        self.settings = self.view.get_settings()
        animations = self.settings.get_property('gtk-enable-animations')
        self.addCleanup(self.settings.set_property, 'gtk-enable-animations', animations)
        self.addCleanup(self.window.destroy)
        self.addCleanup(self.scroll.close)
        self.settings.set_property('gtk-enable-animations', True)
        self.window.present()
        pump_until(lambda: self.view.get_mapped() and not self.scroll.tick_id)

    def test_scroll_moves_through_intermediate_positions_and_follows_growth(self):
        self.content.set_content_height(1100)
        pump_until(lambda: 0 < self.position.get_value() < self.scroll.end() - 1)
        first_end = self.scroll.end()
        self.content.set_content_height(1700)
        pump_until(lambda: self.scroll.end() > first_end and self.position.get_value() == self.scroll.end())
        self.assertFalse(self.scroll.tick_id)

    def test_manual_scroll_interrupts_and_following_resumes_at_end(self):
        self.content.set_content_height(1100)
        pump_until(lambda: 0 < self.position.get_value() < self.scroll.end() - 1)
        self.position.set_value(0)
        self.assertFalse(self.scroll.tick_id)
        self.content.set_content_height(1700)
        pump_until(lambda: self.position.get_upper() >= 1700)
        self.assertEqual(self.position.get_value(), 0)
        self.assertFalse(self.scroll.tick_id)
        self.position.set_value(self.scroll.end())
        self.content.set_content_height(2200)
        pump_until(lambda: self.position.get_upper() >= 2200 and self.position.get_value() == self.scroll.end())

    def test_disabled_animations_move_directly_to_the_end(self):
        self.settings.set_property('gtk-enable-animations', False)
        positions = []
        self.position.connect('value-changed', lambda adjustment: positions.append(adjustment.get_value()))
        self.content.set_content_height(1200)
        pump_until(lambda: self.position.get_value() > 0)
        self.assertEqual(positions, [self.scroll.end()])
        self.assertFalse(self.scroll.tick_id)

    def test_wheel_steps_accumulate_and_reverse_in_the_history_list(self):
        self.scroll.follow_end = self.scroll.following = False
        self.content.set_content_height(1400)
        pump_until(lambda: self.scroll.end() > 500)
        self.position.set_value(300)
        wheel = Mock()
        wheel.get_unit.return_value = Gdk.ScrollUnit.WHEEL
        wheel.get_current_event_state.return_value = Gdk.ModifierType(0)
        self.assertTrue(self.scroll.on_scroll(wheel, 0, 1))
        first = self.scroll.wheel_target
        self.assertTrue(self.scroll.on_scroll(wheel, 0, 1))
        target = self.scroll.wheel_target
        self.assertGreater(target, first)
        pump_until(lambda: 300 < self.position.get_value() < target - 1)
        before_reverse = self.position.get_value()
        self.assertTrue(self.scroll.on_scroll(wheel, 0, -1))
        reversed_target = self.scroll.wheel_target
        self.assertLess(reversed_target, before_reverse)
        pump_until(lambda: self.position.get_value() == reversed_target and not self.scroll.tick_id)

    def test_wheel_reverses_on_first_step_at_either_end_of_history(self):
        self.scroll.follow_end = self.scroll.following = False
        self.content.set_content_height(1400)
        pump_until(lambda: self.scroll.end() > 500)
        wheel = Mock()
        wheel.get_unit.return_value = Gdk.ScrollUnit.WHEEL
        wheel.get_current_event_state.return_value = Gdk.ModifierType(0)

        for edge, outward in ((self.position.get_lower(), -1), (self.scroll.end(), 1)):
            with self.subTest(outward=outward):
                self.position.set_value(edge)
                for _ in range(5):
                    self.assertTrue(self.scroll.on_scroll(wheel, 0, outward))
                self.assertEqual(self.position.get_value(), edge)
                self.assertIsNone(self.scroll.wheel_target)
                self.assertFalse(self.scroll.tick_id)

                self.assertTrue(self.scroll.on_scroll(wheel, 0, -outward))
                pump_until(lambda: (edge - self.position.get_value()) * outward > 0)
                pump_until(lambda: not self.scroll.tick_id)

    def test_wheel_to_bottom_keeps_following_a_growing_response(self):
        self.content.set_content_height(1200)
        pump_until(lambda: self.scroll.end() > 0 and self.position.get_value() == self.scroll.end())
        first_end = self.scroll.end()
        self.position.set_value(first_end - 10)
        wheel = Mock()
        wheel.get_unit.return_value = Gdk.ScrollUnit.WHEEL
        wheel.get_current_event_state.return_value = Gdk.ModifierType(0)
        self.assertTrue(self.scroll.on_scroll(wheel, 0, 1))
        self.content.set_content_height(1800)
        pump_until(lambda: self.scroll.end() > first_end and self.position.get_value() == self.scroll.end())
        self.assertTrue(self.scroll.following)

    def test_touchpad_and_disabled_animations_keep_native_scrolling(self):
        self.content.set_content_height(1200)
        pump_until(lambda: self.scroll.end() > 0 and self.position.get_value() == self.scroll.end())
        controller = Mock()
        controller.get_unit.return_value = Gdk.ScrollUnit.WHEEL
        controller.get_current_event_state.return_value = Gdk.ModifierType(0)
        self.assertTrue(self.scroll.on_scroll(controller, 0, -1))
        controller.get_unit.return_value = Gdk.ScrollUnit.SURFACE
        self.assertFalse(self.scroll.on_scroll(controller, 0, -4))
        self.assertFalse(self.scroll.tick_id)
        self.settings.set_property('gtk-enable-animations', False)
        controller.get_unit.return_value = Gdk.ScrollUnit.WHEEL
        self.assertFalse(self.scroll.on_scroll(controller, 0, -1))

    def test_modified_wheel_leaves_following_enabled(self):
        self.content.set_content_height(1200)
        pump_until(lambda: self.scroll.end() > 0 and self.position.get_value() == self.scroll.end())
        controller = Mock()
        controller.get_unit.return_value = Gdk.ScrollUnit.WHEEL
        controller.get_current_event_state.return_value = Gdk.ModifierType.SHIFT_MASK
        self.assertFalse(self.scroll.on_scroll(controller, 0, -1))
        self.assertTrue(self.scroll.following)
