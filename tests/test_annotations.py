"""Tests for screen annotations: color parsing, validation, rendering, and overlay lifecycle."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import time

import pytest

from wincua.annotations import (
    KINDS,
    bounds_of,
    make_annotation,
    occupied,
    parse_color,
    render_annotations_rgba,
)
from wincua.capture import capture_to_file, grab_image
from wincua.overlay import OverlayController, _premultiply_rgba_to_bgra
from wincua.win32 import get_virtual_screen_rect, list_windows

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_user32.GetGuiResources.restype = wintypes.DWORD


def _gdi_object_count() -> int:
    return int(_user32.GetGuiResources(_kernel32.GetCurrentProcess(), 0))


def _max_alpha(img) -> int:
    return int(img.getchannel("A").getextrema()[1])


GREEN = [11, 136, 83]


def _rect(x: int, y: int, width: int = 0, height: int = 0) -> dict[str, int]:
    return {"x": x, "y": y, "width": width, "height": height}


def _overlaps(a: dict[str, int], b: dict[str, int]) -> bool:
    return (
        a["x"] < b["x"] + b["width"] and b["x"] < a["x"] + a["width"]
        and a["y"] < b["y"] + b["height"] and b["y"] < a["y"] + a["height"]
    )


def _is_green(pixel) -> bool:
    r, g, b, a = pixel
    return a > 200 and r < 50 and 110 < g < 165 and 60 < b < 110


def test_parse_color() -> None:
    assert parse_color(None) == (11, 136, 83, 255)
    assert parse_color("red", 110)[3] == 110
    assert parse_color("#11223344") == (17, 34, 51, 68)
    assert parse_color("#112233", 110) == (17, 34, 51, 110)
    assert parse_color("  BLUE ") == parse_color("blue")
    for bad in ("notacolor", "#12345", "#GGGGGG"):
        with pytest.raises(ValueError, match="Invalid color"):
            parse_color(bad)


def test_defaults_match_wake_and_follow_display_scaling() -> None:
    box = make_annotation("box", rect=_rect(100, 100, 100, 50), text="Hi")
    assert box["color"][:3] == GREEN
    large = make_annotation("box", rect=_rect(100, 100, 100, 50), text="Hi", scale=2.0)
    assert large["thickness"] > box["thickness"]
    assert large["label_rect"]["height"] > 1.7 * box["label_rect"]["height"]
    assert make_annotation("highlight", rect=_rect(0, 0, 50, 20))["color"][3] < 128
    # Outlines leave the element itself uncovered.
    assert box["rect"]["x"] < 100 and box["rect"]["width"] > 100


def test_validation() -> None:
    for args, message in (
        (("triangle", {"rect": _rect(0, 0, 9, 9)}), "Invalid annotation kind"),
        (("box", {}), "something to mark"),
        (("circle", {"rect": _rect(0, 0, 0, 10)}), "needs an area"),
        (("pen", {"rect": _rect(0, 0, 10, 10)}), "needs points"),
        (("pen", {"points": [{"x": 0, "y": 0}]}), "at least 2"),
        (("arrow", {"points": [(5, 5), (5, 5)]}), "at least 2 different"),
        (("text", {"rect": _rect(0, 0), "text": "  "}), "needs text"),
        (("box", {"rect": _rect(0, 0, 9, 9), "color": "nope"}), "Invalid color"),
        (("box", {"rect": _rect(0, 0, 9, 9), "side": "tl"}), "Invalid side"),
    ):
        with pytest.raises(ValueError, match=message):
            make_annotation(args[0], **args[1])
    assert set(KINDS) == {"box", "circle", "highlight", "arrow", "pen", "text"}


def test_labels_stay_on_screen_and_off_their_target() -> None:
    screen = _rect(0, 0, 1000, 700)
    for x, y in ((4, 4), (880, 4), (4, 640), (880, 640), (450, 640)):
        target = _rect(x, y, 110, 40)
        for side in (None, "below", "above", "left", "right"):
            a = make_annotation("box", rect=target, text="A label of some length", side=side, bounds=screen)
            label = a["label_rect"]
            assert label["x"] >= 0 and label["x"] + label["width"] <= 1000
            assert label["y"] >= 0 and label["y"] + label["height"] <= 700
            assert not _overlaps(label, a["rect"]), (x, y, side)


def test_labels_avoid_other_marks_and_honour_side() -> None:
    screen = _rect(0, 0, 1000, 700)
    first = make_annotation("box", rect=_rect(400, 200, 120, 40), text="First", bounds=screen)
    assert first["label_rect"]["y"] > 240
    second = make_annotation("box", rect=_rect(400, 300, 120, 40), bounds=screen)
    crowded = make_annotation(
        "box", rect=_rect(400, 200, 120, 60), text="First", bounds=screen, avoid=occupied(second)
    )
    assert not _overlaps(crowded["label_rect"], second["rect"])
    right = make_annotation("box", rect=_rect(400, 200, 120, 40), text="First", side="right", bounds=screen)
    assert right["label_rect"]["x"] >= 520


def test_labels_go_where_the_app_shows_nothing() -> None:
    target, screen = _rect(400, 200, 120, 40), _rect(0, 0, 1000, 700)
    busy = {"below": 0.12, "above": 0.05, "right": 0.0, "left": 0.02}

    def clutter(areas):
        return [busy["below" if y > 240 else "above" if y < 170 else "right" if x > 500 else "left"] for x, y, _, _ in areas]

    a = make_annotation("box", rect=target, text="First", bounds=screen, clutter=clutter)
    assert a["label_rect"]["x"] > 520
    asked = make_annotation("box", rect=target, text="First", bounds=screen, clutter=clutter, side="below")
    assert asked["label_rect"]["y"] > 240
    empty = make_annotation("box", rect=target, text="First", bounds=screen, clutter=lambda areas: [0.003] * 4)
    assert empty["label_rect"]["y"] > 240, "below unless there is a reason"


def test_long_labels_wrap_and_points_place_the_corner() -> None:
    short = make_annotation("text", rect=_rect(100, 100), text="Hi")
    assert (short["label_rect"]["x"], short["label_rect"]["y"]) == (100, 100)
    long = make_annotation("text", rect=_rect(100, 100), text="word " * 60)
    assert long["label_rect"]["width"] < 400
    assert long["label_rect"]["height"] > 3 * short["label_rect"]["height"]
    assert make_annotation("text", rect=_rect(0, 0), text="x" * 400)["label_rect"]["width"] < 400


def test_render_outlines_and_highlight() -> None:
    for kind in ("box", "circle"):
        a = make_annotation(kind, rect=_rect(100, 80, 120, 80))
        img = render_annotations_rgba(400, 300, 0, 0, [a])
        assert img.size == (400, 300)
        assert _is_green(img.getpixel((160, a["rect"]["y"] + 1)))
        assert img.getpixel((160, 120))[3] == 0, "the marked element stays clear"
    region = make_annotation("highlight", rect=_rect(60, 200, 200, 30))
    img = render_annotations_rgba(400, 300, 0, 0, [region])
    assert 40 <= img.getpixel((150, 215))[3] <= 128
    assert img.getpixel((150, 260))[3] == 0


def test_arrow_points_at_its_target() -> None:
    a = make_annotation("arrow", rect=_rect(300, 300, 100, 40), text="Here", bounds=_rect(0, 0, 800, 700))
    tip, start = a["points"][-1], a["points"][0]
    assert 296 <= tip[0] <= 404 and 290 <= tip[1] <= 350
    assert not _overlaps(a["label_rect"], _rect(300, 300, 100, 40))
    img = render_annotations_rgba(800, 700, 0, 0, [a])
    near_tip = [img.getpixel((round(tip[0]) + dx, round(tip[1]) + dy)) for dx in range(-8, 9) for dy in range(-8, 9)]
    assert any(_is_green(p) for p in near_tip)
    assert abs(start[1] - tip[1]) > 20 or abs(start[0] - tip[0]) > 20

    drawn = make_annotation("arrow", points=[{"x": 50, "y": 50}, {"x": 200, "y": 60}])
    assert drawn["points"][-1] == (200.0, 60.0)


def test_pen_is_one_unbroken_line() -> None:
    pen = make_annotation("pen", points=[{"x": 40, "y": 100}, {"x": 200, "y": 100}, {"x": 340, "y": 100}])
    img = render_annotations_rgba(400, 200, 0, 0, [pen])
    assert all(_is_green(img.getpixel((x, 100))) for x in range(44, 336))


@pytest.mark.parametrize("dark", [True, False])
def test_label_text_is_readable(dark: bool) -> None:
    from wincua.wake.motion import contrast_ratio

    label = make_annotation("text", rect=_rect(50, 50), text="HHHH", dark=dark)
    img = render_annotations_rgba(400, 200, 0, 0, [label])
    r = label["label_rect"]
    row = [img.getpixel((x, r["y"] + r["height"] // 2)) for x in range(r["x"] + 30, r["x"] + r["width"] - 8)]
    assert all(p[3] == 255 for p in row), "opaque, so the app underneath does not matter"
    colors = sorted((tuple(c / 255 for c in p[:3]) for p in row), key=sum)
    assert contrast_ratio(colors[0], colors[-1]) > 7


def test_offset_clipping_and_premultiplied_pixels() -> None:
    box = make_annotation("box", rect=_rect(550, 250, 100, 80))
    img = render_annotations_rgba(400, 300, 500, 200, [box])
    assert _is_green(img.getpixel((100, box["rect"]["y"] - 200 + 1)))
    away = make_annotation("box", rect=_rect(-5000, -5000, 100, 100))
    assert _max_alpha(render_annotations_rgba(400, 300, 0, 0, [away])) == 0
    assert _max_alpha(render_annotations_rgba(200, 150, 0, 0, [])) == 0

    marks = [
        make_annotation("box", rect=_rect(-20, 20, 100, 60), text="Partly off", number=3),
        make_annotation("highlight", rect=_rect(40, 40, 80, 30)),
        make_annotation("arrow", rect=_rect(150, 110, 90, 90), number=12),
    ]
    bgra = _premultiply_rgba_to_bgra(render_annotations_rgba(200, 150, 0, 0, marks))
    assert len(bgra) == 200 * 150 * 4
    assert all(max(bgra[i : i + 3]) <= bgra[i + 3] for i in range(0, len(bgra), 4))


def test_paint_stays_inside_the_reported_bounds() -> None:
    for a in (
        make_annotation("box", rect=_rect(300, 200, 100, 40), text="Label", number=1),
        make_annotation("arrow", rect=_rect(300, 200, 100, 40), text="Label"),
        make_annotation("pen", points=[(200, 200), (260, 120), (330, 260)]),
        make_annotation("circle", rect=_rect(300, 200, 100, 40), number=2),
    ):
        x, y, w, h = bounds_of(a)
        left, top, right, bottom = render_annotations_rgba(800, 600, 0, 0, [a]).getbbox()
        assert left > x and top > y and right < x + w and bottom < y + h, a["kind"]


def test_annotation_lifecycle_and_capture_exclusion() -> None:
    before_gdi = _gdi_object_count()
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.3)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.center
        ctrl.add_annotation(
            make_annotation("box", rect={"x": cx - 120, "y": cy - 60, "width": 240, "height": 120})
        )
        ctrl.add_annotation(
            make_annotation("text", rect={"x": cx - 120, "y": cy + 70}, text="test")
        )
        deadline = time.monotonic() + 3.0
        while not ctrl.annotations_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.annotations_visible is True
        assert ctrl.annotation_count == 2
        assert len(ctrl.hwnds) >= 1

        # Annotation windows must stay hidden from list_windows
        visible_hwnds = {w["hwnd"] for w in list_windows()}
        for hwnd in ctrl.hwnds:
            assert hwnd not in visible_hwnds

        # Captures work cleanly while annotations are shown (capture-excluded)
        meta, _ = capture_to_file(inline=False)
        assert meta["width"] > 0 and meta["height"] > 0

        # Undo removes only the most recent annotation; the rest stay visible
        assert ctrl.clear_annotations(last_only=True) == 1
        assert ctrl.annotation_count == 1
        time.sleep(0.3)  # allow repaint
        assert ctrl.annotations_visible is True

        assert ctrl.clear_annotations() == 1
        assert ctrl.annotation_count == 0
        deadline = time.monotonic() + 2.0
        while ctrl.annotations_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.annotations_visible is False
    finally:
        ctrl.close()

    after_gdi = _gdi_object_count()
    assert (after_gdi - before_gdi) < 10, f"GDI leak detected: {before_gdi} -> {after_gdi}"


def test_abort_clears_annotations() -> None:
    ctrl = OverlayController(enabled=True, idle_timeout_s=2.0, abort_reset_s=0.35)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.center
        ctrl.add_annotation(
            make_annotation("circle", rect={"x": cx - 50, "y": cy - 50, "width": 100, "height": 100})
        )
        deadline = time.monotonic() + 3.0
        while not ctrl.annotations_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.annotations_visible is True

        ctrl.trigger_abort()
        deadline = time.monotonic() + 2.0
        while ctrl.annotations_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.annotations_visible is False
        assert ctrl.annotation_count == 0
        assert ctrl.is_aborted is True
        with pytest.raises(RuntimeError, match="user_aborted"):
            ctrl.check_aborted()
    finally:
        ctrl.close()


def test_annotations_work_with_border_overlay_disabled() -> None:
    """Annotations force-start the controller even with WINCUA_OVERLAY=0 / Esc disabled."""
    ctrl = OverlayController(enabled=False, esc_abort=False)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.center
        stored = ctrl.add_annotation(
            make_annotation("box", rect={"x": cx - 80, "y": cy - 40, "width": 160, "height": 80})
        )
        assert stored["id"] == 1
        deadline = time.monotonic() + 3.0
        while not ctrl.annotations_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.annotations_visible is True
        assert ctrl.clear_annotations() == 1
        deadline = time.monotonic() + 2.0
        while ctrl.annotations_visible and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctrl.annotations_visible is False
    finally:
        ctrl.close()


def test_clear_annotation_by_id() -> None:
    ctrl = OverlayController(enabled=False, esc_abort=False)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.center
        a1 = ctrl.add_annotation(
            make_annotation("box", rect={"x": cx - 200, "y": cy - 100, "width": 100, "height": 60})
        )
        a2 = ctrl.add_annotation(
            make_annotation("box", rect={"x": cx - 50, "y": cy - 100, "width": 100, "height": 60})
        )
        a3 = ctrl.add_annotation(
            make_annotation("box", rect={"x": cx + 100, "y": cy - 100, "width": 100, "height": 60})
        )
        assert (a1["id"], a2["id"], a3["id"]) == (1, 2, 3)
        assert ctrl.clear_annotations(annot_id=2) == 1
        assert [a["id"] for a in ctrl.list_annotations()] == [1, 3]
        assert ctrl.clear_annotations(annot_id=999) == 0  # unknown id is a no-op
        assert ctrl.annotation_count == 2
        assert ctrl.clear_annotations() == 2
        assert ctrl.annotation_count == 0
    finally:
        ctrl.close()


def _magenta_count(img) -> int:
    return sum(
        1
        for y in range(0, img.height, 2)
        for x in range(0, img.width, 2)
        if (lambda p: p[0] > 200 and p[2] > 200 and p[1] < 90)(img.getpixel((x, y)))
    )


def _capture_magenta_baseline_and_shot(ctrl: OverlayController, rect: dict) -> tuple[int, int]:
    """Capture the region before and after showing a magenta box annotation."""
    before_img, _ = grab_image(region=rect)
    baseline = _magenta_count(before_img)
    ctrl.add_annotation(make_annotation("box", rect=rect, color="#FF00FF", thickness=6))
    deadline = time.monotonic() + 3.0
    while not ctrl.annotations_visible and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ctrl.annotations_visible is True
    time.sleep(0.2)
    after_img, _ = grab_image(region=rect)
    return baseline, _magenta_count(after_img)


def test_annotation_visible_in_capture_by_default() -> None:
    """Default: annotations appear in captures so the agent can see and adjust them."""
    ctrl = OverlayController(enabled=False, esc_abort=False)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.center
        rect = {"x": cx - 150, "y": cy - 75, "width": 300, "height": 150}
        baseline, after = _capture_magenta_baseline_and_shot(ctrl, rect)
        assert after > baseline, f"annotation not visible in capture (baseline={baseline}, after={after})"
    finally:
        ctrl.close()


def test_annotation_excluded_from_capture_when_configured() -> None:
    """annot_in_capture=False keeps annotations out of captures (WINCUA_ANNOT_IN_CAPTURE=0)."""
    ctrl = OverlayController(enabled=False, esc_abort=False, annot_in_capture=False)
    try:
        vr = get_virtual_screen_rect()
        cx, cy = vr.center
        rect = {"x": cx - 150, "y": cy - 75, "width": 300, "height": 150}
        baseline, after = _capture_magenta_baseline_and_shot(ctrl, rect)
        assert after == baseline, f"annotation leaked into capture (baseline={baseline}, after={after})"
    finally:
        ctrl.close()
