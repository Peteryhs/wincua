"""Click-through, capture-excluded Win32 layered-window blue border overlay."""

from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes as wintypes
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import mss
from PIL import Image, ImageChops, ImageDraw, ImageFont

from .annotations import render_annotations_rgba
from .win32 import ensure_dpi_awareness, get_virtual_screen_rect

logger = logging.getLogger("wincua.overlay")

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# Window class / styles
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

# Layered window / display affinity
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
WDA_EXCLUDEFROMCAPTURE = 0x00000011
DIB_RGB_COLORS = 0
BI_RGB = 0

# Messages & timers
WM_DESTROY = 0x0002
WM_TIMER = 0x0113
WM_CLOSE = 0x0010
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_APP = 0x8000
WM_OVERLAY_SYNC = WM_APP + 1
WM_OVERLAY_QUIT = WM_APP + 2
WM_OVERLAY_HIDE_NOW = WM_APP + 3
WM_OVERLAY_ANNOT_SYNC = WM_APP + 4
TIMER_ANIM = 1
TIMER_IDLE = 2
TIMER_CURSOR = 3

# Low-level keyboard hook (physical Escape kill switch)
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
VK_ESCAPE = 0x1B
LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000002
WM_MOUSEMOVE = 0x0200

# SetWindowPos flags / z-order
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
HWND_TOPMOST = wintypes.HWND(-1)

_CLASS_NAME = "WinCUABorderOverlay"
_FADE_IN_MS = 150
_FADE_OUT_MS = 350
_FRAME_MS = 16
_CURSOR_GLOW_SIZE = 96
# Border gradient strength while idle with annotations on screen (bright default is 210).
_DIM_MAX_ALPHA = 80

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_uint64),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_uint64),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


# Explicit 64-bit safe signatures
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND,
    wintypes.HDC,
    ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE),
    wintypes.HDC,
    ctypes.POINTER(wintypes.POINT),
    wintypes.COLORREF,
    ctypes.POINTER(BLENDFUNCTION),
    wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(BITMAPINFO),
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

# --- System cursor hiding + timer resolution (process-wide, refcounted) ---
# ShowCursor() was tested on this Windows 11 machine and does NOT visibly hide the
# cursor (its counter is per-process and has no effect under DWM); the Magnification
# API's MagShowSystemCursor() does. Both helpers are refcounted so multiple
# OverlayControllers balance correctly, and atexit restores everything.
try:
    _mag = ctypes.WinDLL("magnification")
    _mag.MagInitialize.restype = wintypes.BOOL
    _mag.MagUninitialize.restype = wintypes.BOOL
    _mag.MagShowSystemCursor.argtypes = [wintypes.BOOL]
    _mag.MagShowSystemCursor.restype = wintypes.BOOL
except Exception:
    _mag = None

try:
    _winmm = ctypes.WinDLL("winmm")
    _winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
    _winmm.timeBeginPeriod.restype = wintypes.DWORD
    _winmm.timeEndPeriod.argtypes = [wintypes.UINT]
    _winmm.timeEndPeriod.restype = wintypes.DWORD
except Exception:
    _winmm = None

_state_lock = threading.Lock()
_mag_initialized = False
_mag_hidden_count = 0
_timer_period_count = 0


def _mag_hide_system_cursor() -> bool:
    """Hide the OS cursor process-wide via the Magnification API (refcounted)."""
    global _mag_initialized, _mag_hidden_count
    if _mag is None:
        return False
    with _state_lock:
        if not _mag_initialized:
            if not _mag.MagInitialize():
                logger.warning("MagInitialize failed; system cursor hiding unavailable")
                return False
            _mag_initialized = True
        if _mag_hidden_count == 0 and not _mag.MagShowSystemCursor(False):
            logger.warning("MagShowSystemCursor(FALSE) failed (err=%s)", ctypes.get_last_error())
            return False
        _mag_hidden_count += 1
        return True


def _mag_show_system_cursor() -> None:
    """Restore the OS cursor; balances _mag_hide_system_cursor (idempotent)."""
    global _mag_hidden_count
    if _mag is None:
        return
    with _state_lock:
        if _mag_hidden_count <= 0:
            return
        _mag_hidden_count -= 1
        if _mag_hidden_count == 0:
            _mag.MagShowSystemCursor(True)


def _acquire_timer_resolution() -> bool:
    """Request 1ms system timer resolution (refcounted) for smooth fades/tracking."""
    global _timer_period_count
    if _winmm is None:
        return False
    with _state_lock:
        if _timer_period_count == 0:
            _winmm.timeBeginPeriod(1)
        _timer_period_count += 1
        return True


def _release_timer_resolution() -> None:
    """Release the 1ms timer resolution request (idempotent)."""
    global _timer_period_count
    if _winmm is None:
        return
    with _state_lock:
        if _timer_period_count <= 0:
            return
        _timer_period_count -= 1
        if _timer_period_count == 0:
            _winmm.timeEndPeriod(1)


def _restore_system_state_at_exit() -> None:
    """Safety net: never leave the OS cursor hidden or timer resolution altered."""
    global _mag_hidden_count, _timer_period_count, _mag_initialized
    with _state_lock:
        if _mag is not None and _mag_hidden_count > 0:
            _mag.MagShowSystemCursor(True)
            _mag_hidden_count = 0
        if _winmm is not None and _timer_period_count > 0:
            _winmm.timeEndPeriod(1)
            _timer_period_count = 0
        if _mag is not None and _mag_initialized:
            _mag.MagUninitialize()
            _mag_initialized = False


atexit.register(_restore_system_state_at_exit)


def _is_physical_escape(vk_code: int, flags: int) -> bool:
    """Return True only for a real user Escape keypress (ignores SendInput/injected keys)."""
    return int(vk_code) == VK_ESCAPE and not (
        int(flags) & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)
    )


def _premultiply_rgba_to_bgra(img: Image.Image) -> bytes:
    """Convert a straight-RGBA Pillow image into premultiplied BGRA bytes."""
    r_ch, g_ch, b_ch, a_ch = img.convert("RGBA").split()
    pm_r = ImageChops.multiply(r_ch, a_ch)
    pm_g = ImageChops.multiply(g_ch, a_ch)
    pm_b = ImageChops.multiply(b_ch, a_ch)
    return Image.merge("RGBA", (pm_b, pm_g, pm_r, a_ch)).tobytes()


def _draw_esc_banner(rgba: Image.Image) -> None:
    """Composite a top-center 'Press Esc to stop' pill directly onto the RGBA border."""
    width, height = rgba.size
    scale = max(1.0, min(2.0, min(width, height) / 1080.0))
    font_size = max(11, round(15 * scale))
    font_path = r"C:\Windows\Fonts\seguisb.ttf"
    try:
        font = ImageFont.truetype(font_path, font_size)
    except OSError:
        font = ImageFont.load_default()

    label = "Press Esc to stop"
    draw = ImageDraw.Draw(rgba, "RGBA")
    bbox = draw.textbbox((0, 0), label, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    pad_x = round(16 * scale)
    pad_y = round(8 * scale)

    pill_w = pad_x * 2 + text_w
    pill_h = pad_y * 2 + text_h
    x0 = (width - pill_w) // 2
    y0 = round(18 * scale)
    x1 = x0 + pill_w
    y1 = y0 + pill_h
    radius = max(6, round(pill_h * 0.3))  # softly rounded corners, not a full stadium

    draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=(15, 23, 42, 224))
    cx, cy = x0 + pill_w / 2.0, y0 + pill_h / 2.0
    try:
        # Center the visible ink (not the font em-box, which sits low for mixed case).
        bb = font.getbbox(label)  # ink box relative to a left-ascender origin
        ocx = (bb[0] + bb[2]) / 2.0
        ocy = (bb[1] + bb[3]) / 2.0
        draw.text((cx - ocx, cy - ocy), label, font=font, fill=(255, 255, 255, 255), anchor="la")
    except Exception:
        # Fallback for bitmap fonts without anchor/getbbox support: center manually.
        draw.text(
            (cx - text_w / 2.0 - bbox[0], cy - text_h / 2.0 - bbox[1]),
            label,
            font=font,
            fill=(255, 255, 255, 255),
        )


def build_border_bgra(
    width: int,
    height: int,
    border_px: int | None = None,
    color_rgb: tuple[int, int, int] = (30, 144, 255),
    max_alpha: int = 210,
    show_esc_banner: bool = False,
) -> bytes:
    """Render a top-down premultiplied BGRA border with uniform cosine-bell falloff."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid overlay dimensions: {width}x{height}")
    if border_px is None:
        border_px = max(64, min(140, round(min(width, height) * 0.075)))
    edge = max(1, min(border_px, max(1, min(width, height) // 2)))

    denom = max(1, edge - 1)
    ramp = [
        round(max_alpha * ((0.5 * (1.0 + math.cos(math.pi * (i / denom)))) ** 1.8))
        for i in range(edge)
    ]
    if edge > 1:
        ramp[0] = max_alpha
        ramp[-1] = 0

    grad_col = Image.new("L", (1, edge))
    grad_col.putdata(ramp)

    top_strip = grad_col.resize((width, edge), Image.Resampling.NEAREST)
    bottom_strip = top_strip.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    left_strip = grad_col.transpose(Image.Transpose.ROTATE_90).resize(
        (edge, height), Image.Resampling.NEAREST
    )
    right_strip = left_strip.transpose(Image.Transpose.FLIP_LEFT_RIGHT)

    h_alpha = Image.new("L", (width, height), 0)
    h_alpha.paste(top_strip, (0, 0))
    if height >= 2 * edge:
        h_alpha.paste(bottom_strip, (0, height - edge))
    else:
        b_crop = h_alpha.crop((0, height - edge, width, height))
        h_alpha.paste(ImageChops.lighter(b_crop, bottom_strip), (0, height - edge))

    v_alpha = Image.new("L", (width, height), 0)
    v_alpha.paste(left_strip, (0, 0))
    if width >= 2 * edge:
        v_alpha.paste(right_strip, (width - edge, 0))
    else:
        r_crop = v_alpha.crop((width - edge, 0, width, height))
        v_alpha.paste(ImageChops.lighter(r_crop, right_strip), (width - edge, 0))

    # Screen blend eliminates diagonal corner creases where edges overlap
    alpha = ImageChops.screen(h_alpha, v_alpha)

    r, g, b = color_rgb
    rgba = Image.merge(
        "RGBA",
        (
            Image.new("L", (width, height), r),
            Image.new("L", (width, height), g),
            Image.new("L", (width, height), b),
            alpha,
        ),
    )
    if show_esc_banner:
        _draw_esc_banner(rgba)
    return _premultiply_rgba_to_bgra(rgba)


def _draw_rounded_polygon(
    draw: ImageDraw.ImageDraw,
    pts: list[tuple[float, float]],
    radius: float,
    color: tuple[int, int, int, int],
) -> None:
    draw.polygon(pts, fill=color)
    line_w = max(1, round(radius * 2))
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        draw.line((x0, y0, x1, y1), fill=color, width=line_w)
        draw.ellipse((x0 - radius, y0 - radius, x0 + radius, y0 + radius), fill=color)


def build_cursor_glow_bgra(
    size: int = _CURSOR_GLOW_SIZE,
    color_rgb: tuple[int, int, int] = (30, 144, 255),
    core_rgb: tuple[int, int, int] = (140, 220, 255),
    max_alpha: int = 195,
) -> bytes:
    """Render a rounded blue cursor with white outline over a smooth radial glow."""
    if size <= 0:
        raise ValueError(f"Invalid cursor glow size: {size}")

    c = size // 2
    glow_cx = c + 6.0
    glow_cy = c + 10.0
    glow_radius = min(size * 0.40, float(size - 1) - glow_cy, float(size - 1) - glow_cx)
    or_r, or_g, or_b = color_rgb
    cr_r, cr_g, cr_b = core_rgb

    glow_buf = bytearray(size * size * 4)
    for y in range(size):
        dy = y - glow_cy
        for x in range(size):
            d = math.hypot(x - glow_cx, dy) / glow_radius
            if d >= 1.0:
                continue
            falloff = (1.0 - d) ** 2.2
            a = round(max_alpha * falloff)
            if a <= 0:
                continue
            core_t = max(0.0, 1.0 - d * 1.8)
            r = round(or_r + (cr_r - or_r) * core_t)
            g = round(or_g + (cr_g - or_g) * core_t)
            b = round(or_b + (cr_b - or_b) * core_t)
            idx = (y * size + x) * 4
            glow_buf[idx] = r
            glow_buf[idx + 1] = g
            glow_buf[idx + 2] = b
            glow_buf[idx + 3] = a
    glow_img = Image.frombytes("RGBA", (size, size), bytes(glow_buf))

    # 4x supersampled rounded blue pointer with crisp white outline; tip sits at (c, c)
    ss = 4
    hi_size = size * ss
    cursor_hi = Image.new("RGBA", (hi_size, hi_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(cursor_hi, "RGBA")
    scale = (size / 96.0) * ss
    ox, oy = c * ss, c * ss
    pts = [
        (ox + 0.0 * scale, oy + 0.0 * scale),
        (ox + 0.0 * scale, oy + 23.0 * scale),
        (ox + 6.8 * scale, oy + 17.8 * scale),
        (ox + 17.2 * scale, oy + 17.8 * scale),
    ]
    _draw_rounded_polygon(draw, pts, 2.4 * scale, (255, 255, 255, 255))
    _draw_rounded_polygon(draw, pts, 1.0 * scale, (37, 130, 255, 255))
    cursor_img = cursor_hi.resize((size, size), Image.Resampling.LANCZOS)

    combined = Image.alpha_composite(glow_img, cursor_img)
    return _premultiply_rgba_to_bgra(combined)


@dataclass
class _MonitorSurface:
    hwnd: int
    mem_dc: int
    hbmp: int
    old_bmp: int
    x: int
    y: int
    width: int
    height: int
    bits: int = 0  # DIB section base pointer, for in-place pixel updates


_class_lock = threading.Lock()
_class_registered = False
_wndproc_keepalive: WNDPROC | None = None
_active_controllers: dict[int, OverlayController] = {}


def _overlay_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    ctrl = _active_controllers.get(int(hwnd))
    if ctrl is not None:
        handled = ctrl._handle_message(int(hwnd), msg, wparam, lparam)
        if handled is not None:
            return handled
    return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _ensure_class_registered() -> None:
    global _class_registered, _wndproc_keepalive
    if _class_registered:
        return
    with _class_lock:
        if _class_registered:
            return
        _wndproc_keepalive = WNDPROC(_overlay_wndproc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = _wndproc_keepalive
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = _CLASS_NAME
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise OSError(err, "RegisterClassExW failed for WinCUABorderOverlay")
        _class_registered = True


def _get_monitor_rects() -> list[tuple[int, int, int, int]]:
    try:
        with mss.MSS() as sct:
            mons = sct.monitors[1:]
            if mons:
                return [
                    (int(m["left"]), int(m["top"]), int(m["width"]), int(m["height"]))
                    for m in mons
                ]
    except Exception as exc:
        logger.warning("Failed to enumerate monitors via mss: %s", exc)
    vr = get_virtual_screen_rect()
    return [(vr.x, vr.y, vr.width, vr.height)]


class OverlayController:
    """Thread-safe controller managing click-through border glow windows and Escape kill switch."""

    def __init__(
        self,
        enabled: bool = True,
        idle_timeout_s: float = 8.0,
        esc_abort: bool = True,
        abort_reset_s: float = 10.0,
        annot_in_capture: bool = True,
        cursor_hide: bool = True,
    ) -> None:
        self.enabled = bool(enabled)
        self.idle_timeout_s = max(0.05, float(idle_timeout_s))
        self.esc_abort = bool(esc_abort)
        self.abort_reset_s = max(0.1, float(abort_reset_s))
        self._annot_in_capture = bool(annot_in_capture)
        self._cursor_hide = bool(cursor_hide)
        self._lock = threading.Lock()
        self._active_count = 0
        self._closed = False
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._ctrl_hwnd: int | None = None
        self._surfaces: list[_MonitorSurface] = []
        self._cursor_surface: _MonitorSurface | None = None
        self._last_cursor_alpha: int = -1
        self._visible = False
        self._alpha = 0
        self._target_alpha = 0
        self._fade_start_alpha = 0
        self._fade_start_time = 0.0
        self._fade_duration_s = _FADE_IN_MS / 1000.0
        self._animating = False
        self._aborted_until = 0.0
        self._cancel_events: set[threading.Event] = set()
        self._hook: int | None = None
        self._hook_proc_keepalive: HOOKPROC | None = None
        self._mouse_hook: int | None = None
        self._mouse_hook_proc_keepalive: HOOKPROC | None = None
        self._cursor_hidden = False
        self._timer_period_held = False
        self._border_dim = False
        self._annotations: list[dict[str, Any]] = []
        self._annot_surfaces: list[_MonitorSurface] = []
        self._annot_visible = False
        self._next_annot_id = 1
        atexit.register(self.close)

    @classmethod
    def from_env(cls) -> OverlayController:
        raw_enabled = os.environ.get("WINCUA_OVERLAY", "1").strip().lower()
        enabled = raw_enabled not in ("0", "false", "off", "no")
        raw_idle = os.environ.get("WINCUA_OVERLAY_IDLE_SEC", "8.0").strip()
        try:
            idle_s = float(raw_idle)
        except ValueError:
            idle_s = 8.0
        raw_esc = os.environ.get("WINCUA_ESC_ABORT", "1").strip().lower()
        esc_abort = raw_esc not in ("0", "false", "off", "no")
        raw_reset = os.environ.get("WINCUA_ABORT_RESET_SEC", "10.0").strip()
        try:
            abort_reset_s = float(raw_reset)
        except ValueError:
            abort_reset_s = 10.0
        raw_annot_cap = os.environ.get("WINCUA_ANNOT_IN_CAPTURE", "1").strip().lower()
        annot_in_capture = raw_annot_cap not in ("0", "false", "off", "no")
        raw_cursor_hide = os.environ.get("WINCUA_CURSOR_HIDE", "1").strip().lower()
        cursor_hide = raw_cursor_hide not in ("0", "false", "off", "no")
        return cls(
            enabled=enabled,
            idle_timeout_s=idle_s,
            esc_abort=esc_abort,
            abort_reset_s=abort_reset_s,
            annot_in_capture=annot_in_capture,
            cursor_hide=cursor_hide,
        )

    @property
    def is_visible(self) -> bool:
        return self._visible

    @property
    def is_aborted(self) -> bool:
        return time.monotonic() < self._aborted_until

    @property
    def hwnds(self) -> list[int]:
        out = [s.hwnd for s in self._surfaces]
        if self._cursor_surface is not None:
            out.append(self._cursor_surface.hwnd)
        out.extend(s.hwnd for s in self._annot_surfaces)
        return out

    @property
    def annotations_visible(self) -> bool:
        return self._annot_visible

    @property
    def annotation_count(self) -> int:
        with self._lock:
            return len(self._annotations)

    def register_cancel_event(self, ev: threading.Event) -> None:
        with self._lock:
            self._cancel_events.add(ev)
            if time.monotonic() < self._aborted_until:
                ev.set()

    def unregister_cancel_event(self, ev: threading.Event) -> None:
        with self._lock:
            self._cancel_events.discard(ev)

    def clear_abort(self) -> None:
        with self._lock:
            self._aborted_until = 0.0

    def trigger_abort(self) -> None:
        """Latch abort state, cancel in-flight cancellable ops, and hide overlay immediately."""
        with self._lock:
            self._aborted_until = time.monotonic() + self.abort_reset_s
            events = list(self._cancel_events)
            hwnd = self._ctrl_hwnd
        for ev in events:
            ev.set()
        if hwnd:
            user32.PostMessageW(hwnd, WM_OVERLAY_HIDE_NOW, 0, 0)

    def check_aborted(self) -> None:
        """Raise user_aborted if Escape was recently pressed (extending the quiet-reset latch)."""
        with self._lock:
            if time.monotonic() < self._aborted_until:
                self._aborted_until = time.monotonic() + self.abort_reset_s
                raise RuntimeError(
                    "user_aborted: User pressed Escape to end computer control. "
                    "STOP all GUI actions immediately, do not retry, and report to the user."
                )

    def add_annotation(self, annot: dict[str, Any]) -> dict[str, Any]:
        """Append an annotation (any thread) and repaint the annotation overlay."""
        with self._lock:
            if self._closed:
                raise RuntimeError("overlay controller is closed")
            stored = dict(annot)
            stored["id"] = self._next_annot_id
            self._next_annot_id += 1
            self._annotations.append(stored)
            idx = len(self._annotations) - 1
        if not self._ensure_started():
            with self._lock:
                if idx < len(self._annotations) and self._annotations[idx] is stored:
                    self._annotations.pop(idx)
            raise RuntimeError("annotation overlay unavailable (controller failed to start)")
        hwnd = self._ctrl_hwnd
        if hwnd:
            user32.PostMessageW(hwnd, WM_OVERLAY_ANNOT_SYNC, 0, 0)
        return dict(stored)

    def clear_annotations(self, last_only: bool = False, annot_id: int | None = None) -> int:
        """Remove annotations (any thread); returns how many were removed.

        annot_id removes one specific annotation; last_only removes the most recent;
        neither removes all.
        """
        with self._lock:
            if annot_id is not None:
                before = len(self._annotations)
                self._annotations = [a for a in self._annotations if a.get("id") != annot_id]
                removed = before - len(self._annotations)
            elif last_only:
                removed = 1 if self._annotations else 0
                if removed:
                    self._annotations.pop()
            else:
                removed = len(self._annotations)
                self._annotations.clear()
            hwnd = self._ctrl_hwnd
        if removed and hwnd:
            user32.PostMessageW(hwnd, WM_OVERLAY_ANNOT_SYNC, 0, 0)
        return removed

    def list_annotations(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(a) for a in self._annotations]

    def _ensure_started(self) -> bool:
        with self._lock:
            wanted = self.enabled or self.esc_abort or bool(self._annotations)
            closed = self._closed
        if not wanted or closed:
            return False
        if self._thread is None:
            with self._lock:
                if self._closed:
                    return False
                if self._thread is None:
                    t = threading.Thread(
                        target=self._run_loop, name="wincua-overlay", daemon=True
                    )
                    self._thread = t
                    t.start()
        return self._ready.wait(timeout=3.0) and self._ctrl_hwnd is not None

    def begin_activity(self) -> None:
        if (not self.enabled and not self.esc_abort) or self._closed:
            return
        with self._lock:
            self._active_count += 1
        if self._ensure_started() and self._ctrl_hwnd and self.enabled:
            user32.PostMessageW(self._ctrl_hwnd, WM_OVERLAY_SYNC, 0, 0)

    def end_activity(self) -> None:
        if (not self.enabled and not self.esc_abort) or self._closed:
            return
        with self._lock:
            self._active_count = max(0, self._active_count - 1)
            active = self._active_count
        if active == 0 and self._ctrl_hwnd and self.enabled:
            user32.PostMessageW(self._ctrl_hwnd, WM_OVERLAY_SYNC, 0, 0)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            hwnd = self._ctrl_hwnd
            thread = self._thread
        if hwnd:
            user32.PostMessageW(hwnd, WM_OVERLAY_QUIT, 0, 0)
        if thread and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        # Fallback if the overlay thread did not process QUIT: restore system state.
        self._on_glow_hidden()

    def _create_layered_surface(
        self,
        screen_dc: int,
        x: int,
        y: int,
        width: int,
        height: int,
        bgra: bytes,
        capture_excluded: bool = True,
    ) -> _MonitorSurface:
        hinst = kernel32.GetModuleHandleW(None)
        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        hwnd = user32.CreateWindowExW(
            ex_style, _CLASS_NAME, "", WS_POPUP, x, y, width, height, None, None, hinst, None
        )
        if not hwnd:
            raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
        if capture_excluded and not user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
            logger.warning(
                "SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) failed for hwnd=%s (err=%s)",
                hwnd,
                ctypes.get_last_error(),
            )
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits_ptr = ctypes.c_void_p()
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            user32.DestroyWindow(hwnd)
            raise OSError(ctypes.get_last_error(), "CreateCompatibleDC failed")
        hbmp = gdi32.CreateDIBSection(
            mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbmp or not bits_ptr.value:
            gdi32.DeleteDC(mem_dc)
            user32.DestroyWindow(hwnd)
            raise OSError(ctypes.get_last_error(), "CreateDIBSection failed")
        ctypes.memmove(bits_ptr.value, bgra, len(bgra))
        old_bmp = gdi32.SelectObject(mem_dc, hbmp)
        surf = _MonitorSurface(
            hwnd=int(hwnd),
            mem_dc=int(mem_dc),
            hbmp=int(hbmp),
            old_bmp=int(old_bmp),
            x=x,
            y=y,
            width=width,
            height=height,
            bits=int(bits_ptr.value),
        )
        _active_controllers[surf.hwnd] = self
        return surf

    def _create_surfaces(self) -> list[_MonitorSurface]:
        ensure_dpi_awareness()
        _ensure_class_registered()
        surfaces: list[_MonitorSurface] = []
        screen_dc = user32.GetDC(None)
        if not screen_dc:
            raise OSError(ctypes.get_last_error(), "GetDC(NULL) failed")
        try:
            for x, y, width, height in _get_monitor_rects():
                bgra = build_border_bgra(width, height, show_esc_banner=True)
                surfaces.append(
                    self._create_layered_surface(screen_dc, x, y, width, height, bgra)
                )
        except Exception:
            self._destroy_surfaces(surfaces)
            raise
        finally:
            user32.ReleaseDC(None, screen_dc)
        return surfaces

    def _create_cursor_surface(self) -> _MonitorSurface:
        ensure_dpi_awareness()
        _ensure_class_registered()
        screen_dc = user32.GetDC(None)
        if not screen_dc:
            raise OSError(ctypes.get_last_error(), "GetDC(NULL) failed")
        try:
            bgra = build_cursor_glow_bgra(_CURSOR_GLOW_SIZE)
            return self._create_layered_surface(
                screen_dc, 0, 0, _CURSOR_GLOW_SIZE, _CURSOR_GLOW_SIZE, bgra
            )
        finally:
            user32.ReleaseDC(None, screen_dc)

    def _create_hidden_ctrl_window(self) -> int:
        ensure_dpi_awareness()
        _ensure_class_registered()
        hinst = kernel32.GetModuleHandleW(None)
        hwnd = user32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            _CLASS_NAME,
            "",
            WS_POPUP,
            0,
            0,
            0,
            0,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            raise OSError(ctypes.get_last_error(), "CreateWindowExW failed for hidden ctrl window")
        _active_controllers[int(hwnd)] = self
        return int(hwnd)

    def _install_kb_hook(self) -> None:
        if not self.esc_abort or self._hook is not None:
            return

        def _hook_cb(ncode: int, wparam: int, lparam: int) -> int:
            if ncode >= 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN) and lparam:
                try:
                    kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if _is_physical_escape(kb.vkCode, kb.flags) and (
                        self._active_count > 0 or self._visible or self._annot_visible
                    ):
                        self.trigger_abort()
                except Exception:
                    pass
            return int(user32.CallNextHookEx(None, ncode, wparam, lparam))

        self._hook_proc_keepalive = HOOKPROC(_hook_cb)
        hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc_keepalive, None, 0)
        if hook:
            self._hook = int(hook)
        else:
            logger.warning(
                "SetWindowsHookExW(WH_KEYBOARD_LL) failed (err=%s); Escape kill switch disabled",
                ctypes.get_last_error(),
            )

    def _uninstall_kb_hook(self) -> None:
        if self._hook:
            try:
                user32.UnhookWindowsHookEx(self._hook)
            except Exception:
                pass
            self._hook = None
            self._hook_proc_keepalive = None

    def _install_mouse_hook(self) -> None:
        """Event-driven cursor-glow tracking: move the glow on every mouse-move event.

        The callback runs on this (overlay) thread via its message loop, so the glow
        tracks the cursor with event latency instead of timer-polling lag.
        """
        if self._mouse_hook is not None or self._cursor_surface is None:
            return

        def _hook_cb(ncode: int, wparam: int, lparam: int) -> int:
            if ncode >= 0 and wparam == WM_MOUSEMOVE and lparam and self._visible:
                try:
                    ms = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    self._move_cursor_surface(int(ms.pt.x), int(ms.pt.y))
                except Exception:
                    pass
            return int(user32.CallNextHookEx(None, ncode, wparam, lparam))

        self._mouse_hook_proc_keepalive = HOOKPROC(_hook_cb)
        hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_hook_proc_keepalive, None, 0)
        if hook:
            self._mouse_hook = int(hook)
        else:
            logger.warning(
                "SetWindowsHookExW(WH_MOUSE_LL) failed (err=%s); cursor glow falls back to timer polling",
                ctypes.get_last_error(),
            )

    def _uninstall_mouse_hook(self) -> None:
        if self._mouse_hook:
            try:
                user32.UnhookWindowsHookEx(self._mouse_hook)
            except Exception:
                pass
            self._mouse_hook = None
            self._mouse_hook_proc_keepalive = None

    def _on_glow_shown(self) -> None:
        """Glow became visible: hide the OS cursor and sharpen timer resolution."""
        if self._cursor_surface is None:
            return
        if self._cursor_hide and not self._cursor_hidden:
            if _mag_hide_system_cursor():
                self._cursor_hidden = True
        if not self._timer_period_held:
            if _acquire_timer_resolution():
                self._timer_period_held = True

    def _on_glow_hidden(self) -> None:
        """Restore OS cursor + timer resolution; balances _on_glow_shown (idempotent)."""
        if self._cursor_hidden:
            _mag_show_system_cursor()
            self._cursor_hidden = False
        if self._timer_period_held:
            _release_timer_resolution()
            self._timer_period_held = False

    def _repaint_border(self, dim: bool, alpha: int) -> None:
        """Re-render border bitmaps (bright/dim gradient, Esc banner always full
        strength) and repaint at the given alpha. Overlay thread only."""
        max_alpha = _DIM_MAX_ALPHA if dim else 210
        for s in self._surfaces:
            bgra = build_border_bgra(s.width, s.height, max_alpha=max_alpha, show_esc_banner=True)
            ctypes.memmove(s.bits, bgra, len(bgra))
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(alpha))), AC_SRC_ALPHA)
            src_pt = wintypes.POINT(0, 0)
            dst_pt = wintypes.POINT(s.x, s.y)
            size = wintypes.SIZE(s.width, s.height)
            user32.UpdateLayeredWindow(
                s.hwnd, None, ctypes.byref(dst_pt), ctypes.byref(size),
                s.mem_dc, ctypes.byref(src_pt), 0, ctypes.byref(blend), ULW_ALPHA,
            )
        self._border_dim = dim
        self._alpha = max(0, min(255, int(alpha)))

    def _enter_dim_mode(self) -> None:
        """Idle with annotations on screen: keep a dim glow + Esc banner visible,
        hide the fake cursor and restore the real OS cursor so the user can
        interact normally while reading. Overlay thread only."""
        if not self._surfaces:
            return
        if self._ctrl_hwnd:
            user32.KillTimer(self._ctrl_hwnd, TIMER_ANIM)
            user32.KillTimer(self._ctrl_hwnd, TIMER_IDLE)
            user32.KillTimer(self._ctrl_hwnd, TIMER_CURSOR)
        self._animating = False
        if self._cursor_surface is not None:
            user32.ShowWindow(self._cursor_surface.hwnd, SW_HIDE)
        self._repaint_border(dim=True, alpha=255)
        for s in self._surfaces:
            user32.ShowWindow(s.hwnd, SW_SHOWNOACTIVATE)
        self._visible = True
        # Real cursor back + timer resolution released while the user reads.
        self._on_glow_hidden()

    def _exit_dim_to_active(self) -> None:
        """Activity resumed while dim: restore the bright glow and cursor tracking."""
        if not self._border_dim:
            return
        self._repaint_border(dim=False, alpha=255)
        if self._cursor_surface is not None:
            user32.ShowWindow(self._cursor_surface.hwnd, SW_SHOWNOACTIVATE)
            if self._ctrl_hwnd:
                user32.SetTimer(self._ctrl_hwnd, TIMER_CURSOR, _FRAME_MS, None)
        self._visible = True
        self._on_glow_shown()

    def _reset_border_bright(self) -> None:
        """While hidden, restore bright bitmaps so the next fade-in is bright."""
        was_dim = self._border_dim
        # Flip the flag before the expensive repaint (~80ms of PIL work) so
        # observers never see _visible=False with _border_dim still True.
        self._border_dim = False
        if was_dim and self._surfaces:
            self._repaint_border(dim=False, alpha=0)

    def _destroy_surfaces(self, surfaces: list[_MonitorSurface]) -> None:
        for s in surfaces:
            _active_controllers.pop(s.hwnd, None)
            try:
                user32.KillTimer(s.hwnd, TIMER_ANIM)
                user32.KillTimer(s.hwnd, TIMER_IDLE)
                user32.KillTimer(s.hwnd, TIMER_CURSOR)
            except Exception:
                pass
            if s.mem_dc and s.old_bmp:
                gdi32.SelectObject(s.mem_dc, s.old_bmp)
            if s.hbmp:
                gdi32.DeleteObject(s.hbmp)
            if s.mem_dc:
                gdi32.DeleteDC(s.mem_dc)
            if s.hwnd:
                user32.DestroyWindow(s.hwnd)

    def _move_cursor_surface(self, px: int, py: int) -> None:
        """Cheap position-only move of the glow window (overlay thread only)."""
        surf = self._cursor_surface
        if surf is None:
            return
        nx = px - surf.width // 2
        ny = py - surf.height // 2
        if nx == surf.x and ny == surf.y:
            return
        surf.x, surf.y = nx, ny
        user32.SetWindowPos(
            surf.hwnd, HWND_TOPMOST, nx, ny, 0, 0,
            SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOZORDER,
        )

    def _update_cursor_surface(self, alpha: int, *, force: bool = False) -> None:
        """Fallback poller (timer): move if the cursor moved; repaint only on alpha change."""
        surf = self._cursor_surface
        if surf is None:
            return
        pt = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        alpha = max(0, min(255, int(alpha)))
        self._move_cursor_surface(int(pt.x), int(pt.y))
        if not force and alpha == self._last_cursor_alpha:
            return
        self._last_cursor_alpha = alpha
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, alpha, AC_SRC_ALPHA)
        src_pt = wintypes.POINT(0, 0)
        dst_pt = wintypes.POINT(surf.x, surf.y)
        size = wintypes.SIZE(surf.width, surf.height)
        user32.UpdateLayeredWindow(
            surf.hwnd,
            None,
            ctypes.byref(dst_pt),
            ctypes.byref(size),
            surf.mem_dc,
            ctypes.byref(src_pt),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )

    def _apply_alpha(self, alpha: int) -> None:
        alpha = max(0, min(255, int(alpha)))
        self._alpha = alpha
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, alpha, AC_SRC_ALPHA)
        src_pt = wintypes.POINT(0, 0)
        for s in self._surfaces:
            dst_pt = wintypes.POINT(s.x, s.y)
            size = wintypes.SIZE(s.width, s.height)
            ok = user32.UpdateLayeredWindow(
                s.hwnd,
                None,
                ctypes.byref(dst_pt),
                ctypes.byref(size),
                s.mem_dc,
                ctypes.byref(src_pt),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
            if not ok:
                logger.warning(
                    "UpdateLayeredWindow failed for hwnd=%s (err=%s)",
                    s.hwnd,
                    ctypes.get_last_error(),
                )
        self._update_cursor_surface(alpha, force=True)

    def _start_fade(self, target_alpha: int, duration_ms: int) -> None:
        if not self._ctrl_hwnd:
            return
        if target_alpha > 0 and not self._visible:
            self._apply_alpha(0)
            for s in self._surfaces:
                user32.ShowWindow(s.hwnd, SW_SHOWNOACTIVATE)
            if self._cursor_surface is not None:
                user32.ShowWindow(self._cursor_surface.hwnd, SW_SHOWNOACTIVATE)
                user32.SetTimer(self._ctrl_hwnd, TIMER_CURSOR, _FRAME_MS, None)
            self._visible = True
            self._on_glow_shown()
        self._target_alpha = target_alpha
        self._fade_start_alpha = self._alpha
        self._fade_start_time = time.monotonic()
        self._fade_duration_s = max(0.01, duration_ms / 1000.0)
        if self._alpha == target_alpha:
            if target_alpha == 0 and self._visible:
                user32.KillTimer(self._ctrl_hwnd, TIMER_CURSOR)
                for s in self._surfaces:
                    user32.ShowWindow(s.hwnd, SW_HIDE)
                if self._cursor_surface is not None:
                    user32.ShowWindow(self._cursor_surface.hwnd, SW_HIDE)
                self._visible = False
                self._on_glow_hidden()
                self._reset_border_bright()
            self._animating = False
            user32.KillTimer(self._ctrl_hwnd, TIMER_ANIM)
            return
        self._animating = True
        user32.SetTimer(self._ctrl_hwnd, TIMER_ANIM, _FRAME_MS, None)

    def _handle_sync(self) -> None:
        if not self._ctrl_hwnd:
            return
        with self._lock:
            active = self._active_count
        if active > 0:
            user32.KillTimer(self._ctrl_hwnd, TIMER_IDLE)
            if self._border_dim:
                self._exit_dim_to_active()
            else:
                self._start_fade(255, _FADE_IN_MS)
        else:
            delay_ms = max(50, round(self.idle_timeout_s * 1000))
            user32.SetTimer(self._ctrl_hwnd, TIMER_IDLE, delay_ms, None)

    def _handle_anim_tick(self) -> None:
        if not self._ctrl_hwnd or not self._animating:
            return
        elapsed = time.monotonic() - self._fade_start_time
        t = min(1.0, elapsed / self._fade_duration_s)
        cur = round(self._fade_start_alpha + (self._target_alpha - self._fade_start_alpha) * t)
        self._apply_alpha(cur)
        if t >= 1.0:
            self._animating = False
            user32.KillTimer(self._ctrl_hwnd, TIMER_ANIM)
            if self._target_alpha == 0 and self._visible:
                user32.KillTimer(self._ctrl_hwnd, TIMER_CURSOR)
                for s in self._surfaces:
                    user32.ShowWindow(s.hwnd, SW_HIDE)
                if self._cursor_surface is not None:
                    user32.ShowWindow(self._cursor_surface.hwnd, SW_HIDE)
                self._visible = False
                self._on_glow_hidden()
                self._reset_border_bright()

    def _hide_now(self) -> None:
        if self._ctrl_hwnd:
            try:
                user32.KillTimer(self._ctrl_hwnd, TIMER_ANIM)
                user32.KillTimer(self._ctrl_hwnd, TIMER_IDLE)
                user32.KillTimer(self._ctrl_hwnd, TIMER_CURSOR)
            except Exception:
                pass
        self._animating = False
        if self._surfaces or self._cursor_surface is not None:
            self._apply_alpha(0)
            for s in self._surfaces:
                user32.ShowWindow(s.hwnd, SW_HIDE)
            if self._cursor_surface is not None:
                user32.ShowWindow(self._cursor_surface.hwnd, SW_HIDE)
        self._visible = False
        self._on_glow_hidden()
        # Escape terminates the whole session: wipe annotations too. Clear all
        # state flags before the expensive bright-bitmap repaint in
        # _reset_border_bright so observers never see a half-updated state.
        with self._lock:
            self._annotations.clear()
        self._hide_annot_surfaces()
        self._reset_border_bright()

    def _ensure_annot_surfaces(self) -> list[_MonitorSurface]:
        """Create per-monitor annotation surfaces lazily (overlay thread only)."""
        if self._annot_surfaces:
            return self._annot_surfaces
        ensure_dpi_awareness()
        _ensure_class_registered()
        screen_dc = user32.GetDC(None)
        if not screen_dc:
            raise OSError(ctypes.get_last_error(), "GetDC(NULL) failed")
        try:
            for x, y, width, height in _get_monitor_rects():
                blank = bytes(width * height * 4)  # fully transparent premultiplied BGRA
                self._annot_surfaces.append(
                    self._create_layered_surface(
                        screen_dc, x, y, width, height, blank,
                        capture_excluded=not self._annot_in_capture,
                    )
                )
        except Exception:
            self._destroy_surfaces(self._annot_surfaces)
            self._annot_surfaces = []
            raise
        finally:
            user32.ReleaseDC(None, screen_dc)
        return self._annot_surfaces

    def _update_surface_bitmap(self, surf: _MonitorSurface, bgra: bytes) -> None:
        """Replace a layered surface's pixels and repaint at full alpha (overlay thread only)."""
        expected = surf.width * surf.height * 4
        if len(bgra) != expected or not surf.bits:
            raise ValueError(f"Bitmap size mismatch for hwnd={surf.hwnd}")
        ctypes.memmove(surf.bits, bgra, expected)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        src_pt = wintypes.POINT(0, 0)
        dst_pt = wintypes.POINT(surf.x, surf.y)
        size = wintypes.SIZE(surf.width, surf.height)
        if not user32.UpdateLayeredWindow(
            surf.hwnd,
            None,
            ctypes.byref(dst_pt),
            ctypes.byref(size),
            surf.mem_dc,
            ctypes.byref(src_pt),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        ):
            logger.warning(
                "UpdateLayeredWindow failed for hwnd=%s (err=%s)",
                surf.hwnd,
                ctypes.get_last_error(),
            )

    def _hide_annot_surfaces(self) -> None:
        for s in self._annot_surfaces:
            user32.ShowWindow(s.hwnd, SW_HIDE)
        self._annot_visible = False

    def _handle_annot_sync(self) -> None:
        """Repaint annotation surfaces from the current list (overlay thread only)."""
        with self._lock:
            annots = [dict(a) for a in self._annotations]
            active = self._active_count
        if not annots:
            self._hide_annot_surfaces()
            if self._border_dim and active == 0:
                # Last annotation cleared while dim: fade the dim glow out.
                self._start_fade(0, _FADE_OUT_MS)
            return
        try:
            for s in self._ensure_annot_surfaces():
                rgba = render_annotations_rgba(s.width, s.height, s.x, s.y, annots)
                self._update_surface_bitmap(s, _premultiply_rgba_to_bgra(rgba))
                user32.ShowWindow(s.hwnd, SW_SHOWNOACTIVATE)
            self._annot_visible = True
        except Exception as exc:
            logger.warning("Failed to render annotations: %s", exc)
            return
        if active == 0:
            if not self._visible:
                # Border was hidden: bring up the dim glow + Esc banner with the annotations.
                self._enter_dim_mode()
            elif self._animating and self._target_alpha == 0:
                # A fade-out was in progress: cancel it and settle into dim mode.
                self._enter_dim_mode()

    def _cleanup_all_surfaces(self) -> None:
        self._on_glow_hidden()
        self._border_dim = False
        to_destroy = list(self._surfaces)
        if self._cursor_surface is not None:
            to_destroy.append(self._cursor_surface)
        to_destroy.extend(self._annot_surfaces)
        self._surfaces = []
        self._cursor_surface = None
        self._annot_surfaces = []
        self._annot_visible = False
        if to_destroy:
            self._destroy_surfaces(to_destroy)

    def _handle_message(self, hwnd: int, msg: int, wparam: int, _lparam: int) -> int | None:
        if msg == WM_OVERLAY_SYNC:
            self._handle_sync()
            return 0
        if msg == WM_OVERLAY_HIDE_NOW:
            self._hide_now()
            return 0
        if msg == WM_OVERLAY_ANNOT_SYNC:
            self._handle_annot_sync()
            return 0
        if msg == WM_TIMER:
            if wparam == TIMER_ANIM:
                self._handle_anim_tick()
                return 0
            if wparam == TIMER_CURSOR:
                self._update_cursor_surface(self._alpha)
                return 0
            if wparam == TIMER_IDLE:
                user32.KillTimer(hwnd, TIMER_IDLE)
                with self._lock:
                    active = self._active_count
                if active == 0:
                    if self._annot_visible:
                        # Annotations remain on screen: dim the glow instead of hiding it.
                        self._enter_dim_mode()
                    else:
                        self._start_fade(0, _FADE_OUT_MS)
                return 0
        if msg in (WM_OVERLAY_QUIT, WM_CLOSE):
            self._uninstall_kb_hook()
            self._uninstall_mouse_hook()
            ctrl_hwnd = self._ctrl_hwnd
            self._cleanup_all_surfaces()
            if ctrl_hwnd and ctrl_hwnd in _active_controllers:
                _active_controllers.pop(ctrl_hwnd, None)
                user32.DestroyWindow(ctrl_hwnd)
            self._ctrl_hwnd = None
            self._visible = False
            user32.PostQuitMessage(0)
            return 0
        if msg == WM_DESTROY:
            return 0
        return None

    def _run_loop(self) -> None:
        try:
            if self.enabled:
                self._surfaces = self._create_surfaces()
                self._cursor_surface = self._create_cursor_surface()
                if self._surfaces:
                    self._ctrl_hwnd = self._surfaces[0].hwnd
            if self._ctrl_hwnd is None:
                # Hidden message-only target for the hook/annotations when no border surfaces exist.
                self._ctrl_hwnd = self._create_hidden_ctrl_window()
            self._install_kb_hook()
            self._install_mouse_hook()
        except Exception as exc:
            logger.warning("Failed to initialize overlay/hook windows: %s", exc)
            self._ready.set()
            return

        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        # Safety cleanup if loop exited unexpectedly
        self._uninstall_kb_hook()
        self._uninstall_mouse_hook()
        self._on_glow_hidden()
        if self._surfaces or self._cursor_surface is not None or self._annot_surfaces:
            self._cleanup_all_surfaces()
        elif self._ctrl_hwnd and self._ctrl_hwnd in _active_controllers:
            _active_controllers.pop(self._ctrl_hwnd, None)
            user32.DestroyWindow(self._ctrl_hwnd)
        self._ctrl_hwnd = None
        self._visible = False
