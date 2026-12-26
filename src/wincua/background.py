"""Background mode: act through UI Automation while the user keeps using the PC."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from . import win32 as _win32

_WATCH_S = 1.5
_POLL_S = 0.01
# Mouse buttons, Alt, and the Windows keys: how a user switches windows on purpose.
_SWITCH_KEYS = (0x01, 0x02, 0x04, 0x12, 0x5B, 0x5C)

_forced = False
_guard_lock = threading.Lock()
_guard_home: int | None = None
_guard_until = 0.0


def is_enabled() -> bool:
    return _win32.input_blocked()


def is_forced() -> bool:
    return _forced


def set_enabled(enabled: bool) -> None:
    if _forced and not enabled:
        raise ValueError("The user started wincua in background-only mode; it cannot be turned off")
    _win32.block_input(enabled)


def force() -> None:
    """Turn background mode on for the life of the process."""
    global _forced
    _forced = True
    _win32.block_input(True)


def unavailable(what: str, instead: str) -> RuntimeError:
    return RuntimeError(
        f"background_unavailable: {what} needs the user's mouse, keyboard, or focus. {instead} "
        "If there is no other way, ask the user before turning background mode off."
    )


def prepare_window(hwnd: int) -> dict:
    """Make hwnd usable without activating it: a minimized window is restored behind the others."""
    if not _win32.user32.IsWindow(hwnd):
        raise ValueError(f"Invalid window handle: {hwnd}")
    restored = bool(_win32.user32.IsIconic(hwnd))
    if restored:
        with keep_focus(_win32.get_window_pid(hwnd)):
            _win32.restore_behind(hwnd)
    return {
        "hwnd": int(hwnd),
        "focused": int(_win32.user32.GetForegroundWindow() or 0) == int(hwnd),
        "background": True,
        "restored": restored,
        "rect": _win32.get_window_rect(hwnd).to_dict(),
        "uipi_warning": None,
    }


def _watch(pid: int, home: int, until: float) -> None:
    while time.monotonic() < until:
        if any(_win32.user32.GetAsyncKeyState(vk) & 0x8000 for vk in _SWITCH_KEYS):
            return
        front = _win32.user32.GetForegroundWindow()
        if front and _win32.get_window_pid(front) == pid and _win32.user32.IsWindow(home):
            _win32.focus_window(home)
        time.sleep(_POLL_S)


@contextmanager
def keep_focus(pid: int, watch_s: float = _WATCH_S) -> Iterator[None]:
    """Give focus back if process pid grabs it during the block or shortly after.

    Some apps (Chromium among them) activate themselves when UI Automation touches them. The
    watch stops as soon as the user clicks or switches windows, so it never fights them.
    """
    global _guard_home, _guard_until
    with _guard_lock:
        home = int(_win32.user32.GetForegroundWindow() or 0)
        if home and _win32.get_window_pid(home) == pid:
            # Either the user is in this app, or it stole focus moments ago during another action.
            home = _guard_home if _guard_home and time.monotonic() < _guard_until else 0
        _guard_home = home or None
        _guard_until = time.monotonic() + watch_s
    if home:
        threading.Thread(
            target=_watch,
            args=(pid, home, time.monotonic() + watch_s),
            name="wincua-keep-focus",
            daemon=True,
        ).start()
    yield


if os.environ.get("WINCUA_BACKGROUND", "0").strip().lower() in ("1", "true", "on", "yes"):
    force()
