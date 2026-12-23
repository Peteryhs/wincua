"""Tests for the click-through, capture-excluded blue border overlay."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import threading
import time

import pytest

from wincua.capture import capture_to_file
from wincua.overlay import (
    LLKHF_INJECTED,
    LLKHF_LOWER_IL_INJECTED,
    VK_ESCAPE,
    OverlayController,
    _is_physical_escape,
    build_border_bgra,
    build_cursor_glow_bgra,
)
from wincua.win32 import list_windows

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_user32.GetGuiResources.restype = wintypes.DWORD


def _gdi_object_count() -> int:
    return int(_user32.GetGuiResources(_kernel32.GetCurrentProcess(), 0))


def test_build_border_bgra_gradient() -> None:
    w, h = 400, 300
    bgra = build_border_bgra(w, h, border_px=40)
    assert len(bgra) == w * h * 4

    def _px(x: int, y: int) -> tuple[int, int, int, int]:
        idx = (y * w + x) * 4
        return (bgra[idx], bgra[idx + 1], bgra[idx + 2], bgra[idx + 3])

    # Outer top edge is blue and opaque-ish
    b, g, r, a = _px(w // 2, 0)
    assert a > 150
    assert b > r
    assert b <= a and g <= a and r <= a

    # Fades monotonically inward to fully transparent at center
    prev_a = a
    for y in (10, 20, 30, 39, h // 2):
        pb, pg, pr, pa = _px(w // 2, y)
        assert pa <= prev_a
        assert pb <= pa and pg <= pa and pr <= pa
        prev_a = pa
    assert _px(w // 2, h // 2)[3] == 0


def test_build_cursor_glow_bgra_radial() -> None:
    size = 96
    bgra = build_cursor_glow_bgra(size=size)
    assert len(bgra) == size * size * 4

    def _px(x: int, y: int) -> tuple[int, int, int, int]:
        idx = (y * size + x) * 4
        return (bgra[idx], bgra[idx + 1], bgra[idx + 2], bgra[idx + 3])

    # Every pixel must be validly premultiplied
    has_white_outline = False
    for i in range(0, len(bgra), 4):
        b, g, r, a = bgra[i], bgra[i + 1], bgra[i + 2], bgra[i + 3]
        assert b <= a and g <= a and r <= a
        if r > 200 and g > 200 and b > 200 and a > 200:
            has_white_outline = True

    c = size // 2
    assert _px(0, 0)[3] == 0
    # Tip at (c, c) is opaque
    assert _px(c, c)[3] > 180
    # Cursor body inside pointer is vibrant blue
    bb, bg, br, ba = _px(c + 5, c + 12)
    assert ba > 200 and bb > br
    assert has_white_outline is True


def test_build_border_bgra_with_esc_banner() -> None:
    w, h = 1280, 720
    bgra = build_border_bgra(w, h, show_esc_banner=True)
    assert len(bgra) == w * h * 4

    # Sample top-center pill region for dark pill fill and crisp white text
    found_dark = False
    found_white = False
    for y in range(18, 60):
        for x in range(w // 2 - 120, w // 2 + 120, 2):
            idx = (y * w + x) * 4
            b, g, r, a = bgra[idx], bgra[idx + 1], bgra[idx + 2], bgra[idx + 3]
            assert b <= a and g <= a and r <= a
            if a > 200 and r < 40 and g < 50 and b < 70:
                found_dark = True
            if a > 200 and r > 180 and g > 180 and b > 180:
                found_white = True
    assert found_dark is True
    assert found_white is True


def test_overlay_lifecycle_and_capture_exclusion() -> None:
    before_gdi = _gdi_object_count()
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.3)
    try:
        ctrl.begin_activity()
        deadline = time.monotonic() + 1.0
        while not ctrl.is_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.22)  # allow fade-in to complete

        assert ctrl.is_visible is True
        assert len(ctrl.hwnds) >= 1

        # Overlay must stay hidden from list_windows
        visible_hwnds = {w["hwnd"] for w in list_windows()}
        for hwnd in ctrl.hwnds:
            assert hwnd not in visible_hwnds

        # Captures work cleanly while overlay is active
        meta, _ = capture_to_file(inline=False)
        assert meta["width"] > 0 and meta["height"] > 0

        ctrl.end_activity()
        deadline = time.monotonic() + 2.0
        while ctrl.is_visible and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ctrl.is_visible is False
    finally:
        ctrl.close()

    after_gdi = _gdi_object_count()
    assert (after_gdi - before_gdi) < 10, f"GDI leak detected: {before_gdi} -> {after_gdi}"


def test_is_physical_escape_ignores_injected() -> None:
    assert _is_physical_escape(VK_ESCAPE, 0) is True
    assert _is_physical_escape(VK_ESCAPE, LLKHF_INJECTED) is False
    assert _is_physical_escape(VK_ESCAPE, LLKHF_LOWER_IL_INJECTED) is False
    assert _is_physical_escape(0x41, 0) is False


def test_abort_cancels_hides_and_auto_resets() -> None:
    ctrl = OverlayController(enabled=True, idle_timeout_s=2.0, abort_reset_s=0.35)
    cancel = threading.Event()
    try:
        ctrl.begin_activity()
        deadline = time.monotonic() + 1.0
        while not ctrl.is_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.is_visible is True

        ctrl.register_cancel_event(cancel)
        ctrl.trigger_abort()
        assert cancel.is_set() is True
        assert ctrl.is_aborted is True

        deadline = time.monotonic() + 0.5
        while ctrl.is_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.is_visible is False

        with pytest.raises(RuntimeError, match="user_aborted"):
            ctrl.check_aborted()

        # After quiet window with no further calls, latch auto-resets for the next task
        time.sleep(0.45)
        assert ctrl.is_aborted is False
        ctrl.check_aborted()
    finally:
        ctrl.unregister_cancel_event(cancel)
        ctrl.close()
