#!/usr/bin/env python3
"""Release stuck modifier keys in nested KWin's X11WindowedBackend.

KWin's X11WindowedBackend (used by steamos-nested-desktop inside Gamescope's
Xwayland :0) ignores XCB_FOCUS_OUT/XCB_FOCUS_IN and passes every KeyPress to
libxkbcommon unconditionally. When a Gamescope hotkey (e.g. Shift+Tab,
Ctrl+Shift+Tab) or SteamVR overlay steals focus while Ctrl/Shift is held, the
matching KeyRelease is lost and libxkbcommon's modifier refcount stays >= 1
even after physically tapping the key.

This tool can either:
  * run once (default) to unstick any currently stuck modifiers, or
  * run with --watch as a systemd user service to automatically release
    modifiers whenever KWin's X11 window loses/regains focus.
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import select
import signal
import sys
import time
from typing import Iterable, Sequence

LOG = logging.getLogger("kwin-unstick-modifiers")

KWIN_TITLE_SUBSTRING = "KDE Wayland Compositor"

# X11 event types
KEY_RELEASE = 3
FOCUS_IN = 9
FOCUS_OUT = 10
CREATE_NOTIFY = 16
DESTROY_NOTIFY = 17
MAP_NOTIFY = 19

# X11 event masks
KEY_RELEASE_MASK = 1 << 1
STRUCTURE_NOTIFY_MASK = 1 << 17
SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
FOCUS_CHANGE_MASK = 1 << 21

# X11 FocusIn / FocusOut detail values to ignore (not true focus loss/gain)
NOTIFY_INFERIOR = 2
NOTIFY_POINTER = 5

DEFAULT_MODIFIER_KEYSYMS: tuple[tuple[str, int], ...] = (
    ("Shift_L", 50),
    ("Shift_R", 62),
    ("Control_L", 37),
    ("Control_R", 105),
    ("Alt_L", 64),
    ("Alt_R", 108),
    ("Super_L", 133),
    ("Super_R", 134),
)


class XAnyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
    ]


class XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class XFocusChangeEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("mode", ctypes.c_int),
        ("detail", ctypes.c_int),
    ]


class XDestroyWindowEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("event", ctypes.c_ulong),
        ("window", ctypes.c_ulong),
    ]


class XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


class XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xany", XAnyEvent),
        ("xkey", XKeyEvent),
        ("xfocus", XFocusChangeEvent),
        ("xdestroywindow", XDestroyWindowEvent),
        ("pad", ctypes.c_long * 24),
    ]


XErrorHandlerFunc = ctypes.CFUNCTYPE(
    ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(XErrorEvent)
)


def decode_keymap(keymap: bytes) -> set[int]:
    """Return the set of X11 keycodes currently depressed in a 32-byte keymap."""
    held: set[int] = set()
    for byte_idx, byte_val in enumerate(keymap[:32]):
        if not byte_val:
            continue
        base = byte_idx * 8
        for bit in range(8):
            if byte_val & (1 << bit):
                held.add(base + bit)
    return held


def should_handle_focus_event(event_type: int, detail: int) -> bool:
    """Return True if a FocusIn/FocusOut event represents real focus change."""
    if event_type not in (FOCUS_IN, FOCUS_OUT):
        return False
    return detail not in (NOTIFY_INFERIOR, NOTIFY_POINTER)


class X11Client:
    """Minimal ctypes wrapper around libX11.so.6."""

    def __init__(self, display_name: str) -> None:
        self.display_name = display_name
        self._x11 = ctypes.CDLL("libX11.so.6")
        self._configure_signatures()
        # Keep the callback reference alive for the lifetime of the client so
        # benign BadWindow/BadDrawable races during tree walks never abort.
        self._error_handler = XErrorHandlerFunc(self._on_x_error)
        self._x11.XSetErrorHandler(self._error_handler)

        self._dpy = self._x11.XOpenDisplay(display_name.encode("utf-8"))
        if not self._dpy:
            raise RuntimeError(f"Failed to open X11 display {display_name!r}")

        self.root: int = self._x11.XDefaultRootWindow(self._dpy)
        self._net_wm_name: int = self._x11.XInternAtom(
            self._dpy, b"_NET_WM_NAME", 0
        )
        self._wm_name: int = self._x11.XInternAtom(self._dpy, b"WM_NAME", 0)
        self._last_ts = 0

    def _configure_signatures(self) -> None:
        x11 = self._x11
        x11.XSetErrorHandler.argtypes = [XErrorHandlerFunc]
        x11.XSetErrorHandler.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.restype = ctypes.c_int
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XConnectionNumber.argtypes = [ctypes.c_void_p]
        x11.XConnectionNumber.restype = ctypes.c_int
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XQueryTree.restype = ctypes.c_int
        x11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        x11.XGetWindowProperty.restype = ctypes.c_int
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XFree.restype = ctypes.c_int
        x11.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
        x11.XSelectInput.restype = ctypes.c_int
        x11.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.POINTER(XEvent),
        ]
        x11.XSendEvent.restype = ctypes.c_int
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSync.restype = ctypes.c_int
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XFlush.restype = ctypes.c_int
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XPending.restype = ctypes.c_int
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(XEvent)]
        x11.XNextEvent.restype = ctypes.c_int
        x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_char * 32]
        x11.XQueryKeymap.restype = ctypes.c_int
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XStringToKeysym.restype = ctypes.c_ulong
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte

    @staticmethod
    def _on_x_error(_dpy: int, err_ptr: ctypes.POINTER(XErrorEvent)) -> int:
        err = err_ptr.contents
        LOG.debug(
            "Ignoring X11 error code=%d req=%d resource=0x%x",
            err.error_code,
            err.request_code,
            err.resourceid,
        )
        return 0

    def close(self) -> None:
        if self._dpy:
            self._x11.XCloseDisplay(self._dpy)
            self._dpy = None

    def fileno(self) -> int:
        return int(self._x11.XConnectionNumber(self._dpy))

    def select_input(self, window: int, mask: int) -> None:
        self._x11.XSelectInput(self._dpy, window, mask)

    def sync(self) -> None:
        self._x11.XSync(self._dpy, 0)

    def flush(self) -> None:
        self._x11.XFlush(self._dpy)

    def pending(self) -> int:
        return int(self._x11.XPending(self._dpy))

    def next_event(self) -> XEvent:
        ev = XEvent()
        self._x11.XNextEvent(self._dpy, ctypes.byref(ev))
        return ev

    def query_held_keycodes(self) -> set[int]:
        keymap = (ctypes.c_char * 32)()
        self._x11.XQueryKeymap(self._dpy, keymap)
        return decode_keymap(bytes(keymap))

    def resolve_modifier_keycodes(
        self, modifiers: Sequence[tuple[str, int]] = DEFAULT_MODIFIER_KEYSYMS
    ) -> list[int]:
        keycodes: list[int] = []
        seen: set[int] = set()
        for name, fallback_kc in modifiers:
            ks = self._x11.XStringToKeysym(name.encode("ascii"))
            kc = int(self._x11.XKeysymToKeycode(self._dpy, ks)) if ks else 0
            if kc == 0:
                kc = fallback_kc
            if kc not in seen:
                seen.add(kc)
                keycodes.append(kc)
        return keycodes

    def get_window_title(self, window: int) -> str:
        for atom in (self._net_wm_name, self._wm_name):
            actual_type = ctypes.c_ulong()
            actual_fmt = ctypes.c_int()
            nitems = ctypes.c_ulong()
            bytes_after = ctypes.c_ulong()
            prop = ctypes.c_void_p()
            rc = self._x11.XGetWindowProperty(
                self._dpy,
                window,
                atom,
                0,
                1024,
                0,
                0,
                ctypes.byref(actual_type),
                ctypes.byref(actual_fmt),
                ctypes.byref(nitems),
                ctypes.byref(bytes_after),
                ctypes.byref(prop),
            )
            if rc == 0 and prop.value and nitems.value > 0:
                title = ctypes.string_at(prop.value, nitems.value).decode(
                    "utf-8", "replace"
                )
                self._x11.XFree(prop)
                return title
            if prop.value:
                self._x11.XFree(prop)
        return ""

    def find_windows_by_title(self, substring: str) -> list[tuple[int, str]]:
        found: list[tuple[int, str]] = []
        stack = [self.root]
        while stack:
            win = stack.pop()
            title = self.get_window_title(win)
            if substring in title:
                found.append((win, title))
            r, p = ctypes.c_ulong(), ctypes.c_ulong()
            children = ctypes.POINTER(ctypes.c_ulong)()
            n = ctypes.c_uint()
            if self._x11.XQueryTree(
                self._dpy,
                win,
                ctypes.byref(r),
                ctypes.byref(p),
                ctypes.byref(children),
                ctypes.byref(n),
            ):
                for i in range(n.value):
                    stack.append(int(children[i]))
                if children:
                    self._x11.XFree(children)
        return found

    def send_key_releases(
        self, window: int, keycodes: Iterable[int], repeat: int = 1
    ) -> int:
        now_ms = int(time.monotonic() * 1000) & 0xFFFFFFFF
        if now_ms <= self._last_ts:
            now_ms = (self._last_ts + 1) & 0xFFFFFFFF
        sent = 0
        for kc in keycodes:
            for _ in range(repeat):
                ev = XEvent()
                ev.xkey.type = KEY_RELEASE
                ev.xkey.display = self._dpy
                ev.xkey.window = window
                ev.xkey.root = self.root
                ev.xkey.time = (now_ms + sent) & 0xFFFFFFFF
                ev.xkey.keycode = kc
                ev.xkey.same_screen = 1
                rc = self._x11.XSendEvent(
                    self._dpy, window, 0, KEY_RELEASE_MASK, ctypes.byref(ev)
                )
                if rc != 0:
                    sent += 1
        self._last_ts = (now_ms + sent) & 0xFFFFFFFF
        self.flush()
        return sent


class ModifierWatchdog:
    """Tracks KWin X11 windows and sends synthetic KeyRelease on focus changes."""

    def __init__(
        self,
        client: X11Client,
        title_substring: str = KWIN_TITLE_SUBSTRING,
    ) -> None:
        self.client = client
        self.title_substring = title_substring
        self.modifier_keycodes = client.resolve_modifier_keycodes()
        self.tracked_windows: set[int] = set()

    def release_modifiers(
        self,
        window: int,
        *,
        repeat: int,
        respect_keymap: bool,
        reason: str,
    ) -> int:
        if respect_keymap:
            held = self.client.query_held_keycodes()
            targets = [kc for kc in self.modifier_keycodes if kc not in held]
        else:
            targets = list(self.modifier_keycodes)
        if not targets:
            return 0
        sent = self.client.send_key_releases(window, targets, repeat=repeat)
        LOG.info(
            "Released %d modifier keycode(s) (%d events) on 0x%x (%s)",
            len(targets),
            sent,
            window,
            reason,
        )
        return sent

    def unstick_once(self, repeat: int = 8) -> int:
        wins = self.client.find_windows_by_title(self.title_substring)
        if not wins:
            LOG.warning(
                "No window matching %r found on DISPLAY=%s",
                self.title_substring,
                self.client.display_name,
            )
            return 0
        total = 0
        for win, title in wins:
            LOG.info("Found KWin window 0x%x (%s)", win, title)
            total += self.release_modifiers(
                win, repeat=repeat, respect_keymap=True, reason="one-shot"
            )
        self.client.sync()
        return total

    def scan_windows(self, *, initial_repeat: int = 4) -> list[int]:
        found = self.client.find_windows_by_title(self.title_substring)
        found_ids = {win for win, _ in found}
        newly_added: list[int] = []

        for win, title in found:
            if win not in self.tracked_windows:
                self.client.select_input(
                    win, FOCUS_CHANGE_MASK | STRUCTURE_NOTIFY_MASK
                )
                self.tracked_windows.add(win)
                newly_added.append(win)
                LOG.info("Watching KWin window 0x%x (%s)", win, title)
                if initial_repeat > 0:
                    self.release_modifiers(
                        win,
                        repeat=initial_repeat,
                        respect_keymap=True,
                        reason="attached",
                    )

        stale = self.tracked_windows - found_ids
        for win in stale:
            self.tracked_windows.discard(win)
            LOG.info("Stopped watching vanished KWin window 0x%x", win)

        if newly_added:
            self.client.flush()
        return newly_added

    def handle_event(self, ev: XEvent, *, repeat: int = 4) -> None:
        ev_type = ev.type & 0x7F
        if ev_type == FOCUS_OUT:
            win = int(ev.xfocus.window)
            if win in self.tracked_windows and should_handle_focus_event(
                FOCUS_OUT, int(ev.xfocus.detail)
            ):
                # Release unconditionally on FocusOut: at the moment a Gamescope
                # hotkey steals focus, the modifier is still held in XQueryKeymap
                # and will be released while KWin is unfocused.
                self.release_modifiers(
                    win, repeat=repeat, respect_keymap=False, reason="FocusOut"
                )
        elif ev_type == FOCUS_IN:
            win = int(ev.xfocus.window)
            if win in self.tracked_windows and should_handle_focus_event(
                FOCUS_IN, int(ev.xfocus.detail)
            ):
                # Safety sweep on FocusIn for any modifier not physically held.
                self.release_modifiers(
                    win, repeat=repeat, respect_keymap=True, reason="FocusIn"
                )
        elif ev_type == DESTROY_NOTIFY:
            win = int(ev.xdestroywindow.window)
            if win in self.tracked_windows:
                self.tracked_windows.discard(win)
                LOG.info("KWin window 0x%x destroyed", win)
        elif ev_type in (CREATE_NOTIFY, MAP_NOTIFY):
            self.scan_windows(initial_repeat=repeat)


def run_watch_loop(
    display_name: str,
    title_substring: str,
    repeat: int,
    scan_interval: float,
) -> int:
    stop_requested = False

    def _request_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        LOG.info("Received signal %d, shutting down", signum)
        stop_requested = True

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    client: X11Client | None = None
    while not stop_requested:
        try:
            client = X11Client(display_name)
            break
        except RuntimeError as exc:
            LOG.warning("%s; retrying in 2s", exc)
            time.sleep(2.0)

    if stop_requested or client is None:
        return 0

    try:
        LOG.info("Connected to X11 display %s", display_name)
        client.select_input(client.root, SUBSTRUCTURE_NOTIFY_MASK)
        watchdog = ModifierWatchdog(client, title_substring=title_substring)
        watchdog.scan_windows(initial_repeat=repeat)
        client.sync()

        last_scan = time.monotonic()
        fd = client.fileno()
        while not stop_requested:
            while client.pending() > 0 and not stop_requested:
                ev = client.next_event()
                watchdog.handle_event(ev, repeat=repeat)

            now = time.monotonic()
            remaining = max(0.1, scan_interval - (now - last_scan))
            try:
                readable, _, _ = select.select([fd], [], [], remaining)
            except InterruptedError:
                continue

            if not readable and not stop_requested:
                watchdog.scan_windows(initial_repeat=repeat)
                last_scan = time.monotonic()
            elif time.monotonic() - last_scan >= scan_interval:
                watchdog.scan_windows(initial_repeat=repeat)
                last_scan = time.monotonic()
    finally:
        client.close()
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Release stuck modifier keys in nested KWin (X11WindowedBackend) "
            "via synthetic XSendEvent KeyRelease events."
        )
    )
    parser.add_argument(
        "--display",
        default=os.environ.get("DISPLAY", ":0"),
        help="Outer X11 display hosting KWin's window (default: $DISPLAY or :0)",
    )
    parser.add_argument(
        "--title",
        default=KWIN_TITLE_SUBSTRING,
        help="Window title substring identifying KWin (default: %(default)r)",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=None,
        help=(
            "Synthetic KeyRelease events per modifier keycode "
            "(default: 8 for one-shot, 4 for --watch)"
        ),
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run continuously, releasing modifiers on KWin FocusOut/FocusIn",
    )
    parser.add_argument(
        "--scan-interval",
        type=float,
        default=2.0,
        help="Seconds between KWin window discovery scans in --watch mode",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
        stream=sys.stderr,
    )
    repeat = args.repeat if args.repeat is not None else (4 if args.watch else 8)
    if repeat < 1:
        LOG.error("--repeat must be >= 1")
        return 2

    if args.watch:
        return run_watch_loop(
            display_name=args.display,
            title_substring=args.title,
            repeat=repeat,
            scan_interval=args.scan_interval,
        )

    client = X11Client(args.display)
    try:
        watchdog = ModifierWatchdog(client, title_substring=args.title)
        sent = watchdog.unstick_once(repeat=repeat)
        return 0 if sent > 0 else 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
