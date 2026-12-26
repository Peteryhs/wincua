"""Tests for Wake D3D11/DirectComposition GPU engine and offscreen renderer."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time

import mss
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageStat

from wincua.wake import gpu
from wincua.wake.model import Cursor, Edge, Frame, Glint, Monitor, Panel, Rim, Sprite, Trail, Wave
from wincua.wake.renderer import Renderer, _Pipeline, render_offscreen


def _has_d3d11() -> bool:
    try:
        dev = gpu.Device(with_dcomp=False)
        dev.close()
        return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _has_d3d11(), reason="D3D11 hardware device unavailable")


def _resource_counts() -> tuple[int, int, int]:
    k32 = ctypes.WinDLL("kernel32")
    u32 = ctypes.WinDLL("user32")
    k32.GetCurrentProcess.restype = wt.HANDLE
    k32.GetProcessHandleCount.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    u32.GetGuiResources.argtypes = [wt.HANDLE, wt.DWORD]
    u32.GetGuiResources.restype = wt.DWORD
    proc = k32.GetCurrentProcess()
    handles = wt.DWORD()
    k32.GetProcessHandleCount(proc, ctypes.byref(handles))
    return handles.value, u32.GetGuiResources(proc, 0), u32.GetGuiResources(proc, 1)


def _checker_backdrop(w: int = 320, h: int = 240, cell: int = 6) -> Image.Image:
    im = Image.new("RGB", (w, h), (220, 220, 220))
    dr = ImageDraw.Draw(im)
    for y in range(0, h, cell):
        for x in range(0, w, cell):
            if ((x // cell) + (y // cell)) % 2 == 0:
                dr.rectangle((x, y, x + cell - 1, y + cell - 1), fill=(30, 35, 45))
    return im


def test_empty_frame_byte_identical() -> None:
    bg = _checker_backdrop(200, 160)
    out = render_offscreen(Frame(), bg)
    assert out.tobytes() == bg.tobytes()


def test_pixels_far_outside_items_untouched() -> None:
    bg = _checker_backdrop(320, 240)
    frame = Frame(
        waves=[Wave(x=80, y=80, radius=30, width=20, bend=10, light=0.8)],
        cursors=[Cursor(x=80, y=80, size=24)],
        glints=[Glint(rect=(40, 40, 30, 12), radius=4, opacity=0.5)],
        edges=[Edge(rect=(30, 30, 90, 80), radius=6, thickness=2, progress=1.0, bloom=4)],
        panels=[Panel(rect=(20, 130, 90, 40), radius=8, opacity=1.0, fill=(0.1, 0.1, 0.1), border=(1, 1, 1, 0.1))],
    )
    out = render_offscreen(frame, bg)
    # Far right strip [220..320] must be byte-identical
    box = (220, 0, 320, 240)
    assert out.crop(box).tobytes() == bg.crop(box).tobytes()


def test_wave_bend_vs_zero_bend() -> None:
    bg = _checker_backdrop(240, 240, cell=8)
    # Pure displacement (light=0) must change pixels
    w_bend = render_offscreen(Frame(waves=[Wave(x=120, y=120, radius=55, width=36, bend=14, light=0.0)]), bg)
    assert ImageChops.difference(bg, w_bend).getbbox() is not None

    # bend=0, light=0 must leave pixels byte-identical
    w_zero = render_offscreen(Frame(waves=[Wave(x=120, y=120, radius=55, width=36, bend=0.0, light=0.0)]), bg)
    assert w_zero.tobytes() == bg.tobytes()

    # bend=0 with light > 0 adds specular light, so compare a black stripe and a white stripe
    # with zero-color light and zero specular shift: verify the sharp boundary stays at x % 16 == 8.
    stripes = Image.new("RGB", (240, 240), (0, 0, 0))
    dr = ImageDraw.Draw(stripes)
    for x in range(0, 240, 16):
        dr.rectangle((x, 0, x + 7, 239), fill=(255, 255, 255))
    w_light_only = render_offscreen(
        Frame(waves=[Wave(x=120, y=120, radius=55, width=36, bend=0.0, light=0.5, color=(0.0, 0.0, 0.0))]),
        stripes,
    )
    # Without displacement, black columns remain strictly darker than adjacent white columns
    # and never pick up white-stripe RGB values (no backdrop shift).
    out_px = w_light_only.load()
    for y in range(40, 200, 8):
        for x in range(8, 240, 16):
            # Inside black stripe (x+2) vs white stripe (x-2)
            b_val = out_px[x + 2, y][0]
            w_val = out_px[x - 2, y][0]
            assert b_val < 120 and w_val > 200, f"unexpected shift at ({x},{y}): black={b_val}, white={w_val}"


def test_cursor_visible_on_white_black_and_textured() -> None:
    frame = Frame(cursors=[Cursor(x=48, y=48, size=32)])
    for name, bg in (
        ("white", Image.new("RGB", (128, 128), (255, 255, 255))),
        ("black", Image.new("RGB", (128, 128), (0, 0, 0))),
        ("green", Image.new("RGB", (128, 128), (11, 136, 83))),
        ("checker", _checker_backdrop(128, 128, cell=6)),
    ):
        diff = ImageChops.difference(bg, render_offscreen(frame, bg)).crop((44, 44, 84, 84))
        mean = sum(ImageStat.Stat(diff).mean) / 3.0
        assert mean > 5.0, f"cursor barely visible on {name}: mean_diff={mean:.2f}"


def test_cursor_tip_is_the_hot_spot() -> None:
    bg = Image.new("RGB", (128, 128), (0, 0, 0))
    out = render_offscreen(Frame(cursors=[Cursor(x=40, y=40, size=40)]), bg)
    left, top, right, bottom = out.getbbox()
    assert 36 <= left <= 41 and 36 <= top <= 41, (left, top)
    assert right > 70 and bottom > 70


def test_panel_is_opaque_so_text_contrast_never_depends_on_the_wallpaper() -> None:
    bg = _checker_backdrop(320, 200, cell=4)
    frame = Frame(panels=[Panel(rect=(40, 50, 240, 60), radius=30, opacity=1.0, fill=(0.1, 0.1, 0.12), border=(1, 1, 1, 0.1))])
    stat = ImageStat.Stat(render_offscreen(frame, bg).crop((70, 60, 250, 100)))
    assert max(stat.stddev) < 1.5
    assert max(stat.mean) < 40


def test_trail_is_a_solid_band_without_gaps() -> None:
    bg = Image.new("RGB", (240, 80), (255, 255, 255))
    frame = Frame(trails=[Trail(points=[(20 + i * 10, 40) for i in range(20)], width=12, opacity=1.0, tail=1.0)])
    out = render_offscreen(frame, bg)
    row = [out.getpixel((x, 40)) for x in range(24, 206)]
    assert all(r < 40 for r, _, _ in row), "the middle of the trail must be fully coloured all the way"
    assert out.getpixel((110, 60)) == (255, 255, 255)


def test_premultiplied_output_valid() -> None:
    w, h = 256, 200
    bg = _checker_backdrop(w, h, cell=6)
    r, g, b, a = bg.convert("RGBA").split()
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
    frame = Frame(
        waves=[
            Wave(x=120, y=100, radius=55, width=40, bend=16, light=0.9),
            Wave(x=145, y=105, radius=45, width=32, bend=12, light=0.8),
        ],
        trails=[Trail(points=[(30, 40), (70, 60), (110, 90)], width=20, opacity=0.85)],
        edges=[Edge(rect=(20, 20, 200, 150), radius=10, thickness=2.2, progress=0.7, opacity=0.95, bloom=10)],
        panels=[Panel(rect=(30, 130, 180, 50), radius=10, opacity=0.8, fill=(0.08, 0.08, 0.08), border=(1, 1, 1, 0.1))],
        cursors=[Cursor(x=120, y=100, size=34, busy=1.0, spin=1.0), Cursor(x=60, y=60, size=30, wheel=1.0)],
    )
    dev = gpu.Device(with_dcomp=False)
    tex_bg = dev.create_texture2d(w, h, gpu.DXGI_FORMAT_B8G8R8A8_UNORM, data=bgra)
    srv_bg = dev.create_srv(tex_bg)
    tex_out = dev.create_texture2d(
        w, h, gpu.DXGI_FORMAT_B8G8R8A8_UNORM,
        bind_flags=gpu.D3D11_BIND_RENDER_TARGET | gpu.D3D11_BIND_SHADER_RESOURCE,
    )
    rtv_out = dev.create_rtv(tex_out)
    pipe = _Pipeline(dev, w, h)
    try:
        pipe.draw_frame(frame, rtv_out, srv_bg, 0.0, 0.0)
        raw = dev.read_texture_bgra(tex_out, w, h)
    finally:
        pipe.close()
        gpu.release(rtv_out)
        gpu.release(tex_out)
        gpu.release(srv_bg)
        gpu.release(tex_bg)
        dev.close()

    # Check every pixel satisfies channel <= alpha (allow 1 LSB rounding tolerance)
    for i in range(0, len(raw), 4):
        pb, pg, pr, pa = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        assert pb <= pa + 1 and pg <= pa + 1 and pr <= pa + 1, f"invalid premul at {i//4}: {(pr, pg, pb, pa)}"


def test_live_window_properties_and_capture_exclusion() -> None:
    u32 = ctypes.WinDLL("user32")
    u32.GetForegroundWindow.restype = wt.HWND
    u32.WindowFromPoint.argtypes = [wt.POINT]
    u32.WindowFromPoint.restype = wt.HWND

    fg_before = u32.GetForegroundWindow()
    patch_x, patch_y, patch_w, patch_h = 80, 80, 120, 120
    mon = Monitor(x=0, y=0, width=320, height=320)
    renderer = Renderer([mon], hidden_from_capture=True)
    try:
        assert len(renderer.hwnds) == 1
        our_hwnd = renderer.hwnds[0]
        magenta = Image.new("RGBA", (patch_w, patch_h), (255, 0, 255, 255))
        renderer.set_image("patch", magenta)
        renderer.draw(Frame(sprites=[Sprite(image="patch", rect=(patch_x, patch_y, patch_w, patch_h), opacity=1.0)]))
        renderer.wait_for_vsync(30)
        time.sleep(0.05)

        assert u32.GetForegroundWindow() == fg_before
        hit = u32.WindowFromPoint(wt.POINT(patch_x + patch_w // 2, patch_y + patch_h // 2))
        assert hit != our_hwnd

        with mss.MSS() as sct:
            shot = sct.grab({"left": patch_x, "top": patch_y, "width": patch_w, "height": patch_h})
        raw = shot.raw
        mag_count = sum(
            1 for i in range(0, len(raw), 4)
            if raw[i + 2] > 230 and raw[i + 1] < 25 and raw[i] > 230
        )
        assert mag_count == 0, f"capture-excluded overlay appeared in mss: {mag_count} magenta px"
    finally:
        renderer.close()
    assert renderer.hwnds == []


def test_create_close_no_leak() -> None:
    mon = Monitor(x=0, y=0, width=320, height=240)
    baseline = None
    for i in range(12):
        r = Renderer([mon], hidden_from_capture=True)
        r.draw(Frame(cursors=[Cursor(x=160, y=120, size=24)]))
        r.close()
        if i == 1:
            baseline = _resource_counts()
    final = _resource_counts()
    assert final[0] - baseline[0] <= 2, f"handle leak: {baseline} -> {final}"
    assert final[1] - baseline[1] <= 1, f"GDI leak: {baseline} -> {final}"
    assert final[2] - baseline[2] <= 1, f"USER leak: {baseline} -> {final}"


def test_rim_lights_the_edges_and_leaves_the_middle_alone() -> None:
    for tone in ((0, 0, 0), (255, 255, 255)):
        bg = Image.new("RGB", (400, 300), tone)
        out = render_offscreen(Frame(rims=[Rim(rect=(0, 0, 400, 300), depth=40, light=1.0)]), bg)
        middle = (60, 60, 340, 240)
        assert out.crop(middle).tobytes() == bg.crop(middle).tobytes()
        for at in ((200, 1), (200, 298), (1, 150), (398, 150)):
            r, g, _ = out.getpixel(at)
            assert g > r + 40, f"the edge must be green at {at} on {tone}: {out.getpixel(at)}"


def test_rim_bends_only_the_desktop_under_it() -> None:
    bg = _checker_backdrop(400, 300)
    flat = render_offscreen(Frame(rims=[Rim(rect=(0, 0, 400, 300), depth=40, light=1.0)]), bg)
    bent = render_offscreen(Frame(rims=[Rim(rect=(0, 0, 400, 300), depth=40, light=1.0, bend=12)]), bg)
    assert ImageChops.difference(flat, bent).getbbox() is not None
    middle = (60, 60, 340, 240)
    assert bent.crop(middle).tobytes() == bg.crop(middle).tobytes()


def test_rim_circle_divides_two_colours() -> None:
    bg = Image.new("RGB", (400, 300), (0, 0, 0))
    rim = Rim(
        rect=(0, 0, 400, 300), depth=40, light=1.0, color=(0.0, 0.0, 1.0), outer=(0.0, 1.0, 0.0), outer_light=1.0,
        x=0, y=150, radius=200, feather=10,
    )
    out = render_offscreen(Frame(rims=[rim]), bg)
    _, g, b = out.getpixel((40, 298))
    assert b > g + 60
    _, g, b = out.getpixel((360, 298))
    assert g > b + 60
