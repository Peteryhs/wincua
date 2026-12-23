"""Tests for the cursor glow overlay: hook-driven tracking, OS cursor hiding, state balance.

Note: tests that exercise cursor hiding briefly hide the OS cursor (~1s each) and
the tracking test moves the cursor to two positions — both restore afterwards.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import time

import wincua.overlay as ov
from wincua import win32 as w
from wincua.overlay import OverlayController

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL


def _wait_visible(ctrl: OverlayController, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while not ctrl.is_visible and time.monotonic() < deadline:
        time.sleep(0.01)
    return ctrl.is_visible


def _wait_hidden(ctrl: OverlayController, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while ctrl.is_visible and time.monotonic() < deadline:
        time.sleep(0.01)
    return not ctrl.is_visible


def test_glow_tracks_cursor_with_hook_latency() -> None:
    """The glow must follow SendInput cursor moves promptly and land exactly on target."""
    ctrl = OverlayController(enabled=True, idle_timeout_s=5.0, cursor_hide=False)
    try:
        ctrl.begin_activity()
        assert _wait_visible(ctrl)
        time.sleep(0.3)  # fade-in
        surf = ctrl._cursor_surface
        assert surf is not None
        for target in [(520, 430), (880, 660)]:
            t0 = time.perf_counter()
            w.send_mouse_move(*target)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if surf.x == target[0] - 48 and surf.y == target[1] - 48:
                    break
                time.sleep(0.001)
            latency_ms = (time.perf_counter() - t0) * 1000
            assert (surf.x, surf.y) == (target[0] - 48, target[1] - 48), (
                f"glow did not track to {target}: at ({surf.x}, {surf.y})"
            )
            rc = wintypes.RECT()
            assert _user32.GetWindowRect(surf.hwnd, ctypes.byref(rc))
            assert (rc.left, rc.top) == (target[0] - 48, target[1] - 48), (
                f"OS window rect ({rc.left}, {rc.top}) != expected ({target[0]-48}, {target[1]-48})"
            )
            assert latency_ms < 250, f"glow tracking too slow: {latency_ms:.0f} ms"
    finally:
        ctrl.end_activity()
        ctrl.close()


def test_os_cursor_hidden_while_glow_visible_and_restored() -> None:
    before_mag = ov._mag_hidden_count
    before_timer = ov._timer_period_count
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.3)  # cursor_hide defaults True
    try:
        ctrl.begin_activity()
        assert _wait_visible(ctrl)
        time.sleep(0.2)
        assert ctrl._cursor_hidden is True
        assert ov._mag_hidden_count == before_mag + 1
        assert ov._timer_period_count == before_timer + 1
        ctrl.end_activity()
        assert _wait_hidden(ctrl, timeout=3.0)
        assert ctrl._cursor_hidden is False
        assert ov._mag_hidden_count == before_mag
        assert ov._timer_period_count == before_timer
    finally:
        ctrl.close()
    assert ov._mag_hidden_count == before_mag
    assert ov._timer_period_count == before_timer


def test_abort_restores_os_cursor() -> None:
    before_mag = ov._mag_hidden_count
    before_timer = ov._timer_period_count
    ctrl = OverlayController(enabled=True, idle_timeout_s=5.0, abort_reset_s=0.3)
    try:
        ctrl.begin_activity()
        assert _wait_visible(ctrl)
        assert ctrl._cursor_hidden is True
        ctrl.trigger_abort()
        assert _wait_hidden(ctrl, timeout=2.0)
        assert ctrl._cursor_hidden is False
        assert ov._mag_hidden_count == before_mag
        assert ov._timer_period_count == before_timer
    finally:
        ctrl.close()
    assert ov._mag_hidden_count == before_mag
    assert ov._timer_period_count == before_timer


def test_cursor_hide_can_be_disabled() -> None:
    """cursor_hide=False (WINCUA_CURSOR_HIDE=0) keeps the OS cursor visible."""
    before_mag = ov._mag_hidden_count
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.3, cursor_hide=False)
    try:
        ctrl.begin_activity()
        assert _wait_visible(ctrl)
        time.sleep(0.2)
        assert ctrl._cursor_hidden is False
        assert ov._mag_hidden_count == before_mag
        # timer resolution is still acquired while visible for smooth fades
        assert ov._timer_period_count >= 1
    finally:
        ctrl.end_activity()
        ctrl.close()
    assert ov._mag_hidden_count == before_mag
    assert ov._timer_period_count == 0
