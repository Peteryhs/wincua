"""Tests for screen annotations: color parsing, validation, rendering, and overlay lifecycle."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import time

import pytest

from wincua.annotations import (
    KINDS,
    make_annotation,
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


def test_parse_color_names_and_hex() -> None:
    assert parse_color(None, (1, 2, 3, 110)) == (1, 2, 3, 110)
    assert parse_color("red", (0, 0, 0, 110)) == (255, 69, 58, 110)  # keeps default alpha
    assert parse_color("#11223344", (0, 0, 0, 255)) == (17, 34, 51, 68)
    assert parse_color("#112233", (0, 0, 0, 110)) == (17, 34, 51, 110)
    assert parse_color("  BLUE ", (0, 0, 0, 255)) == (30, 144, 255, 255)


def test_parse_color_invalid_raises() -> None:
    with pytest.raises(ValueError, match="Invalid color"):
        parse_color("notacolor", (0, 0, 0, 255))
    with pytest.raises(ValueError, match="Invalid color"):
        parse_color("#12345", (0, 0, 0, 255))
    with pytest.raises(ValueError, match="Invalid color"):
        parse_color("#GGGGGG", (0, 0, 0, 255))


def test_make_annotation_defaults() -> None:
    box = make_annotation("box", rect={"x": 10, "y": 20, "width": 100, "height": 50})
    assert box["kind"] == "box"
    assert box["color"] == [30, 144, 255, 255]
    assert box["thickness"] == 4
    assert box["rect"] == {"x": 10, "y": 20, "width": 100, "height": 50}

    hl_region = make_annotation("highlight", rect={"x": 0, "y": 0, "width": 50, "height": 20})
    assert hl_region["color"] == [255, 214, 10, 110]  # translucent marker yellow

    hl_stroke = make_annotation("highlight", points=[{"x": 0, "y": 0}, {"x": 10, "y": 10}])
    assert hl_stroke["thickness"] == 18  # fat marker stroke

    pen = make_annotation("pen", points=[{"x": 0, "y": 0}, {"x": 10, "y": 10}], arrow=True)
    assert pen["color"] == [255, 69, 58, 255]
    assert pen["arrow"] is True

    text = make_annotation("text", rect={"x": 5, "y": 6}, text="hello")
    assert text["font_size"] == 22
    assert text["color"] == [255, 255, 255, 255]
    assert text["text"] == "hello"

    # points are dropped for kinds that cannot render them
    boxed = make_annotation(
        "box",
        rect={"x": 0, "y": 0, "width": 10, "height": 10},
        points=[{"x": 0, "y": 0}, {"x": 5, "y": 5}],
    )
    assert "points" not in boxed


def test_make_annotation_validation() -> None:
    with pytest.raises(ValueError, match="Invalid annotation kind"):
        make_annotation("triangle", rect={"x": 0, "y": 0, "width": 10, "height": 10})
    with pytest.raises(ValueError, match="requires rect"):
        make_annotation("box")
    with pytest.raises(ValueError, match="positive width/height"):
        make_annotation("circle", rect={"x": 0, "y": 0, "width": 0, "height": 10})
    with pytest.raises(ValueError, match="requires points"):
        make_annotation("pen", rect={"x": 0, "y": 0, "width": 10, "height": 10})
    with pytest.raises(ValueError, match="at least 2"):
        make_annotation("pen", points=[{"x": 0, "y": 0}])
    with pytest.raises(ValueError, match="highlight requires rect"):
        make_annotation("highlight")
    with pytest.raises(ValueError, match="non-empty text"):
        make_annotation("text", rect={"x": 0, "y": 0}, text="  ")
    with pytest.raises(ValueError, match="x/y position"):
        make_annotation("text", text="hi")
    with pytest.raises(ValueError, match="Invalid color"):
        make_annotation("box", rect={"x": 0, "y": 0, "width": 10, "height": 10}, color="nope")
    assert set(KINDS) == {"box", "circle", "highlight", "pen", "text"}


def test_render_box_outline_and_fill() -> None:
    box = make_annotation("box", rect={"x": 50, "y": 40, "width": 120, "height": 80})
    img = render_annotations_rgba(400, 300, 0, 0, [box])
    assert img.size == (400, 300)

    r, g, b, a = img.getpixel((110, 41))  # top edge, middle
    assert a > 200 and b > 200 and r < 100  # solid dodger-blue outline
    assert img.getpixel((110, 80))[3] == 0  # center stays transparent without fill

    filled = make_annotation(
        "box", rect={"x": 50, "y": 40, "width": 120, "height": 80}, fill=True
    )
    img2 = render_annotations_rgba(400, 300, 0, 0, [filled])
    fr, fg, fb, fa = img2.getpixel((110, 80))
    assert 0 < fa <= 60 and fb > fr  # translucent blue tint inside


def test_render_circle() -> None:
    circle = make_annotation("circle", rect={"x": 100, "y": 60, "width": 100, "height": 100})
    img = render_annotations_rgba(400, 300, 0, 0, [circle])
    r, g, b, a = img.getpixel((150, 61))  # top of the ellipse
    assert a > 200 and r > 200 and g < 120  # red outline
    assert img.getpixel((101, 61))[3] < 60  # bounding-box corner is outside the ellipse
    assert img.getpixel((150, 110))[3] == 0  # center transparent without fill


def test_render_highlight_region_and_stroke() -> None:
    region = make_annotation("highlight", rect={"x": 60, "y": 200, "width": 200, "height": 30})
    img = render_annotations_rgba(400, 300, 0, 0, [region])
    r, g, b, a = img.getpixel((150, 215))
    assert r > 200 and g > 180 and b < 120 and 60 <= a <= 160  # translucent yellow
    assert img.getpixel((150, 260))[3] == 0  # outside the region

    stroke = make_annotation("highlight", points=[{"x": 50, "y": 50}, {"x": 200, "y": 50}])
    img2 = render_annotations_rgba(400, 300, 0, 0, [stroke])
    r, g, b, a = img2.getpixel((125, 50))
    assert r > 200 and g > 180 and 60 <= a <= 160  # marker stroke over the line
    assert img2.getpixel((125, 80))[3] == 0  # below the 18px stroke


def test_render_pen_with_arrow() -> None:
    pts = [{"x": 400, "y": 300}, {"x": 500, "y": 350}, {"x": 450, "y": 400}]
    plain = make_annotation("pen", points=pts)
    arrowed = make_annotation("pen", points=pts, arrow=True)
    img_plain = render_annotations_rgba(800, 600, 0, 0, [plain])
    img_arrow = render_annotations_rgba(800, 600, 0, 0, [arrowed])

    r, g, b, a = img_plain.getpixel((450, 325))  # midpoint of first segment
    assert a > 200 and r > 200  # solid red stroke

    # Arrowhead wing near the tip (450, 400): off the main line, only present with arrow=True
    assert img_arrow.getpixel((454, 386))[3] > 120
    assert img_plain.getpixel((454, 386))[3] < 60

    # The arrowhead adds a substantial cluster of strong pixels around the tip
    def _strong_pixels(img) -> int:
        return sum(
            1
            for y in range(375, 425)
            for x in range(425, 485)
            if img.getpixel((x, y))[3] > 120
        )

    assert _strong_pixels(img_arrow) >= _strong_pixels(img_plain) + 40


def test_render_text_label() -> None:
    label = make_annotation("text", rect={"x": 55, "y": 130}, text="Hi", background=True)
    img = render_annotations_rgba(400, 300, 0, 0, [label])
    r, g, b, a = img.getpixel((58, 133))  # inside the pill, near its top-left
    assert a > 200 and r < 60 and g < 60 and b < 80  # dark pill background

    found_white = False
    for y in range(130, 170):
        for x in range(55, 140):
            pr, pg, pb, pa = img.getpixel((x, y))
            if pa > 200 and pr > 200 and pg > 200 and pb > 200:
                found_white = True
                break
        if found_white:
            break
    assert found_white is True  # white text rendered on the pill

    yellow = make_annotation("text", rect={"x": 55, "y": 130}, text="Hi", color="yellow", background=True)
    img2 = render_annotations_rgba(400, 300, 0, 0, [yellow])
    found_yellow = any(
        img2.getpixel((x, y))[3] > 200
        and img2.getpixel((x, y))[0] > 200
        and img2.getpixel((x, y))[1] > 180
        and img2.getpixel((x, y))[2] < 120
        for y in range(130, 170)
        for x in range(55, 140)
    )
    assert found_yellow is True


def test_render_text_label_no_background() -> None:
    """Default: bare text with a contrast outline, no pill (padding corner stays transparent)."""
    label = make_annotation("text", rect={"x": 55, "y": 130}, text="Hi")
    assert label["background"] is False
    img = render_annotations_rgba(400, 300, 0, 0, [label])
    # padding corner of the label box: transparent without a pill
    assert img.getpixel((58, 133))[3] == 0
    # but glyph pixels exist (white text + dark outline)
    found_text = any(
        img.getpixel((x, y))[3] > 200 for y in range(130, 170) for x in range(55, 140)
    )
    assert found_text is True


def test_render_text_label_custom_background() -> None:
    label = make_annotation("text", rect={"x": 55, "y": 130}, text="Hi", background="#FF0000")
    assert label["background"] == [255, 0, 0, 224]
    img = render_annotations_rgba(400, 300, 0, 0, [label])
    r, g, b, a = img.getpixel((58, 133))
    assert a > 200 and r > 200 and g < 90 and b < 90  # custom red pill


def test_text_anchor_resolution() -> None:
    # Point target: default 'tl' puts the label's top-left at (x, y)
    a = make_annotation("text", rect={"x": 100, "y": 100}, text="Hi")
    assert a["anchor"] == "tl"
    assert (a["rect"]["x"], a["rect"]["y"]) == (100, 100)
    pw, ph = a["rect"]["width"], a["rect"]["height"]
    assert pw > 0 and ph > 0  # rect is the resolved label bbox

    # Point target with grid anchor: label's bottom-right at (x, y)
    b = make_annotation("text", rect={"x": 100, "y": 100}, text="Hi", anchor="br")
    assert (b["rect"]["x"], b["rect"]["y"]) == (100 - pw, 100 - ph)

    # Region target: default 'below' centers the label under the region (+gap)
    c = make_annotation("text", rect={"x": 100, "y": 100, "width": 200, "height": 50}, text="Hi")
    assert c["anchor"] == "below"
    assert c["rect"]["y"] == 150 + 6  # bottom + default gap (padding=6)
    assert c["rect"]["x"] == round(100 + 100 - pw / 2)  # horizontally centered

    # Region target with explicit anchors
    d = make_annotation("text", rect={"x": 100, "y": 100, "width": 200, "height": 50}, text="Hi", anchor="above")
    assert d["rect"]["y"] == 100 - ph - 6
    e = make_annotation("text", rect={"x": 100, "y": 100, "width": 200, "height": 50}, text="Hi", anchor="right")
    assert e["rect"]["x"] == 300 + 6
    f = make_annotation("text", rect={"x": 100, "y": 100, "width": 200, "height": 50}, text="Hi", anchor="mc")
    assert (f["rect"]["x"], f["rect"]["y"]) == (round(200 - pw / 2), round(125 - ph / 2))

    # Custom gap via padding
    g = make_annotation("text", rect={"x": 100, "y": 100, "width": 200, "height": 50}, text="Hi", padding=20)
    assert g["rect"]["y"] == 150 + 20

    with pytest.raises(ValueError, match="Invalid anchor"):
        make_annotation("text", rect={"x": 0, "y": 0}, text="Hi", anchor="sideways")


def test_measure_label_predicts_size() -> None:
    from wincua.annotations import measure_label

    w, h = measure_label("Hello", 22)
    a = make_annotation("text", rect={"x": 0, "y": 0}, text="Hello")
    assert (a["rect"]["width"], a["rect"]["height"]) == (w, h)
    w2, _ = measure_label("Hello world this is longer", 22)
    assert w2 > w  # longer text -> wider label


def test_arrow_minimum_segment() -> None:
    import math

    from wincua.annotations import MIN_ARROW_SEGMENT

    # Short final segment is extended along its direction so the head is visible
    p = make_annotation("pen", points=[{"x": 1840, "y": 500}, {"x": 1820, "y": 500}], arrow=True)
    p0, p1 = p["points"][-2], p["points"][-1]
    seg = math.hypot(p1["x"] - p0["x"], p1["y"] - p0["y"])
    assert seg == MIN_ARROW_SEGMENT
    assert p1["x"] == 1800  # extended leftward along the segment direction

    # Long segments are untouched
    q = make_annotation("pen", points=[{"x": 0, "y": 0}, {"x": 200, "y": 0}], arrow=True)
    assert q["points"][-1] == {"x": 200, "y": 0}

    with pytest.raises(ValueError, match="non-zero final segment"):
        make_annotation("pen", points=[{"x": 5, "y": 5}, {"x": 5, "y": 5}], arrow=True)


def test_render_origin_offset_and_clipping() -> None:
    # Monitor at screen origin (500, 200): a box at screen (550, 250) lands at local (50, 50)
    box = make_annotation("box", rect={"x": 550, "y": 250, "width": 100, "height": 80})
    img = render_annotations_rgba(400, 300, 500, 200, [box])
    r, g, b, a = img.getpixel((100, 51))
    assert a > 200 and b > 200  # top edge at local y=50
    assert img.getpixel((100, 45))[3] == 0  # above the box

    # Partially off-screen box still renders its visible part without error
    clipped = make_annotation("box", rect={"x": -50, "y": -50, "width": 200, "height": 200})
    img2 = render_annotations_rgba(400, 300, 0, 0, [clipped])
    assert img2.getpixel((147, 75))[3] > 200  # right edge visible

    # Fully off-screen annotation renders nothing
    offscreen = make_annotation("box", rect={"x": -5000, "y": -5000, "width": 100, "height": 100})
    img3 = render_annotations_rgba(400, 300, 0, 0, [offscreen])
    assert _max_alpha(img3) == 0


def test_render_empty_and_premultiplied_invariant() -> None:
    img = render_annotations_rgba(200, 150, 0, 0, [])
    assert img.size == (200, 150)
    assert _max_alpha(img) == 0

    annots = [
        make_annotation("box", rect={"x": 20, "y": 20, "width": 100, "height": 60}, fill=True),
        make_annotation("highlight", rect={"x": 40, "y": 40, "width": 80, "height": 30}),
        make_annotation("pen", points=[{"x": 10, "y": 100}, {"x": 150, "y": 120}], arrow=True),
        make_annotation("text", rect={"x": 25, "y": 90}, text="ok"),
    ]
    rgba = render_annotations_rgba(200, 150, 0, 0, annots)
    bgra = _premultiply_rgba_to_bgra(rgba)
    assert len(bgra) == 200 * 150 * 4
    for i in range(0, len(bgra), 4):
        b, g, r, a = bgra[i], bgra[i + 1], bgra[i + 2], bgra[i + 3]
        assert b <= a and g <= a and r <= a  # valid premultiplied pixels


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
