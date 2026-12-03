# Stuck Ctrl / Shift Keys on Steam Frame Desktop

## Summary

On Steam Frame's nested KDE Plasma desktop (`steamos-nested-desktop`), `Ctrl` or
`Shift` can become permanently stuck in desktop applications, and physically
tapping `Ctrl` or `Shift` does not unstick them.

The stuck state lives inside **`kwin_wayland`'s `libxkbcommon` modifier
state**—not in the kernel evdev driver or Gamescope's `Xwayland :0`. It happens
because three behaviors combine:

1. `steamos-nested-desktop` runs `kwin_wayland` on its **`X11WindowedBackend`**
   inside Gamescope's `Xwayland :0`.
2. Gamescope global hotkeys (`Shift+Tab`, `Ctrl+Shift+Tab`, `Ctrl+F11`,
   `Ctrl+F12`) and SteamVR overlays / VR keyboard steal X11 focus from KWin's
   `:0` window while `Ctrl`/`Shift` are held, so KWin never receives
   `XCB_KEY_RELEASE`.
3. `KWin::X11WindowedBackend` ignores focus-loss events and never releases held
   keys, while `KWin::KeyboardInputRedirection` passes every `KeyPress` to
   `libxkbcommon` unconditionally—incrementing `libxkbcommon`'s modifier
   refcount so every subsequent physical press+release does `+1` / `-1` and
   leaves the modifier stuck at `>= 1`.

---

## What We Found (Root Cause)

### Desktop input stack

```text
USB keyboard (/dev/input/event*)
  -> gamescope --backend openvr (Wayland: gamescope-0, Xwayland: :0 / :1)
    -> kwin_wayland (KWin::X11WindowedBackend, window "KDE Wayland Compositor...") on DISPLAY=:0
      -> nested Plasma Wayland (/run/user/1000/nested_plasma/wayland-0) & Xwayland :2
        -> desktop apps (Firefox, Konsole, Yakuake, plasmashell, ...)
```

`/usr/bin/steamos-nested-desktop` launches `dbus-run-session startplasma-wayland`
with `DISPLAY=:0` set and `WAYLAND_DISPLAY` unset (`GAMESCOPE_WAYLAND_DISPLAY=gamescope-0`
is exported instead). As a result, `kwin_wayland` logs:

```text
No backend specified, automatically choosing X11 because DISPLAY is set
```

and hosts the nested desktop inside an X11 window on `DISPLAY=:0`.

### Interaction 1 — Gamescope hotkeys & SteamVR focus steals drop `KeyRelease`

Gamescope registers global hotkeys that use `Shift_L` and `Control_L`:

- `GuideKeyboardHotkey`: `[Tab + Shift_L]`
- `QAMKeyboardHotkey`: `[Tab + Control_L + Shift_L]`
- `GRBackgroundRecordingToggle`: `[F11 + Control_L]`
- `GRMarker`: `[F12 + Control_L]`

When you hold `Shift_L` or `Control_L`, Gamescope forwards those `KeyPress`
events to `Xwayland :0` → KWin's `:0` window. Pressing `Tab` (or opening any
SteamVR overlay / bar / virtual keyboard) steals X11 focus away from KWin's
window. When you release `Shift_L`/`Control_L` while unfocused, KWin's window
never receives `XCB_KEY_RELEASE`.

### Interaction 2 — `KWin::X11WindowedBackend` ignores focus loss

In `KDE/kwin` (verified against `/usr/lib/libkwin.so.6`, KWin 6.6.2-1 on SteamOS):

- `X11WindowedOutput::init()` does not request `XCB_EVENT_MASK_FOCUS_CHANGE` or
  `XCB_EVENT_MASK_KEYMAP_STATE`.
- `X11WindowedBackend::handleEvent()` only handles `XCB_KEY_PRESS` (2),
  `XCB_KEY_RELEASE` (3), buttons (4/5), motion (6), enter (7), expose (12),
  configure (22), client message (33), mapping notify (34), and GE generic (35).
  It completely ignores `XCB_FOCUS_OUT` (10), `XCB_FOCUS_IN` (9), and
  `XCB_KEYMAP_NOTIFY` (11), and never releases held keys when focus leaves.
- By contrast, `KWin::WaylandBackend` (`WaylandInputDevice` in
  `src/backends/wayland/wayland_backend.cpp`) explicitly tracks `m_pressedKeys`
  and emits `KeyboardKeyState::Released` for every held key on `Keyboard::left`.
- As an extra quirk, `X11WindowedBackend::handleEvent()` also intercepts
  `XKB_KEY_Control_R` (`Right Ctrl`) to toggle `grabKeyboard()`.

### Interaction 3 — Why physically tapping Ctrl/Shift cannot unstick it

In `KDE/kwin:src/keyboard_input.cpp` (`KeyboardInputRedirection::processKeyInternal()`):

- `m_pressedKeys` deduplicates repeated key presses, **but `m_xkb->updateKey(key, state)`
  is called unconditionally** on every non-repeat press.
- `Xkb::updateKey()` calls `xkb_state_update_key(m_state, key + 8, XKB_KEY_DOWN)`.
- `libxkbcommon` **refcounts** depressed modifiers: two `DOWN` calls without an
  intervening `UP` leave the modifier refcount at `2`, so a single `UP` still
  leaves `depressed` non-zero.
- Once one `KeyRelease` is missed (refcount `1`), every physical press+release of
  Ctrl or Shift does `+1` then `-1`, keeping the modifier stuck forever.

---

## How We Found It

1. **Ruled out hardware / kernel evdev**: Queried `EVIOCGKEY` bitmaps on every
   `/dev/input/event*` device (including USB keyboard and mouse) — zero keys
   were pressed in the kernel.
2. **Ruled out `Xwayland :0` / `:2` and KDE Sticky Keys**:
   - `XQueryKeymap` and `XkbGetState` on `DISPLAY=:0` and nested `DISPLAY=:2`
     showed zero keys pressed and `base_mods=0x00`, `latched_mods=0x00`.
   - Checked `~/.config/kaccessrc` (absent — Sticky Keys not enabled) and
     `~/.config/kxkbrc` (`LayoutList=de,us`, `Use=true`).
   - Observed that desktop apps (Firefox, Konsole, Yakuake, plasmashell) are
     native Wayland clients on `/run/user/1000/nested_plasma/wayland-0`, so the
     stuck modifier had to be inside nested `kwin_wayland`.
3. **Found the trigger in logs**: `journalctl --user` and Steam logs showed
   Gamescope registering `Shift+Tab`, `Ctrl+Shift+Tab`, `Ctrl+F11`, `Ctrl+F12`
   and SteamVR overlays / `system.keyboard` stealing focus from KWin's `:0`
   window (`KDE Wayland Compositor - Press right control key to grab input`).
4. **Verified KWin binary and upstream source**:
   - Inspected `KDE/kwin` `src/backends/x11/x11_windowed_backend.cpp`,
     `src/backends/x11/x11_windowed_output.cpp`, `src/keyboard_input.cpp`,
     `src/xkb.cpp`, and `src/backends/wayland/wayland_backend.cpp`.
   - Confirmed `X11WindowedBackend::handleEvent` in the installed
     `/usr/lib/libkwin.so.6` via `objdump -d`: it skips `FocusOut`/`FocusIn`
     and strips the synthetic-event bit via `e->response_type & ~0x80`.
5. **Reproduced `libxkbcommon` refcounting directly** against the Frame's
   `libxkbcommon.so.0`:
   - `DOWN, DOWN, UP` → `depressed = 0x4` (still stuck)
   - extra `UP` → `depressed = 0x0`
   - extra `UP`s from `0` safely clamp at `0` without underflowing.
6. **Verified the fix live**: Sending synthetic `XSendEvent` `KeyRelease` events
   for modifier keycodes directly to KWin's `:0` window immediately unstuck a
   live stuck `Ctrl` key without restarting Plasma.

---

## How to Fix It

### Why `XSendEvent` works (and `XTest` does not)

`Xwayland :0` already considers the modifier key released, so `XTestFakeKeyEvent(..., False)`
is suppressed by the X server. By contrast, `XSendEvent(KeyRelease)` delivers a
synthetic `XCB_KEY_RELEASE` (`response_type = 3 | 0x80`) directly to KWin's `:0`
window. Because `X11WindowedBackend::handleEvent` masks `response_type & ~0x80`,
KWin processes it identically to a real release: removing the key from
`m_pressedKeys`, decrementing `libxkbcommon`'s refcount (clamped safely at `0`),
and immediately calling `m_xkb->forwardModifiers()` to update all Wayland apps.

### Option 1: One-shot unstick script

Run `kwin-unstick-modifiers.py` whenever a modifier gets stuck (either from
inside the desktop or over SSH with `DISPLAY=:0`):

```sh
DISPLAY=:0 ./kwin-unstick-modifiers.py
```

By default it finds KWin's window on `DISPLAY=:0`, skips any modifier currently
held in `XQueryKeymap`, and sends 8 synthetic `KeyRelease` events for each of
`Shift_L`, `Shift_R`, `Control_L`, `Control_R`, `Alt_L`, `Alt_R`, `Super_L`, and
`Super_R`.

### Option 2: Automatic `systemd --user` watchdog (recommended)

Steam Frame runs `systemd --user` with `gamescope-session.target` active and
`DISPLAY=:0` already imported into the user manager environment.

In `--watch` mode, `kwin-unstick-modifiers.py` selects `FocusChangeMask | StructureNotifyMask`
on KWin's `:0` window (non-exclusive in X11) and `SubstructureNotifyMask` on the
root window so it automatically tracks KWin across desktop restarts:

- On **`FocusOut`** (ignoring `NotifyInferior` / `NotifyPointer`): releases all
  modifier keycodes unconditionally—matching what `KWin::WaylandBackend` does on
  `wl_keyboard.leave` (important because the modifier is still held in
  `XQueryKeymap` at the instant a hotkey steals focus).
- On **`FocusIn`**: performs a safety sweep for any modifier not currently held
  in `XQueryKeymap`.

#### Install and enable on Steam Frame

Copy the script and unit file to the Frame:

```sh
mkdir -p ~/.local/bin ~/.config/systemd/user
install -m 0755 kwin-unstick-modifiers.py ~/.local/bin/kwin-unstick-modifiers.py
install -m 0644 kwin-unstick-modifiers.service ~/.config/systemd/user/kwin-unstick-modifiers.service
systemctl --user daemon-reload
systemctl --user enable --now kwin-unstick-modifiers.service
```

Check status and logs:

```sh
systemctl --user status kwin-unstick-modifiers.service
journalctl --user -u kwin-unstick-modifiers.service -n 50 --no-pager
```

Uninstall:

```sh
systemctl --user disable --now kwin-unstick-modifiers.service
rm -f ~/.config/systemd/user/kwin-unstick-modifiers.service ~/.local/bin/kwin-unstick-modifiers.py
systemctl --user daemon-reload
```

### Other workarounds / upstream fix notes

- **Force KWin XKB keymap reload**: Re-applying keyboard layout settings in KDE
  System Settings triggers `KeyboardLayout::reconfigure()` → `Xkb::updateKeymap()`
  → `xkb_state_new()`, resetting all depressed modifier refcounts to `0`.
- **Avoid triggering Gamescope hotkeys**: Avoid `Shift+Tab`, `Ctrl+Shift+Tab`,
  `Ctrl+F11`, `Ctrl+F12`, and `Right Ctrl` while using the nested desktop.
- **Upstream fix**: Either handle `XCB_FOCUS_OUT` (releasing tracked pressed keys)
  and deduplicate `m_xkb->updateKey()` calls in `KDE/kwin`, or run
  `steamos-nested-desktop` on KWin's `WaylandBackend` (`--wayland-display` via
  `gamescope-0`) instead of `X11WindowedBackend`.

---

## Tests

Run the local unit tests (no Frame or X server required):

```sh
python3 -m unittest discover -s steam_frame/kwin-stuck-modifiers -p 'test_*.py'
```
