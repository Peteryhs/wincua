"""Live background-mode preview window backed by a DWM thumbnail."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
from collections.abc import Callable
from dataclasses import dataclass

from .model import Monitor, RectF

logger = logging.getLogger("wincua.wake.porthole")

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

# Window styles
WS_POPUP = 0x80000000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_CLIPCHILDREN = 0x02000000
BS_OWNERDRAW = 0x0000000B
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_LAYERED = 0x00080000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
LWA_ALPHA = 0x02
WDA_EXCLUDEFROMCAPTURE = 0x00000011

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
HWND_TOPMOST = wintypes.HWND(-1)

# Messages
WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_MOUSEACTIVATE = 0x0021
WM_DRAWITEM = 0x002B
WM_GETMINMAXINFO = 0x0024
WM_COMMAND = 0x0111
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_MOUSELEAVE = 0x02A3
WM_CAPTURECHANGED = 0x0215
WM_SETCURSOR = 0x0020
WM_SETFONT = 0x0030

MA_NOACTIVATE = 3
TME_LEAVE = 0x00000002
BN_CLICKED = 0
ODS_SELECTED = 0x0001
ODS_FOCUS = 0x0010

# GDI / Text
DT_LEFT = 0x0000
DT_CENTER = 0x0001
DT_RIGHT = 0x0002
DT_VCENTER = 0x0004
DT_SINGLELINE = 0x0020
DT_END_ELLIPSIS = 0x8000
DT_NOPREFIX = 0x0800
TRANSPARENT = 1
CLEARTYPE_QUALITY = 5
FW_NORMAL = 400
FW_SEMIBOLD = 600
DEFAULT_CHARSET = 1
PS_SOLID = 0
NULL_PEN = 8
IDC_ARROW = 32512
IDC_SIZEALL = 32646
IDC_HAND = 32649

# DWM
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
DWM_TNP_RECTDESTINATION = 0x00000001
DWM_TNP_RECTSOURCE = 0x00000002
DWM_TNP_OPACITY = 0x00000004
DWM_TNP_VISIBLE = 0x00000008
DWM_TNP_SOURCECLIENTAREAONLY = 0x00000010

# Layout units (1u = 1px at 100% scaling)
_PANEL_WIDTH_U = 320.0
_MARGIN_U = 16.0
_PAD_X_U = 12.0
_PAD_TOP_U = 10.0
_PAD_BOTTOM_U = 10.0
_GAP_U = 8.0
_MAX_VIEW_H_U = 240.0
_MIN_VIEW_H_U = 96.0
_DEFAULT_VIEW_H_U = 180.0
_TEXT_H_U = 20.0
_BTN_H_U = 32.0
_BTN_MIN_W_U = 72.0
_CORNER_RADIUS_U = 10.0

_FADE_IN_S = 0.180
_FADE_OUT_S = 0.140
_SLIDE_U = 12.0
_BTN_ID_STOP = 1001
_CLASS_NAME = "WinCUAWakePorthole"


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


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class DRAWITEMSTRUCT(ctypes.Structure):
    _fields_ = [
        ("CtlType", wintypes.UINT),
        ("CtlID", wintypes.UINT),
        ("itemID", wintypes.UINT),
        ("itemAction", wintypes.UINT),
        ("itemState", wintypes.UINT),
        ("hwndItem", wintypes.HWND),
        ("hDC", wintypes.HDC),
        ("rcItem", wintypes.RECT),
        ("itemData", ctypes.c_size_t),
    ]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


class DWM_THUMBNAIL_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ("dwFlags", wintypes.DWORD),
        ("rcDestination", wintypes.RECT),
        ("rcSource", wintypes.RECT),
        ("opacity", ctypes.c_ubyte),
        ("fVisible", wintypes.BOOL),
        ("fSourceClientAreaOnly", wintypes.BOOL),
    ]


# Explicit 64-bit safe ctypes signatures
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.CallWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
user32.InvalidateRect.restype = wintypes.BOOL
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.UpdateWindow.restype = wintypes.BOOL
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.EndPaint.restype = wintypes.BOOL
user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
user32.FillRect.restype = ctypes.c_int
user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
user32.DrawTextW.restype = ctypes.c_int
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetCapture.argtypes = [wintypes.HWND]
user32.SetCapture.restype = wintypes.HWND
user32.ReleaseCapture.argtypes = []
user32.ReleaseCapture.restype = wintypes.BOOL
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.SetCursor.argtypes = [wintypes.HANDLE]
user32.SetCursor.restype = wintypes.HANDLE
user32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
user32.TrackMouseEvent.restype = wintypes.BOOL
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
user32.SetWindowTextW.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long

gdi32.CreateFontW.argtypes = [
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.LPCWSTR,
]
gdi32.CreateFontW.restype = wintypes.HFONT
gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
gdi32.CreatePen.restype = wintypes.HPEN
gdi32.GetStockObject.argtypes = [ctypes.c_int]
gdi32.GetStockObject.restype = wintypes.HGDIOBJ
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.SetBkMode.restype = ctypes.c_int
gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.SetTextColor.restype = wintypes.COLORREF
gdi32.RoundRect.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
]
gdi32.RoundRect.restype = wintypes.BOOL
gdi32.MoveToEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.POINTER(wintypes.POINT)]
gdi32.MoveToEx.restype = wintypes.BOOL
gdi32.LineTo.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.LineTo.restype = wintypes.BOOL
gdi32.SetDCBrushColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.SetDCBrushColor.restype = wintypes.COLORREF
gdi32.SetDCPenColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.SetDCPenColor.restype = wintypes.COLORREF

dwmapi.DwmRegisterThumbnail.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p)]
dwmapi.DwmRegisterThumbnail.restype = ctypes.c_long
dwmapi.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
dwmapi.DwmUnregisterThumbnail.restype = ctypes.c_long
dwmapi.DwmUpdateThumbnailProperties.argtypes = [ctypes.c_void_p, ctypes.POINTER(DWM_THUMBNAIL_PROPERTIES)]
dwmapi.DwmUpdateThumbnailProperties.restype = ctypes.c_long
dwmapi.DwmQueryThumbnailSourceSize.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.SIZE)]
dwmapi.DwmQueryThumbnailSourceSize.restype = ctypes.c_long
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

GWLP_WNDPROC = -4


def _rgb(r: int, g: int, b: int) -> int:
    return (b << 16) | (g << 8) | r


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


@dataclass(frozen=True, slots=True)
class Theme:
    bg: tuple[int, int, int]
    well_bg: tuple[int, int, int]
    border: tuple[int, int, int]
    text: tuple[int, int, int]
    muted: tuple[int, int, int]
    btn_bg: tuple[int, int, int]
    btn_hover: tuple[int, int, int]
    btn_pressed: tuple[int, int, int]
    btn_border: tuple[int, int, int]
    btn_text: tuple[int, int, int]
    accent: tuple[int, int, int]


DARK_THEME = Theme(
    bg=(27, 27, 29),
    well_bg=(16, 16, 18),
    border=(52, 52, 55),
    text=(246, 246, 247),
    muted=(167, 167, 173),
    btn_bg=(48, 48, 54),
    btn_hover=(68, 68, 76),
    btn_pressed=(11, 136, 83),
    btn_border=(48, 48, 54),
    btn_text=(255, 255, 255),
    accent=(11, 136, 83),
)

LIGHT_THEME = Theme(
    bg=(254, 254, 255),
    well_bg=(232, 232, 236),
    border=(222, 222, 226),
    text=(27, 27, 29),
    muted=(102, 102, 108),
    btn_bg=(232, 232, 236),
    btn_hover=(214, 214, 222),
    btn_pressed=(9, 112, 68),
    btn_border=(232, 232, 236),
    btn_text=(24, 24, 28),
    accent=(11, 136, 83),
)


def work_area_for(monitors: list[Monitor], x: float | None = None, y: float | None = None) -> tuple[int, int, int, int]:
    """Pick the work area containing (x, y), or the primary/first monitor's work area."""
    if not monitors:
        return (0, 0, 1920, 1040)
    chosen = monitors[0]
    if x is not None and y is not None:
        for m in monitors:
            if m.x <= x < m.x + m.width and m.y <= y < m.y + m.height:
                chosen = m
                break
    else:
        for m in monitors:
            if m.x == 0 and m.y == 0:
                chosen = m
                break
    if chosen.work is not None:
        return chosen.work
    return (chosen.x, chosen.y, chosen.width, chosen.height)


def clamp_to_work_areas(
    x: int, y: int, width: int, height: int, monitors: list[Monitor]
) -> tuple[int, int]:
    """Clamp a window top-left so it stays completely inside the nearest monitor work area."""
    if not monitors:
        return (x, y)
    cx = x + width * 0.5
    cy = y + height * 0.5
    best = monitors[0]
    best_dist = float("inf")
    for m in monitors:
        wx, wy, ww, wh = m.work if m.work is not None else (m.x, m.y, m.width, m.height)
        dx = max(wx - cx, 0.0, cx - (wx + ww))
        dy = max(wy - cy, 0.0, cy - (wy + wh))
        d = dx * dx + dy * dy
        if d < best_dist:
            best_dist = d
            best = m
    wx, wy, ww, wh = best.work if best.work is not None else (best.x, best.y, best.width, best.height)
    max_x = wx + max(0, ww - width)
    max_y = wy + max(0, wh - height)
    nx = max(wx, min(int(x), max_x))
    ny = max(wy, min(int(y), max_y))
    return (nx, ny)


def compute_thumbnail_mapping(
    outer_rect: tuple[int, int, int, int],
    visible_rect: tuple[int, int, int, int],
    thumb_source_size: tuple[int, int],
    dest_rect: tuple[int, int, int, int],
) -> tuple[tuple[int, int, int, int], RectF, RectF]:
    """Compute DWM rcSource, screen-space view rect, and visible window source rect.

    DWM thumbnails source from the full outer window rect (including invisible resize borders),
    while Wake coordinates use the visible DWM extended frame bounds. We crop rcSource to the
    visible portion and letterbox/aspect-fit inside dest_rect so view matches source 1:1.
    """
    ox, oy, ow, oh = outer_rect
    vx, vy, vw, vh = visible_rect
    tw, th = thumb_source_size
    dx, dy, dw, dh = dest_rect
    if tw <= 0 or th <= 0 or ow <= 0 or oh <= 0 or vw <= 0 or vh <= 0 or dw <= 0 or dh <= 0:
        return (0, 0, max(1, tw), max(1, th)), (float(dx), float(dy), float(max(1, dw)), float(max(1, dh))), (float(vx), float(vy), float(max(1, vw)), float(max(1, vh)))

    sx_scale = tw / ow
    sy_scale = th / oh
    src_l = max(0, min(tw, round((vx - ox) * sx_scale)))
    src_t = max(0, min(th, round((vy - oy) * sy_scale)))
    src_r = max(src_l + 1, min(tw, round((vx + vw - ox) * sx_scale)))
    src_b = max(src_t + 1, min(th, round((vy + vh - oy) * sy_scale)))

    # Map the cropped source rect back to screen coordinates in case clamping clipped it.
    vis_l = ox + src_l / sx_scale
    vis_t = oy + src_t / sy_scale
    vis_w = (src_r - src_l) / sx_scale
    vis_h = (src_b - src_t) / sy_scale

    crop_w = max(1, src_r - src_l)
    crop_h = max(1, src_b - src_t)
    scale = min(dw / crop_w, dh / crop_h)
    fit_w = max(1.0, crop_w * scale)
    fit_h = max(1.0, crop_h * scale)
    fit_x = dx + (dw - fit_w) * 0.5
    fit_y = dy + (dh - fit_h) * 0.5
    return (
        (src_l, src_t, src_r, src_b),
        (fit_x, fit_y, fit_w, fit_h),
        (vis_l, vis_t, vis_w, vis_h),
    )


def compute_panel_layout(
    scale: float,
    source_size: tuple[int, int] | None,
) -> tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Return (panel_w, panel_h, view_rect, text_rect, btn_rect) in client pixels."""
    s = max(0.5, float(scale))
    pad_x = max(8, round(_PAD_X_U * s))
    pad_top = max(8, round(_PAD_TOP_U * s))
    pad_bot = max(8, round(_PAD_BOTTOM_U * s))
    gap = max(6, round(_GAP_U * s))
    panel_w = max(240, round(_PANEL_WIDTH_U * s))
    inner_w = panel_w - 2 * pad_x

    if source_size and source_size[0] > 0 and source_size[1] > 0:
        sw, sh = source_size
        raw_h = inner_w * (sh / sw)
        view_h = round(max(_MIN_VIEW_H_U * s, min(_MAX_VIEW_H_U * s, raw_h)))
    else:
        view_h = round(_DEFAULT_VIEW_H_U * s)

    btn_h = max(32, round(_BTN_H_U * s))
    btn_w = max(round(_BTN_MIN_W_U * s), 64)
    # Reserve enough vertical room for line 1 (action) + line 2 (shortcut) without clipping.
    text_h = max(round(36 * s), btn_h)
    row_y = pad_top + view_h + gap
    panel_h = row_y + text_h + pad_bot

    view_rect = (pad_x, pad_top, pad_x + inner_w, pad_top + view_h)
    btn_x0 = panel_w - pad_x - btn_w
    btn_y0 = row_y + (text_h - btn_h) // 2
    btn_rect = (btn_x0, btn_y0, btn_x0 + btn_w, btn_y0 + btn_h)
    text_rect = (pad_x, row_y, btn_x0 - gap, row_y + text_h)
    return panel_w, panel_h, view_rect, text_rect, btn_rect


def _ease_out_cubic(t: float) -> float:
    u = 1.0 - max(0.0, min(1.0, t))
    return 1.0 - u * u * u


_class_registered = False
_wndproc_keepalive: WNDPROC | None = None
_btn_wndproc_keepalive: WNDPROC | None = None
_orig_btn_wndproc: int | None = None
_instances: dict[int, Porthole] = {}
_btn_owners: dict[int, Porthole] = {}


def _porthole_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    ph = _instances.get(int(hwnd))
    if ph is not None:
        res = ph._handle_message(msg, wparam, lparam)
        if res is not None:
            return res
    return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _btn_subclass_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    ph = _btn_owners.get(int(hwnd))
    if ph is not None:
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_MOUSEMOVE:
            if not ph._btn_hover:
                ph._btn_hover = True
                tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0)
                user32.TrackMouseEvent(ctypes.byref(tme))
                user32.InvalidateRect(hwnd, None, False)
        elif msg == WM_MOUSELEAVE:
            if ph._btn_hover:
                ph._btn_hover = False
                user32.InvalidateRect(hwnd, None, False)
        # The stock button takes keyboard focus on mouse down, which could pull it away from
        # the window the user is typing in, so the click is handled here instead.
        elif msg in (WM_LBUTTONDOWN, WM_LBUTTONDBLCLK):
            ph._btn_pressed = True
            user32.SetCapture(hwnd)
            user32.InvalidateRect(hwnd, None, False)
            return 0
        elif msg == WM_LBUTTONUP:
            pressed, ph._btn_pressed = ph._btn_pressed, False
            user32.ReleaseCapture()
            user32.InvalidateRect(hwnd, None, False)
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            x = ctypes.c_short(lparam & 0xFFFF).value
            y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            if pressed and 0 <= x < rc.right and 0 <= y < rc.bottom and ph._on_stop is not None:
                ph._on_stop()
            return 0
        elif msg == WM_CAPTURECHANGED:
            if ph._btn_pressed:
                ph._btn_pressed = False
                user32.InvalidateRect(hwnd, None, False)
        elif msg == WM_SETCURSOR:
            cur = user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND))
            if cur:
                user32.SetCursor(cur)
            return 1
    if _orig_btn_wndproc:
        return int(user32.CallWindowProcW(_orig_btn_wndproc, hwnd, msg, wparam, lparam))
    return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _ensure_class_registered() -> None:
    global _class_registered, _wndproc_keepalive
    if _class_registered:
        return
    _wndproc_keepalive = WNDPROC(_porthole_wndproc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = _wndproc_keepalive
    wc.hInstance = kernel32.GetModuleHandleW(None)
    wc.lpszClassName = _CLASS_NAME
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        err = ctypes.get_last_error()
        if err != 1410:
            raise OSError(err, "RegisterClassExW failed for WinCUAWakePorthole")
    _class_registered = True


def _get_window_rects(hwnd: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    outer = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(outer)):
        return None
    outer_t = (outer.left, outer.top, outer.right - outer.left, outer.bottom - outer.top)
    ext = wintypes.RECT()
    hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(ext), ctypes.sizeof(ext))
    if hr == 0 and ext.right > ext.left and ext.bottom > ext.top:
        vis_t = (ext.left, ext.top, ext.right - ext.left, ext.bottom - ext.top)
    else:
        vis_t = outer_t
    return outer_t, vis_t


class Porthole:
    """Floating non-activating live preview window for background mode."""

    def __init__(
        self,
        monitors: list[Monitor],
        *,
        on_stop: Callable[[], None] | None = None,
        dark: bool = True,
        reduced_motion: bool = False,
        hidden_from_capture: bool = True,
        enabled: bool = True,
    ) -> None:
        self._monitors = list(monitors)
        self._on_stop = on_stop
        self._dark = dark
        self._theme = DARK_THEME if dark else LIGHT_THEME
        self._reduced_motion = reduced_motion
        self._hidden_from_capture = hidden_from_capture
        self._enabled = enabled

        self._hwnd: int | None = None
        self._btn_hwnd: int | None = None
        self._thumb: int | None = None
        self._watch_hwnd: int | None = None
        self._active = False
        self._visible = False
        self._action_text = ""
        self._minimized = False
        self._last_source_size: tuple[int, int] | None = None

        self._scale = self._pick_scale(None)
        self._panel_w = 320
        self._panel_h = 240
        self._view_rect = (12, 10, 308, 190)
        self._text_rect = (12, 198, 224, 230)
        self._btn_rect = (232, 198, 308, 230)
        self._user_pos: tuple[int, int] | None = None
        self._base_x = 0
        self._base_y = 0
        self._last_mapping: tuple[RectF | None, RectF | None] = (None, None)
        self._mapping_dirty = True

        self._anim_phase = "hidden"  # hidden, fade_in, shown, fade_out
        self._anim_start = 0.0
        self._alpha = 0
        self._slide_offset = 0

        self._dragging = False
        self._drag_start_cursor = (0, 0)
        self._drag_start_pos = (0, 0)
        self._btn_hover = False
        self._btn_pressed = False

        self._font_main: int | None = None
        self._font_sub: int | None = None
        self._font_btn: int | None = None
        self._font_scale = 0.0

    @property
    def hwnd(self) -> int | None:
        return self._hwnd

    @property
    def btn_hwnd(self) -> int | None:
        return self._btn_hwnd

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def mapping(self) -> tuple[RectF | None, RectF | None]:
        return self._last_mapping

    def _pick_scale(self, pos: tuple[int, int] | None) -> float:
        if not self._monitors:
            return 1.0
        if pos is not None:
            px, py = pos
            for m in self._monitors:
                if m.x <= px < m.x + m.width and m.y <= py < m.y + m.height:
                    return max(1.0, float(m.scale))
        for m in self._monitors:
            if m.x == 0 and m.y == 0:
                return max(1.0, float(m.scale))
        return max(1.0, float(self._monitors[0].scale))

    def _ensure_fonts(self) -> None:
        if self._font_main and abs(self._font_scale - self._scale) < 0.01:
            return
        self._free_fonts()
        s = self._scale
        # Negative height specifies character em height in pixels.
        self._font_main = gdi32.CreateFontW(
            -max(11, round(13 * s)), 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
            0, 0, CLEARTYPE_QUALITY, 0, "Segoe UI Variable Text",
        )
        self._font_sub = gdi32.CreateFontW(
            -max(10, round(11 * s)), 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
            0, 0, CLEARTYPE_QUALITY, 0, "Segoe UI Variable Text",
        )
        self._font_btn = gdi32.CreateFontW(
            -max(11, round(12 * s)), 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET,
            0, 0, CLEARTYPE_QUALITY, 0, "Segoe UI Variable Text",
        )
        self._font_scale = s
        if self._btn_hwnd and self._font_btn:
            user32.SendMessageW(self._btn_hwnd, WM_SETFONT, self._font_btn, 1)

    def _free_fonts(self) -> None:
        for attr in ("_font_main", "_font_sub", "_font_btn"):
            h = getattr(self, attr)
            if h:
                gdi32.DeleteObject(h)
                setattr(self, attr, None)

    def _ensure_window(self) -> bool:
        global _btn_wndproc_keepalive, _orig_btn_wndproc
        if not self._enabled:
            return False
        if self._hwnd:
            return True
        _ensure_class_registered()
        hinst = kernel32.GetModuleHandleW(None)
        ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED
        style = WS_POPUP | WS_CLIPCHILDREN
        hwnd = user32.CreateWindowExW(
            ex_style, _CLASS_NAME, "Wake Preview", style,
            self._base_x, self._base_y, self._panel_w, self._panel_h,
            None, None, hinst, None,
        )
        if not hwnd:
            logger.warning("Failed to create porthole window (err=%s)", ctypes.get_last_error())
            return False
        self._hwnd = int(hwnd)
        _instances[self._hwnd] = self

        if self._hidden_from_capture:
            user32.SetWindowDisplayAffinity(self._hwnd, WDA_EXCLUDEFROMCAPTURE)

        # Windows 11 rounded corners via DWM; ignored cleanly on older builds.
        corner = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            self._hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner)
        )
        # Keep the outer frame border visible when DWM rounds the corners.
        # DWMWA_BORDER_COLOR = 34 (Windows 11)
        bcol = ctypes.c_uint32(_rgb(*self._theme.border))
        dwmapi.DwmSetWindowAttribute(self._hwnd, 34, ctypes.byref(bcol), ctypes.sizeof(bcol))
        user32.SetLayeredWindowAttributes(self._hwnd, 0, 0, LWA_ALPHA)

        btn_x0, btn_y0, btn_x1, btn_y1 = self._btn_rect
        btn = user32.CreateWindowExW(
            0, "BUTTON", "Stop",
            WS_CHILD | WS_VISIBLE | BS_OWNERDRAW,
            btn_x0, btn_y0, btn_x1 - btn_x0, btn_y1 - btn_y0,
            self._hwnd, wintypes.HMENU(_BTN_ID_STOP), hinst, None,
        )
        if btn:
            self._btn_hwnd = int(btn)
            _btn_owners[self._btn_hwnd] = self
            if _btn_wndproc_keepalive is None:
                _btn_wndproc_keepalive = WNDPROC(_btn_subclass_wndproc)
            prev = user32.SetWindowLongPtrW(
                self._btn_hwnd, GWLP_WNDPROC, ctypes.cast(_btn_wndproc_keepalive, ctypes.c_void_p).value or 0
            )
            if _orig_btn_wndproc is None and prev:
                _orig_btn_wndproc = int(prev)

        self._ensure_fonts()
        return True

    def _compute_anchor(self, panel_w: int, panel_h: int) -> tuple[int, int]:
        if self._user_pos is not None:
            ux, uy = self._user_pos
            return clamp_to_work_areas(ux, uy, panel_w, panel_h, self._monitors)
        wx, wy, ww, wh = work_area_for(self._monitors)
        margin = max(8, round(_MARGIN_U * self._scale))
        x = wx + ww - panel_w - margin
        y = wy + wh - panel_h - margin
        return clamp_to_work_areas(x, y, panel_w, panel_h, self._monitors)

    def _relayout(self, source_size: tuple[int, int] | None) -> None:
        self._scale = self._pick_scale(self._user_pos)
        self._ensure_fonts()
        panel_w, panel_h, view_rect, text_rect, btn_rect = compute_panel_layout(self._scale, source_size)
        changed = (panel_w, panel_h, view_rect, btn_rect) != (
            self._panel_w, self._panel_h, self._view_rect, self._btn_rect
        )
        self._panel_w = panel_w
        self._panel_h = panel_h
        self._view_rect = view_rect
        self._text_rect = text_rect
        self._btn_rect = btn_rect
        self._base_x, self._base_y = self._compute_anchor(panel_w, panel_h)
        if self._hwnd and changed:
            bx0, by0, bx1, by1 = btn_rect
            if self._btn_hwnd:
                user32.SetWindowPos(
                    self._btn_hwnd, None, bx0, by0, bx1 - bx0, by1 - by0,
                    SWP_NOZORDER | SWP_NOACTIVATE,
                )
            user32.SetWindowPos(
                self._hwnd, HWND_TOPMOST, self._base_x, self._base_y + self._slide_offset,
                panel_w, panel_h, SWP_NOACTIVATE,
            )
            user32.InvalidateRect(self._hwnd, None, False)
            self._mapping_dirty = True

    def _unregister_thumb(self) -> None:
        if self._thumb is not None:
            try:
                dwmapi.DwmUnregisterThumbnail(self._thumb)
            except Exception:
                pass
            self._thumb = None

    def _register_thumb(self, watch_hwnd: int) -> bool:
        self._unregister_thumb()
        if not self._hwnd or not watch_hwnd or not user32.IsWindow(watch_hwnd):
            return False
        thumb = ctypes.c_void_p()
        hr = dwmapi.DwmRegisterThumbnail(self._hwnd, watch_hwnd, ctypes.byref(thumb))
        if hr != 0 or not thumb.value:
            logger.debug("DwmRegisterThumbnail failed for hwnd=%s (hr=0x%x)", watch_hwnd, hr & 0xFFFFFFFF)
            return False
        self._thumb = int(thumb.value)
        return True

    def set_theme(self, dark: bool) -> None:
        if self._dark == dark:
            return
        self._dark = dark
        self._theme = DARK_THEME if dark else LIGHT_THEME
        if self._hwnd:
            bcol = ctypes.c_uint32(_rgb(*self._theme.border))
            dwmapi.DwmSetWindowAttribute(self._hwnd, 34, ctypes.byref(bcol), ctypes.sizeof(bcol))
            user32.InvalidateRect(self._hwnd, None, False)
        if self._btn_hwnd:
            user32.InvalidateRect(self._btn_hwnd, None, False)

    def set_reduced_motion(self, reduced: bool) -> None:
        self._reduced_motion = bool(reduced)

    def set_monitors(self, monitors: list[Monitor]) -> None:
        self._monitors = list(monitors)
        self._relayout(self._last_source_size)
        if self._hwnd and self._visible:
            user32.SetWindowPos(
                self._hwnd, HWND_TOPMOST, self._base_x, self._base_y + self._slide_offset,
                self._panel_w, self._panel_h, SWP_NOACTIVATE,
            )
            self._mapping_dirty = True

    def set_action_text(self, text: str) -> None:
        clean = (text or "").replace("\u2014", "-").replace("\u2013", "-")
        if clean == self._action_text:
            return
        self._action_text = clean
        if self._hwnd and self._visible:
            tr = wintypes.RECT(*self._text_rect)
            user32.InvalidateRect(self._hwnd, ctypes.byref(tr), False)

    def set_state(self, active: bool, watch_hwnd: int | None, now: float) -> None:
        """Update whether the porthole should be shown and which window it watches."""
        if not self._enabled:
            active = False
        valid_hwnd = int(watch_hwnd) if (watch_hwnd and user32.IsWindow(int(watch_hwnd))) else None
        should_show = bool(active and valid_hwnd)

        if valid_hwnd != self._watch_hwnd:
            self._watch_hwnd = valid_hwnd
            self._last_source_size = None
            if should_show and self._ensure_window():
                self._register_thumb(valid_hwnd)
            else:
                self._unregister_thumb()
            self._mapping_dirty = True

        if should_show and not self._active:
            if not self._ensure_window():
                return
            self._active = True
            self._relayout(self._last_source_size)
            self._sync_thumbnail()
            if self._reduced_motion:
                self._anim_phase = "shown"
                self._alpha = 255
                self._slide_offset = 0
            else:
                self._anim_phase = "fade_in"
                self._anim_start = now
                self._alpha = 0
                self._slide_offset = round(_SLIDE_U * self._scale)
            user32.SetLayeredWindowAttributes(self._hwnd, 0, self._alpha, LWA_ALPHA)
            user32.SetWindowPos(
                self._hwnd, HWND_TOPMOST, self._base_x, self._base_y + self._slide_offset,
                self._panel_w, self._panel_h, SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            self._visible = True
            user32.InvalidateRect(self._hwnd, None, False)
            self._mapping_dirty = True
        elif not should_show and self._active:
            self._active = False
            self._last_mapping = (None, None)
            self._mapping_dirty = True
            if self._hwnd and self._visible:
                if self._reduced_motion:
                    self._finish_hide()
                else:
                    self._anim_phase = "fade_out"
                    self._anim_start = now
            else:
                self._finish_hide()

    def _finish_hide(self) -> None:
        self._anim_phase = "hidden"
        self._alpha = 0
        self._slide_offset = 0
        self._visible = False
        self._last_mapping = (None, None)
        self._unregister_thumb()
        if self._hwnd:
            user32.ShowWindow(self._hwnd, SW_HIDE)

    def tick(self, now: float) -> tuple[bool, float | None]:
        """Advance animations and refresh thumbnail mapping.

        Returns (mapping_changed, next_wake_seconds).
        """
        mapping_changed = False
        next_wake: float | None = None

        if self._active and self._watch_hwnd and not user32.IsWindow(self._watch_hwnd):
            self.set_state(False, None, now)
            return True, None

        if self._anim_phase == "fade_in":
            t = (now - self._anim_start) / _FADE_IN_S
            if t >= 1.0:
                self._anim_phase = "shown"
                self._alpha = 255
                self._slide_offset = 0
            else:
                e = _ease_out_cubic(t)
                self._alpha = max(0, min(255, round(255 * e)))
                self._slide_offset = round(_SLIDE_U * self._scale * (1.0 - e))
                next_wake = 0.0
            if self._hwnd:
                user32.SetLayeredWindowAttributes(self._hwnd, 0, self._alpha, LWA_ALPHA)
                user32.SetWindowPos(
                    self._hwnd, HWND_TOPMOST, self._base_x, self._base_y + self._slide_offset,
                    0, 0, SWP_NOSIZE | SWP_NOACTIVATE,
                )
            self._mapping_dirty = True
        elif self._anim_phase == "fade_out":
            t = (now - self._anim_start) / _FADE_OUT_S
            if t >= 1.0:
                self._finish_hide()
                return True, None
            e = _ease_out_cubic(t)
            self._alpha = max(0, min(255, round(255 * (1.0 - e))))
            if self._hwnd:
                user32.SetLayeredWindowAttributes(self._hwnd, 0, self._alpha, LWA_ALPHA)
            next_wake = 0.0

        if self._visible and self._active and self._watch_hwnd:
            if self._sync_thumbnail():
                mapping_changed = True
            if next_wake is None:
                # Lightly watch source window movement/minimize while porthole is open.
                next_wake = 0.1
        elif self._mapping_dirty:
            mapping_changed = True
            self._mapping_dirty = False

        return mapping_changed, next_wake

    def _sync_thumbnail(self) -> bool:
        if not self._hwnd or not self._watch_hwnd or not user32.IsWindow(self._watch_hwnd):
            return False
        minimized = bool(user32.IsIconic(self._watch_hwnd))
        if minimized != self._minimized:
            self._minimized = minimized
            vr = wintypes.RECT(*self._view_rect)
            user32.InvalidateRect(self._hwnd, ctypes.byref(vr), False)

        if minimized:
            if self._thumb is not None:
                props = DWM_THUMBNAIL_PROPERTIES()
                props.dwFlags = DWM_TNP_VISIBLE
                props.fVisible = False
                dwmapi.DwmUpdateThumbnailProperties(self._thumb, ctypes.byref(props))
            new_map: tuple[RectF | None, RectF | None] = (None, None)
            if new_map != self._last_mapping:
                self._last_mapping = new_map
                self._mapping_dirty = False
                return True
            return False

        if self._thumb is None and not self._register_thumb(self._watch_hwnd):
            return False

        src_sz = wintypes.SIZE()
        if dwmapi.DwmQueryThumbnailSourceSize(self._thumb, ctypes.byref(src_sz)) != 0:
            return False
        if src_sz.cx <= 0 or src_sz.cy <= 0:
            return False

        rects = _get_window_rects(self._watch_hwnd)
        if rects is None:
            return False
        outer_rect, vis_rect = rects

        vis_size = (vis_rect[2], vis_rect[3])
        if self._last_source_size is None or abs(vis_size[0] - self._last_source_size[0]) > 4 or abs(vis_size[1] - self._last_source_size[1]) > 4:
            self._last_source_size = vis_size
            self._relayout(vis_size)

        vx0, vy0, vx1, vy1 = self._view_rect
        dest_local = (vx0, vy0, vx1 - vx0, vy1 - vy0)
        rc_src, view_local, vis_src_rect = compute_thumbnail_mapping(
            outer_rect, vis_rect, (src_sz.cx, src_sz.cy), dest_local
        )
        dl, dt, dw, dh = view_local
        props = DWM_THUMBNAIL_PROPERTIES()
        props.dwFlags = (
            DWM_TNP_RECTDESTINATION
            | DWM_TNP_RECTSOURCE
            | DWM_TNP_OPACITY
            | DWM_TNP_VISIBLE
            | DWM_TNP_SOURCECLIENTAREAONLY
        )
        props.rcDestination = wintypes.RECT(round(dl), round(dt), round(dl + dw), round(dt + dh))
        props.rcSource = wintypes.RECT(*rc_src)
        props.opacity = 255
        props.fVisible = True
        props.fSourceClientAreaOnly = False
        dwmapi.DwmUpdateThumbnailProperties(self._thumb, ctypes.byref(props))

        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(self._hwnd, ctypes.byref(pt))
        view_screen: RectF = (pt.x + dl, pt.y + dt, dw, dh)
        new_map = (view_screen, vis_src_rect)
        if new_map != self._last_mapping or self._mapping_dirty:
            self._last_mapping = new_map
            self._mapping_dirty = False
            return True
        return False

    def _handle_message(self, msg: int, wparam: int, lparam: int) -> int | None:
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            self._paint()
            return 0
        if msg == WM_DRAWITEM:
            dis = ctypes.cast(lparam, ctypes.POINTER(DRAWITEMSTRUCT)).contents
            if dis.CtlID == _BTN_ID_STOP:
                self._paint_stop_button(dis)
                return 1
        if msg == WM_COMMAND:
            ctrl_id = wparam & 0xFFFF
            code = (wparam >> 16) & 0xFFFF
            if ctrl_id == _BTN_ID_STOP and code == BN_CLICKED:
                if self._on_stop is not None:
                    self._on_stop()
                return 0
        if msg == WM_SETCURSOR:
            if (lparam & 0xFFFF) == 1:  # HTCLIENT
                pt = wintypes.POINT()
                if user32.GetCursorPos(ctypes.byref(pt)):
                    origin = wintypes.POINT(0, 0)
                    user32.ClientToScreen(self._hwnd, ctypes.byref(origin))
                    lx, ly = pt.x - origin.x, pt.y - origin.y
                    vx0, vy0, vx1, vy1 = self._view_rect
                    if vx0 <= lx <= vx1 and vy0 <= ly <= vy1:
                        cur = user32.LoadCursorW(None, ctypes.c_void_p(IDC_SIZEALL))
                        if cur:
                            user32.SetCursor(cur)
                        return 1
        if msg == WM_LBUTTONDOWN:
            lx = ctypes.c_short(lparam & 0xFFFF).value
            ly = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            vx0, vy0, vx1, vy1 = self._view_rect
            if vx0 <= lx <= vx1 and vy0 <= ly <= vy1:
                pt = wintypes.POINT()
                if user32.GetCursorPos(ctypes.byref(pt)):
                    self._dragging = True
                    self._drag_start_cursor = (pt.x, pt.y)
                    self._drag_start_pos = (self._base_x, self._base_y)
                    user32.SetCapture(self._hwnd)
            return 0
        if msg == WM_MOUSEMOVE and self._dragging:
            pt = wintypes.POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                nx = self._drag_start_pos[0] + (pt.x - self._drag_start_cursor[0])
                ny = self._drag_start_pos[1] + (pt.y - self._drag_start_cursor[1])
                nx, ny = clamp_to_work_areas(nx, ny, self._panel_w, self._panel_h, self._monitors)
                self._base_x, self._base_y = nx, ny
                self._user_pos = (nx, ny)
                user32.SetWindowPos(
                    self._hwnd, HWND_TOPMOST, nx, ny + self._slide_offset,
                    0, 0, SWP_NOSIZE | SWP_NOACTIVATE,
                )
                self._mapping_dirty = True
            return 0
        if msg in (WM_LBUTTONUP, WM_CAPTURECHANGED):
            if self._dragging:
                self._dragging = False
                if msg == WM_LBUTTONUP:
                    user32.ReleaseCapture()
            return 0
        if msg == WM_DESTROY:
            return 0
        return None

    def _paint(self) -> None:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(self._hwnd, ctypes.byref(ps))
        if not hdc:
            return
        try:
            t = self._theme
            rc = wintypes.RECT(0, 0, self._panel_w, self._panel_h)
            bg_brush = gdi32.CreateSolidBrush(_rgb(*t.bg))
            user32.FillRect(hdc, ctypes.byref(rc), bg_brush)
            gdi32.DeleteObject(bg_brush)

            # Keep a crisp well background behind the live DWM preview.
            vx0, vy0, vx1, vy1 = self._view_rect
            vrc = wintypes.RECT(vx0, vy0, vx1, vy1)
            well_brush = gdi32.CreateSolidBrush(_rgb(*t.well_bg))
            user32.FillRect(hdc, ctypes.byref(vrc), well_brush)
            gdi32.DeleteObject(well_brush)

            gdi32.SetBkMode(hdc, TRANSPARENT)
            if self._minimized:
                if self._font_main:
                    gdi32.SelectObject(hdc, self._font_main)
                gdi32.SetTextColor(hdc, _rgb(*t.muted))
                user32.DrawTextW(
                    hdc, "Window is minimized", -1, ctypes.byref(vrc),
                    DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
                )

            # Two stacked lines on the left of Stop: action text + shortcut hint.
            tx0, ty0, tx1, ty1 = self._text_rect
            mid = ty0 + round((ty1 - ty0) * 0.52)
            line1_rc = wintypes.RECT(tx0, ty0, tx1, mid)
            line2_rc = wintypes.RECT(tx0, mid, tx1, ty1)
            if self._font_main:
                gdi32.SelectObject(hdc, self._font_main)
            gdi32.SetTextColor(hdc, _rgb(*t.text))
            label = self._action_text or "Working in background"
            user32.DrawTextW(
                hdc, label, -1, ctypes.byref(line1_rc),
                DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            )
            if self._font_sub:
                gdi32.SelectObject(hdc, self._font_sub)
            gdi32.SetTextColor(hdc, _rgb(*t.muted))
            user32.DrawTextW(
                hdc, "Ctrl+Alt+Esc to stop", -1, ctypes.byref(line2_rc),
                DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            )
        finally:
            user32.EndPaint(self._hwnd, ctypes.byref(ps))

    def _paint_stop_button(self, dis: DRAWITEMSTRUCT) -> None:
        hdc = dis.hDC
        rc = dis.rcItem
        t = self._theme
        pressed = self._btn_pressed or bool(dis.itemState & ODS_SELECTED)
        if pressed:
            bg = t.btn_pressed
            fg = (255, 255, 255)
            border = t.btn_pressed
        elif self._btn_hover:
            bg = t.btn_hover
            fg = t.btn_text
            border = t.accent
        else:
            bg = t.btn_bg
            fg = t.btn_text
            border = t.btn_border

        outer_brush = gdi32.CreateSolidBrush(_rgb(*t.bg))
        user32.FillRect(hdc, ctypes.byref(rc), outer_brush)
        gdi32.DeleteObject(outer_brush)

        # Windows 11 Stop button: subtle rounded rect, crisp border, green pressed state.
        fill_brush = gdi32.CreateSolidBrush(_rgb(*bg))
        pen = gdi32.CreatePen(PS_SOLID, 1, _rgb(*border))
        old_b = gdi32.SelectObject(hdc, fill_brush)
        old_p = gdi32.SelectObject(hdc, pen)
        r = max(6, round(6 * self._scale))
        gdi32.RoundRect(hdc, rc.left, rc.top, rc.right, rc.bottom, r * 2, r * 2)
        gdi32.SelectObject(hdc, old_p)
        gdi32.SelectObject(hdc, old_b)
        gdi32.DeleteObject(pen)
        gdi32.DeleteObject(fill_brush)

        # Slightly nudge text up by 1px at higher DPI to optically center cap height.
        text_rc = wintypes.RECT(rc.left, rc.top - 1, rc.right, rc.bottom - 1)
        gdi32.SetBkMode(hdc, TRANSPARENT)
        if self._font_btn:
            gdi32.SelectObject(hdc, self._font_btn)
        gdi32.SetTextColor(hdc, _rgb(*fg))
        user32.DrawTextW(
            hdc, "Stop", -1, ctypes.byref(text_rc),
            DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX,
        )

    def close(self) -> None:
        self._unregister_thumb()
        if self._btn_hwnd:
            _btn_owners.pop(self._btn_hwnd, None)
            self._btn_hwnd = None
        if self._hwnd:
            _instances.pop(self._hwnd, None)
            try:
                user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = None
        self._free_fonts()
        self._visible = False
        self._active = False
        self._last_mapping = (None, None)
