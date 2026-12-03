import ctypes
import importlib.util
import pathlib
import unittest
from unittest import mock

SCRIPT_PATH = pathlib.Path(__file__).with_name("kwin-unstick-modifiers.py")
SPEC = importlib.util.spec_from_file_location("kwin_unstick_modifiers", SCRIPT_PATH)
assert SPEC and SPEC.loader
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


class FakeX11Client:
    def __init__(self, windows=None, held=None):
        self.display_name = ":0"
        self.root = 0x100
        self.windows = list(windows or [])
        self.held = set(held or [])
        self.selected = []
        self.sent = []
        self.synced = 0
        self.flushed = 0

    def resolve_modifier_keycodes(self):
        return [50, 62, 37, 105, 64, 108, 133, 134]

    def find_windows_by_title(self, substring):
        return [(w, t) for w, t in self.windows if substring in t]

    def query_held_keycodes(self):
        return set(self.held)

    def select_input(self, window, mask):
        self.selected.append((window, mask))

    def send_key_releases(self, window, keycodes, repeat=1):
        kcs = list(keycodes)
        self.sent.append((window, kcs, repeat))
        return len(kcs) * repeat

    def sync(self):
        self.synced += 1

    def flush(self):
        self.flushed += 1


class TestKwinUnstickModifiers(unittest.TestCase):
    def test_xevent_union_size_matches_xlib_lp64(self):
        self.assertEqual(ctypes.sizeof(mod.XEvent), 24 * ctypes.sizeof(ctypes.c_long))

    def test_decode_keymap(self):
        raw = bytearray(32)
        for kc in (37, 50, 105):
            raw[kc // 8] |= 1 << (kc % 8)
        self.assertEqual(mod.decode_keymap(bytes(raw)), {37, 50, 105})

    def test_focus_event_filtering(self):
        self.assertTrue(mod.should_handle_focus_event(mod.FOCUS_OUT, 0))
        self.assertTrue(mod.should_handle_focus_event(mod.FOCUS_IN, 3))
        self.assertFalse(mod.should_handle_focus_event(mod.FOCUS_OUT, mod.NOTIFY_INFERIOR))
        self.assertFalse(mod.should_handle_focus_event(mod.FOCUS_OUT, mod.NOTIFY_POINTER))
        self.assertFalse(mod.should_handle_focus_event(mod.KEY_RELEASE, 0))

    def test_oneshot_skips_physically_held_modifiers(self):
        client = FakeX11Client(
            windows=[(0x3E00000, "KDE Wayland Compositor - Press right control key")],
            held={50},  # Shift_L physically held
        )
        wd = mod.ModifierWatchdog(client)
        sent = wd.unstick_once(repeat=8)
        self.assertEqual(sent, 7 * 8)
        self.assertEqual(len(client.sent), 1)
        win, kcs, repeat = client.sent[0]
        self.assertEqual(win, 0x3E00000)
        self.assertEqual(repeat, 8)
        self.assertNotIn(50, kcs)
        self.assertIn(37, kcs)
        self.assertEqual(client.synced, 1)

    def test_focus_out_releases_unconditionally_even_when_keymap_shows_held(self):
        client = FakeX11Client(
            windows=[(0x3E00000, "KDE Wayland Compositor")],
            held={50, 37},  # Held at the moment Shift+Tab steals focus
        )
        wd = mod.ModifierWatchdog(client)
        wd.scan_windows(initial_repeat=0)
        self.assertIn(0x3E00000, wd.tracked_windows)
        self.assertEqual(
            client.selected,
            [(0x3E00000, mod.FOCUS_CHANGE_MASK | mod.STRUCTURE_NOTIFY_MASK)],
        )

        ev = mod.XEvent()
        ev.xfocus.type = mod.FOCUS_OUT
        ev.xfocus.window = 0x3E00000
        ev.xfocus.detail = 3  # NotifyNonlinear
        wd.handle_event(ev, repeat=4)

        self.assertEqual(len(client.sent), 1)
        _, kcs, repeat = client.sent[0]
        self.assertEqual(repeat, 4)
        self.assertIn(50, kcs)
        self.assertIn(37, kcs)

    def test_focus_in_respects_keymap_and_ignores_pointer_detail(self):
        client = FakeX11Client(
            windows=[(0x3E00000, "KDE Wayland Compositor")],
            held={37},
        )
        wd = mod.ModifierWatchdog(client)
        wd.scan_windows(initial_repeat=0)

        ignored = mod.XEvent()
        ignored.xfocus.type = mod.FOCUS_IN
        ignored.xfocus.window = 0x3E00000
        ignored.xfocus.detail = mod.NOTIFY_POINTER
        wd.handle_event(ignored, repeat=4)
        self.assertEqual(client.sent, [])

        real = mod.XEvent()
        real.xfocus.type = mod.FOCUS_IN
        real.xfocus.window = 0x3E00000
        real.xfocus.detail = 3
        wd.handle_event(real, repeat=4)
        self.assertEqual(len(client.sent), 1)
        self.assertNotIn(37, client.sent[0][1])
        self.assertIn(50, client.sent[0][1])

    def test_destroy_notify_untracks_window(self):
        client = FakeX11Client(windows=[(0x3E00000, "KDE Wayland Compositor")])
        wd = mod.ModifierWatchdog(client)
        wd.scan_windows(initial_repeat=0)
        self.assertIn(0x3E00000, wd.tracked_windows)

        ev = mod.XEvent()
        ev.xdestroywindow.type = mod.DESTROY_NOTIFY
        ev.xdestroywindow.window = 0x3E00000
        wd.handle_event(ev, repeat=4)
        self.assertNotIn(0x3E00000, wd.tracked_windows)


if __name__ == "__main__":
    unittest.main()
