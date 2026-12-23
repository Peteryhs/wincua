"""Tests for dim-glow mode (glow stays dimmed while annotations remain) and Esc banner geometry."""

from __future__ import annotations

import time

from PIL import Image

from wincua.annotations import make_annotation
from wincua.overlay import OverlayController, _draw_esc_banner, build_border_bgra
from wincua.win32 import get_virtual_screen_rect


def _wait_for(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.03)
    return bool(predicate())


def test_dim_bitmap_keeps_banner_bright() -> None:
    """Dim border: edge alpha capped at max_alpha, banner text still bright."""
    w, h = 1280, 720
    bgra = build_border_bgra(w, h, border_px=40, show_esc_banner=True, max_alpha=80)

    def _px(x: int, y: int) -> tuple[int, int, int, int]:
        idx = (y * w + x) * 4
        return (bgra[idx], bgra[idx + 1], bgra[idx + 2], bgra[idx + 3])

    # Top edge glow is dimmed
    assert _px(w // 2, 0)[3] <= 80
    # Banner pill still opaque dark with bright white text
    found_dark = False
    found_white = False
    for y in range(18, 60):
        for x in range(w // 2 - 120, w // 2 + 120, 2):
            b, g, r, a = _px(x, y)
            if a > 200 and r < 40 and g < 50 and b < 70:
                found_dark = True
            if a > 200 and r > 180 and g > 180 and b > 180:
                found_white = True
    assert found_dark is True
    assert found_white is True


def test_esc_banner_text_centered() -> None:
    """Banner label ink is vertically and horizontally centered inside the pill."""
    img = Image.new("RGBA", (600, 120), (0, 0, 0, 0))
    _draw_esc_banner(img)
    px = img.load()

    # Locate the pill by its dark fill (15, 23, 42, 224)
    pill_xs: list[int] = []
    pill_ys: list[int] = []
    text_xs: list[int] = []
    text_ys: list[int] = []
    for y in range(img.height):
        for x in range(img.width):
            r, g, b, a = px[x, y]
            if a > 200 and r < 40 and g < 50 and b < 70:
                pill_xs.append(x)
                pill_ys.append(y)
            if a > 200 and r > 180 and g > 180 and b > 180:
                text_xs.append(x)
                text_ys.append(y)
    assert pill_xs and text_xs, "banner pill or text not found"

    x0, x1 = min(pill_xs), max(pill_xs)
    y0, y1 = min(pill_ys), max(pill_ys)

    # Vertical centering: gaps above/below the text ink differ by at most 3px
    top_gap = min(text_ys) - y0
    bottom_gap = y1 - max(text_ys)
    assert abs(top_gap - bottom_gap) <= 3, f"vertical gaps: top {top_gap} | bottom {bottom_gap}"

    # Horizontal centering likewise
    left_gap = min(text_xs) - x0
    right_gap = x1 - max(text_xs)
    assert abs(left_gap - right_gap) <= 3, f"horizontal gaps: left {left_gap} | right {right_gap}"


def test_dim_glow_while_annotations_remain() -> None:
    """After activity ends, the glow dims instead of hiding while annotations are on screen."""
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.3, cursor_hide=False)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.x + vr.width // 2, vr.y + vr.height // 2

        ctrl.begin_activity()
        assert _wait_for(lambda: ctrl.is_visible), "overlay never became visible"

        ctrl.add_annotation(
            make_annotation("box", rect={"x": cx - 100, "y": cy - 50, "width": 200, "height": 100})
        )
        assert _wait_for(lambda: ctrl.annotations_visible), "annotation never became visible"

        ctrl.end_activity()
        # Idle timeout elapses -> dim mode, not hidden
        assert _wait_for(lambda: ctrl._border_dim), "never entered dim mode"
        assert ctrl.is_visible is True  # dim glow still shown
        assert ctrl.annotations_visible is True

        # New activity while dimmed -> back to bright
        ctrl.begin_activity()
        assert _wait_for(lambda: not ctrl._border_dim), "did not exit dim mode on activity"
        assert ctrl.is_visible is True
        ctrl.end_activity()
        assert _wait_for(lambda: ctrl._border_dim), "did not re-enter dim mode"

        # Clearing the last annotation fades the dim glow out entirely
        ctrl.clear_annotations()
        assert _wait_for(lambda: not ctrl.is_visible), "dim glow never hid after clear"
        assert ctrl._border_dim is False
    finally:
        ctrl.close()


def test_abort_during_dim_mode() -> None:
    """Esc/abort while dimmed hides everything and clears annotations."""
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.3, cursor_hide=False)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.x + vr.width // 2, vr.y + vr.height // 2

        ctrl.begin_activity()
        assert _wait_for(lambda: ctrl.is_visible)
        ctrl.add_annotation(
            make_annotation("box", rect={"x": cx - 100, "y": cy - 50, "width": 200, "height": 100})
        )
        ctrl.end_activity()
        assert _wait_for(lambda: ctrl._border_dim), "never entered dim mode"

        ctrl.trigger_abort()
        assert _wait_for(lambda: not ctrl.is_visible), "abort did not hide the dim glow"
        assert ctrl._border_dim is False
        assert ctrl.annotation_count == 0
        assert ctrl.annotations_visible is False
    finally:
        ctrl.close()
