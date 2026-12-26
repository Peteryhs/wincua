"""Win32 windowing, DPI awareness, UIPI detection, and SendInput actuation."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import struct
import subprocess
import threading
import time
import winreg
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

# Window & DWM constants
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
SW_SHOWNOACTIVATE = 4
SW_RESTORE = 9
GA_ROOT = 2
GA_ROOTOWNER = 3
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
PW_RENDERFULLCONTENT = 0x00000002
HWND_BOTTOM = 1
SWP_NOSIZE_NOMOVE_NOACTIVATE = 0x0013

# Virtual screen metrics
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Process / token constants
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
ERROR_ACCESS_DENIED = 5

# SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MAPVK_VK_TO_VSC_EX = 4
VK_SHIFT = 0x10
VK_CAPITAL = 0x14

# Clipboard constants
CF_TEXT = 1
CF_BITMAP = 2
CF_OEMTEXT = 7
CF_DIB = 8
CF_UNICODETEXT = 13
CF_DIBV5 = 17
GMEM_MOVEABLE = 0x0002

# Function signatures (critical for 64-bit pointer/handle safety)
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.SetProcessDPIAware.argtypes = []
user32.SetProcessDPIAware.restype = wintypes.BOOL
shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
shcore.SetProcessDpiAwareness.restype = ctypes.c_long
shcore.GetDpiForMonitor.argtypes = [
    wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
]
shcore.GetDpiForMonitor.restype = ctypes.c_long
user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
user32.GetMonitorInfoW.restype = wintypes.BOOL

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
shell32.ShellExecuteW.argtypes = [
    wintypes.HWND,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    ctypes.c_int,
]
shell32.ShellExecuteW.restype = ctypes.c_void_p
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.IsHungAppWindow.argtypes = [wintypes.HWND]
user32.IsHungAppWindow.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, *[ctypes.c_int] * 4, wintypes.UINT]
user32.SetWindowPos.restype = wintypes.BOOL
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.c_void_p,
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
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
user32.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
user32.GetClipboardFormatNameW.restype = ctypes.c_int

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t

dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL


# SendInput structs (64-bit Windows layout: sizeof(INPUT) == 40)
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_uint64),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_uint64),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _INPUT_UNION),
    ]


assert ctypes.sizeof(INPUT) == 40, f"Unexpected INPUT size: {ctypes.sizeof(INPUT)}"

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT


class _TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


# Set per tool call; asyncio.to_thread copies it into the thread that sends input.
_cancel_event: ContextVar[threading.Event | None] = ContextVar("wincua_cancel_event", default=None)


@contextmanager
def cancel_scope(event: threading.Event | None) -> Iterator[None]:
    """Make input functions called inside the block stop as soon as event is set."""
    token = _cancel_event.set(event)
    try:
        yield
    finally:
        _cancel_event.reset(token)


def current_cancel_event() -> threading.Event | None:
    return _cancel_event.get()


_input_blocked = False


def block_input(blocked: bool) -> None:
    """Refuse all mouse and keyboard injection (background mode)."""
    global _input_blocked
    _input_blocked = bool(blocked)


def input_blocked() -> bool:
    return _input_blocked


def raise_if_cancelled() -> None:
    """Called before each piece of input. Key and button releases skip it, so nothing sticks."""
    if _input_blocked:
        raise RuntimeError("background_unavailable: mouse and keyboard input is off in background mode")
    event = _cancel_event.get()
    if event is not None and event.is_set():
        raise RuntimeError("input_cancelled: control was cancelled; remaining input was not sent")


def _pause(seconds: float) -> None:
    """Sleep, but wake up and raise promptly on cancellation."""
    event = _cancel_event.get()
    if event is None or seconds <= 0.05:
        # Event.wait() rounds short waits up to the ~15ms system tick; time.sleep() does not.
        time.sleep(max(0.0, seconds))
    else:
        event.wait(seconds)
    raise_if_cancelled()


_dpi_initialized = False


def ensure_dpi_awareness() -> None:
    """Opt into Per-Monitor V2 DPI awareness once per process."""
    global _dpi_initialized
    if _dpi_initialized:
        return
    _dpi_initialized = True
    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
    try:
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.width // 2, self.y + self.height // 2)

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


def get_virtual_screen_rect() -> Rect:
    return Rect(
        x=user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        y=user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        width=user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        height=user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def get_cursor_pos() -> tuple[int, int]:
    """Return current cursor position in physical screen coordinates."""
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        raise OSError(ctypes.get_last_error(), "GetCursorPos failed")
    return (int(pt.x), int(pt.y))


def monitor_scale(x: float, y: float) -> float:
    """Display scaling of the monitor nearest to (x, y): 1.0 at 100%."""
    ensure_dpi_awareness()
    dpi_x, dpi_y = wintypes.UINT(96), wintypes.UINT(96)
    mon = user32.MonitorFromPoint(wintypes.POINT(round(x), round(y)), 2)  # MONITOR_DEFAULTTONEAREST
    if shcore.GetDpiForMonitor(mon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) != 0:
        return 1.0
    return (dpi_x.value or 96) / 96.0


def monitor_rect(x: float, y: float) -> Rect:
    """Bounds of the monitor nearest to (x, y)."""
    ensure_dpi_awareness()
    mon = user32.MonitorFromPoint(wintypes.POINT(round(x), round(y)), 2)  # MONITOR_DEFAULTTONEAREST
    info = (wintypes.DWORD * 10)(40)  # MONITORINFO: size, monitor rect, work rect, flags
    if not user32.GetMonitorInfoW(mon, info):
        return get_virtual_screen_rect()
    left, top, right, bottom = (ctypes.c_long(v).value for v in info[1:5])
    return Rect(left, top, right - left, bottom - top)


def get_window_rect(hwnd: int) -> Rect:
    """Return physical window bounds via DWM extended frame (excludes drop shadows)."""
    if not user32.IsWindow(hwnd):
        raise ValueError(f"Invalid window handle: {hwnd}")
    rect = wintypes.RECT()
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
    )
    if hr != 0:
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise OSError(ctypes.get_last_error(), f"GetWindowRect failed for {hwnd}")
    return Rect(
        x=rect.left,
        y=rect.top,
        width=max(0, rect.right - rect.left),
        height=max(0, rect.bottom - rect.top),
    )


def is_window_cloaked(hwnd: int) -> bool:
    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    return hr == 0 and cloaked.value != 0


def is_window_covered(hwnd: int, area: Rect) -> bool:
    """True if another app's window hides part of area, which lies within hwnd."""
    covered = False

    def _callback(other: int, _lparam: int) -> bool:
        nonlocal covered
        # EnumWindows goes front to back, so everything seen before hwnd is above it.
        if int(other) == int(hwnd):
            return False
        if (
            not user32.IsWindowVisible(other)
            or user32.IsIconic(other)
            or user32.GetWindowLongW(other, GWL_EXSTYLE) & WS_EX_TRANSPARENT
            or is_window_cloaked(other)
            or _same_window(other, hwnd, allow_owned=True)
        ):
            return True
        try:
            rect = get_window_rect(other)
        except (ValueError, OSError):
            return True
        overlap_w = min(rect.right, area.right) - max(rect.x, area.x)
        overlap_h = min(rect.bottom, area.bottom) - max(rect.y, area.y)
        # Neighbouring snapped windows and the taskbar overlap by a few border pixels.
        covered = overlap_w > 8 and overlap_h > 8
        return not covered

    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    return covered


def print_window(hwnd: int) -> tuple[bytes, Rect] | None:
    """Have hwnd draw itself off-screen, so it can be read while covered.

    Returns top-down BGRX pixels and the rect they span (including invisible resize borders),
    or None if the window cannot be drawn this way.
    """
    raw = wintypes.RECT()
    if user32.IsHungAppWindow(hwnd) or not user32.GetWindowRect(hwnd, ctypes.byref(raw)):
        return None
    rect = Rect(raw.left, raw.top, raw.right - raw.left, raw.bottom - raw.top)
    if rect.width <= 0 or rect.height <= 0:
        return None
    # BITMAPINFOHEADER: 32-bit uncompressed; negative height means top-down rows.
    header = struct.pack("<IiiHHIIiiII", 40, rect.width, -rect.height, 1, 32, 0, 0, 0, 0, 0, 0)
    screen_dc = user32.GetDC(None)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bits = ctypes.c_void_p()
    bitmap = gdi32.CreateDIBSection(mem_dc, header, 0, ctypes.byref(bits), None, 0)
    try:
        if not bitmap or not bits.value:
            return None
        previous = gdi32.SelectObject(mem_dc, bitmap)
        try:
            if not user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT):
                return None
            return ctypes.string_at(bits.value, rect.width * rect.height * 4), rect
        finally:
            gdi32.SelectObject(mem_dc, previous)
    finally:
        if bitmap:
            gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)


def restore_behind(hwnd: int) -> None:
    """Restore a minimized window without activating it, underneath the user's windows."""
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE_NOMOVE_NOACTIVATE)


def is_process_running(pid: int) -> bool:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        still_active = 259
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _get_window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_process_path(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _get_process_exe(pid: int) -> str:
    return os.path.basename(_get_process_path(pid))


def is_process_elevated(pid: int) -> bool | None:
    """Return True/False for elevation, or None if access denied (often higher integrity)."""
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return None if ctypes.get_last_error() == ERROR_ACCESS_DENIED else False
    try:
        htok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htok)):
            return None if ctypes.get_last_error() == ERROR_ACCESS_DENIED else False
        try:
            elev = _TOKEN_ELEVATION()
            ret_len = wintypes.DWORD(0)
            ok = advapi32.GetTokenInformation(
                htok,
                TOKEN_ELEVATION,
                ctypes.byref(elev),
                ctypes.sizeof(elev),
                ctypes.byref(ret_len),
            )
            if not ok:
                return None
            return bool(elev.TokenIsElevated)
        finally:
            kernel32.CloseHandle(htok)
    finally:
        kernel32.CloseHandle(hproc)


def is_current_process_elevated() -> bool:
    return bool(is_process_elevated(os.getpid()))


def front_window() -> dict | None:
    """The window that has the foreground, as {hwnd, title}."""
    hwnd = user32.GetForegroundWindow()
    return {"hwnd": int(hwnd), "title": _get_window_title(hwnd)} if hwnd else None


def get_window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def list_windows(
    filter_text: str | None = None,
    min_width: int = 0,
    min_height: int = 0,
    include_minimized: bool = True,
) -> list[dict]:
    """List visible, non-cloaked, titled top-level windows with physical rects.

    min_width/min_height skip smaller windows (filters out overlay bars and tiny
    helper windows); include_minimized=False skips minimized windows (which report
    off-screen rects around -32000).
    """
    ensure_dpi_awareness()
    fg_hwnd = user32.GetForegroundWindow()
    needle = filter_text.lower() if filter_text else None
    results: list[dict] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or is_window_cloaked(hwnd):
            return True
        title = _get_window_title(hwnd)
        if not title:
            return True
        is_minimized = bool(user32.IsIconic(hwnd))
        if is_minimized and not include_minimized:
            return True
        rect = get_window_rect(hwnd)
        if not is_minimized and (rect.width <= 0 or rect.height <= 0):
            return True
        if rect.width < min_width or rect.height < min_height:
            return True
        pid = get_window_pid(hwnd)
        exe = _get_process_exe(pid)
        if needle and needle not in title.lower() and needle not in exe.lower():
            return True
        results.append(
            {
                "hwnd": int(hwnd),
                "title": title,
                "exe": exe,
                "pid": pid,
                "rect": rect.to_dict(),
                "is_minimized": is_minimized,
                "is_maximized": bool(user32.IsZoomed(hwnd)),
                "is_foreground": int(hwnd) == int(fg_hwnd or 0),
            }
        )
        return True

    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    return results


def _same_window(a: int | None, b: int | None, *, allow_owned: bool = False) -> bool:
    """True if both handles share a top-level window (or its owner, with allow_owned)."""
    if not a or not b:
        return False
    flag = GA_ROOTOWNER if allow_owned else GA_ROOT
    return int(user32.GetAncestor(a, flag) or a) == int(user32.GetAncestor(b, flag) or b)


def _wait_foreground(hwnd: int, *, allow_owned: bool = False, timeout_s: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout_s
    while not _same_window(user32.GetForegroundWindow(), hwnd, allow_owned=allow_owned):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def _focus_failed(hwnd: int) -> RuntimeError:
    return RuntimeError(
        f"focus_failed: window {hwnd} is not in the foreground, so input was not sent (it would "
        "reach another window). Check for a dialog or an elevated window, then retry."
    )


def require_foreground(hwnd: int, *, allow_owned: bool = False) -> None:
    """Raise focus_failed unless hwnd (or a window it owns, with allow_owned) has the foreground."""
    if not _wait_foreground(hwnd, allow_owned=allow_owned):
        raise _focus_failed(hwnd)


def focus_for_keyboard(hwnd: int) -> dict:
    """Focus hwnd and raise focus_failed if keystrokes would go to another window."""
    info = focus_window(hwnd)
    if not info["focused"]:
        raise _focus_failed(hwnd)
    return info


def require_point_in_window(hwnd: int, x: int, y: int) -> None:
    """Raise focus_failed if another app's window covers hwnd at screen point (x, y)."""
    if not _same_window(user32.WindowFromPoint(wintypes.POINT(x, y)), hwnd, allow_owned=True):
        raise _focus_failed(hwnd)


def focus_window(hwnd: int) -> dict:
    """Bring hwnd to foreground without un-maximizing it; report UIPI warnings."""
    ensure_dpi_awareness()
    if not user32.IsWindow(hwnd):
        raise ValueError(f"Invalid window handle: {hwnd}")

    # Only call SW_RESTORE if minimized — calling it on a maximized window un-maximizes it.
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.05)

    user32.SetForegroundWindow(hwnd)
    if int(user32.GetForegroundWindow() or 0) != int(hwnd):
        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)

    focused = _wait_foreground(hwnd)
    pid = get_window_pid(hwnd)
    target_elev = is_process_elevated(pid)
    self_elev = is_current_process_elevated()
    uipi_warning: str | None = None
    if not self_elev and (target_elev is True or target_elev is None):
        uipi_warning = (
            "Target process appears elevated (or denied token inspection) while wincua "
            "is not elevated; SendInput may be blocked by UIPI."
        )

    return {
        "hwnd": int(hwnd),
        "focused": focused,
        "rect": get_window_rect(hwnd).to_dict(),
        "is_maximized": bool(user32.IsZoomed(hwnd)),
        "uipi_warning": uipi_warning,
    }


def normalize_screen_coords(
    x: int,
    y: int,
    virtual_rect: Rect | None = None,
) -> tuple[int, int]:
    """Map physical screen coords onto 0..65535 for MOUSEEVENTF_ABSOLUTE|VIRTUALDESK."""
    vr = virtual_rect or get_virtual_screen_rect()
    span_x = max(1, vr.width - 1)
    span_y = max(1, vr.height - 1)
    nx = round((x - vr.x) * 65535 / span_x)
    ny = round((y - vr.y) * 65535 / span_y)
    return (max(0, min(65535, nx)), max(0, min(65535, ny)))


def send_inputs(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent < len(inputs):
        err = ctypes.get_last_error()
        hint = " (possible UIPI elevation block)" if sent == 0 else ""
        raise RuntimeError(
            f"SendInput injected {sent}/{len(inputs)} events; last_error={err}{hint}"
        )


def _mouse_input(dx: int, dy: int, flags: int, mouse_data: int = 0) -> INPUT:
    return INPUT(
        type=INPUT_MOUSE,
        mi=MOUSEINPUT(
            dx=dx,
            dy=dy,
            mouseData=mouse_data & 0xFFFFFFFF,
            dwFlags=flags,
            time=0,
            dwExtraInfo=0,
        ),
    )


_BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def send_mouse_move(x: int, y: int, dwell_ms: int = 0) -> None:
    """Move the cursor to physical screen (x, y) via SendInput and optionally dwell for hover menus."""
    nx, ny = normalize_screen_coords(x, y)
    abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    raise_if_cancelled()
    send_inputs([_mouse_input(nx, ny, abs_flags)])
    if dwell_ms > 0:
        _pause(dwell_ms / 1000.0)


def send_mouse_click(x: int, y: int, button: str = "left", clicks: int = 1) -> None:
    btn = button.lower()
    if btn not in _BUTTON_FLAGS:
        raise ValueError(f"Unsupported button '{button}'; expected left, right, or middle")
    if clicks < 1:
        raise ValueError("clicks must be >= 1")
    down_flag, up_flag = _BUTTON_FLAGS[btn]
    nx, ny = normalize_screen_coords(x, y)
    abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

    raise_if_cancelled()
    send_inputs([_mouse_input(nx, ny, abs_flags)])
    _pause(0.01)
    for i in range(clicks):
        send_inputs([_mouse_input(nx, ny, down_flag | abs_flags)])
        time.sleep(0.015)
        send_inputs([_mouse_input(nx, ny, up_flag | abs_flags)])
        if i + 1 < clicks:
            _pause(0.05)


def send_mouse_drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    button: str = "left",
    steps: int = 10,
) -> None:
    btn = button.lower()
    if btn not in _BUTTON_FLAGS:
        raise ValueError(f"Unsupported button '{button}'; expected left, right, or middle")
    steps = max(1, steps)
    down_flag, up_flag = _BUTTON_FLAGS[btn]
    abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    vr = get_virtual_screen_rect()

    nx1, ny1 = normalize_screen_coords(x1, y1, vr)
    raise_if_cancelled()
    send_inputs([_mouse_input(nx1, ny1, abs_flags)])
    _pause(0.01)
    nx, ny = nx1, ny1
    send_inputs([_mouse_input(nx1, ny1, down_flag | abs_flags)])
    try:
        for i in range(1, steps + 1):
            t = i / steps
            ix = round(x1 + (x2 - x1) * t)
            iy = round(y1 + (y2 - y1) * t)
            nx, ny = normalize_screen_coords(ix, iy, vr)
            send_inputs([_mouse_input(nx, ny, abs_flags)])
            _pause(0.012)
    finally:
        # Release where the drag got to: a cancelled drag must not drop on the destination.
        send_inputs([_mouse_input(nx, ny, up_flag | abs_flags)])


def build_scroll_inputs(delta_y: int = 0, delta_x: int = 0) -> list[INPUT]:
    """Build SendInput mouse wheel events (delta_y > 0 up, delta_x > 0 right)."""
    if delta_y == 0 and delta_x == 0:
        raise ValueError("At least one of delta_y or delta_x must be non-zero")

    events: list[INPUT] = []
    for amount, flag in ((delta_y, MOUSEEVENTF_WHEEL), (delta_x, MOUSEEVENTF_HWHEEL)):
        if amount == 0:
            continue
        count = abs(amount)
        sign = 1 if amount > 0 else -1
        if count <= 50:
            for _ in range(count):
                events.append(_mouse_input(0, 0, flag, mouse_data=sign * WHEEL_DELTA))
        else:
            events.append(_mouse_input(0, 0, flag, mouse_data=amount * WHEEL_DELTA))
    return events


def send_mouse_scroll(
    x: int | None = None,
    y: int | None = None,
    delta_y: int = 0,
    delta_x: int = 0,
) -> None:
    """Scroll vertically/horizontally via SendInput; optionally move cursor to (x, y) first."""
    scroll_events = build_scroll_inputs(delta_y=delta_y, delta_x=delta_x)
    raise_if_cancelled()
    if x is not None and y is not None:
        nx, ny = normalize_screen_coords(x, y)
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        send_inputs([_mouse_input(nx, ny, abs_flags)])
        time.sleep(0.01)

    if len(scroll_events) == 1:
        send_inputs(scroll_events)
    else:
        for ev in scroll_events:
            send_inputs([ev])
            _pause(0.005)


MODIFIER_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "shift": 0x10,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "alt": 0x12,
    "menu": 0x12,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "win": 0x5B,
    "super": 0x5B,
    "meta": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
}

KEY_MAP: dict[str, int] = {
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "bs": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "ins": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "capslock": 0x14,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "pause": 0x13,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
    **{chr(ord("a") + i): ord("A") + i for i in range(26)},
    **{str(i): ord("0") + i for i in range(10)},
    **MODIFIER_MAP,
}

EXTENDED_VKS = {
    0x21,  # PageUp
    0x22,  # PageDown
    0x23,  # End
    0x24,  # Home
    0x25,  # Left
    0x26,  # Up
    0x27,  # Right
    0x28,  # Down
    0x2D,  # Insert
    0x2E,  # Delete
    0x5B,  # LWin
    0x5C,  # RWin
    0xA3,  # RControl
    0xA5,  # RAlt
}


def parse_key_chord(spec: str) -> tuple[list[int], int]:
    """Parse a key or chord like 'ctrl+a' or 'shift+enter' into (modifier_vks, main_vk)."""
    if not spec or not spec.strip():
        raise ValueError("Key specification cannot be empty")

    # Handle literal '+' key (e.g. '+' or 'ctrl++')
    cleaned = spec.strip().lower()
    if cleaned == "+":
        tokens = ["+"]
    elif cleaned.endswith("++"):
        tokens = [t for t in cleaned[:-2].split("+") if t] + ["+"]
    else:
        tokens = [t.strip() for t in cleaned.split("+") if t.strip()]

    if not tokens:
        raise ValueError(f"Invalid key specification: {spec!r}")

    def _resolve_vk(tok: str) -> tuple[int, int]:
        """Return (vk, shift_state); shift_state bits are 1=Shift, 2=Ctrl, 4=Alt."""
        if tok in KEY_MAP:
            return KEY_MAP[tok], 0
        if len(tok) == 1:
            packed = user32.VkKeyScanW(tok)
            if packed != -1:
                return packed & 0xFF, (packed >> 8) & 0xFF
        raise ValueError(f"Unknown key name: {tok!r}")

    modifiers: list[int] = []
    for tok in tokens[:-1]:
        if tok not in MODIFIER_MAP:
            raise ValueError(f"Unknown modifier '{tok}' in chord '{spec}'")
        vk = MODIFIER_MAP[tok]
        if vk not in modifiers:
            modifiers.append(vk)

    main_vk, shift_state = _resolve_vk(tokens[-1])
    # Symbols such as '?' or '+' need the modifiers the keyboard layout produces them with.
    for bit, family in ((1, (0x10, 0xA0, 0xA1)), (2, (0x11, 0xA2, 0xA3)), (4, (0x12, 0xA4, 0xA5))):
        if shift_state & bit and not any(vk in family for vk in modifiers):
            modifiers.append(family[0])
    return modifiers, main_vk


def build_key_input(vk: int, key_up: bool = False) -> INPUT:
    """Build a KEYBDINPUT with both wVk and hardware scan code + extended flag."""
    vsc_ex = user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC_EX)
    flags = 0
    if ((vsc_ex >> 8) in (0xE0, 0xE1)) or (vk in EXTENDED_VKS):
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    return INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(
            wVk=vk,
            wScan=vsc_ex & 0xFF,
            dwFlags=flags,
            time=0,
            dwExtraInfo=0,
        ),
    )


def send_key_chord(spec: str, repeat: int = 1, hold_ms: int = 15) -> None:
    """Send a single key or chord with guaranteed modifier release."""
    if repeat < 1:
        raise ValueError("repeat must be >= 1")
    modifiers, main_vk = parse_key_chord(spec)
    hold_s = max(0, hold_ms) / 1000.0
    pressed_mods: list[int] = []
    raise_if_cancelled()
    try:
        for mod_vk in modifiers:
            send_inputs([build_key_input(mod_vk, key_up=False)])
            pressed_mods.append(mod_vk)
        if pressed_mods:
            time.sleep(0.01)
        for i in range(repeat):
            raise_if_cancelled()
            send_inputs([build_key_input(main_vk, key_up=False)])
            try:
                if hold_s > 0:
                    _pause(hold_s)
            finally:
                send_inputs([build_key_input(main_vk, key_up=True)])
            if i + 1 < repeat:
                _pause(0.03)
        if pressed_mods:
            time.sleep(0.01)
    finally:
        for mod_vk in reversed(pressed_mods):
            try:
                send_inputs([build_key_input(mod_vk, key_up=True)])
            except Exception:
                pass


def _unicode_unit_inputs(unit: int) -> list[INPUT]:
    return [
        INPUT(
            type=INPUT_KEYBOARD,
            ki=KEYBDINPUT(
                wVk=0,
                wScan=unit,
                dwFlags=KEYEVENTF_UNICODE,
                time=0,
                dwExtraInfo=0,
            ),
        ),
        INPUT(
            type=INPUT_KEYBOARD,
            ki=KEYBDINPUT(
                wVk=0,
                wScan=unit,
                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=0,
            ),
        ),
    ]


def build_char_inputs(ch: str, caps_lock_on: bool = False) -> list[INPUT]:
    """Build SendInput keyboard events for one character.

    Prefers real virtual-key + scan-code events via VkKeyScanW to avoid Windows 11
    WinUI/Notepad VK_PACKET corruption; falls back to KEYEVENTF_UNICODE for non-ASCII/unmapped chars.
    """
    if ch == "\n":
        return [build_key_input(0x0D, key_up=False), build_key_input(0x0D, key_up=True)]
    if ch == "\t":
        return [build_key_input(0x09, key_up=False), build_key_input(0x09, key_up=True)]

    if len(ch) == 1 and ord(ch) <= 0xFFFF:
        packed = user32.VkKeyScanW(ch)
        if packed != -1:
            vk = packed & 0xFF
            shift_state = (packed >> 8) & 0xFF
            if vk != 0 and shift_state in (0, 1):
                need_shift = shift_state == 1
                if ch.isascii() and ch.isalpha():
                    need_shift = need_shift ^ bool(caps_lock_on)
                events = [build_key_input(vk, key_up=False), build_key_input(vk, key_up=True)]
                if need_shift:
                    return [
                        build_key_input(VK_SHIFT, key_up=False),
                        *events,
                        build_key_input(VK_SHIFT, key_up=True),
                    ]
                return events

    raw = ch.encode("utf-16-le")
    units = struct.unpack(f"<{len(raw) // 2}H", raw)
    out: list[INPUT] = []
    for unit in units:
        out.extend(_unicode_unit_inputs(unit))
    return out


def send_unicode_text(text: str, delay_ms: int = 8) -> None:
    """Type text one character at a time (real VKs when available, paced KEYEVENTF_UNICODE fallback).

    Never batches multiple characters in one SendInput call so WinUI/Notepad's VK_PACKET slot
    cannot be overwritten before TranslateMessage drains it.
    """
    if not text:
        return
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    caps_on = bool(user32.GetKeyState(VK_CAPITAL) & 1)
    delay_s = max(0, delay_ms) / 1000.0

    for i, ch in enumerate(normalized):
        raise_if_cancelled()
        if ch == "\n":
            send_key_chord("enter")
        elif ch == "\t":
            send_key_chord("tab")
        else:
            events = build_char_inputs(ch, caps_lock_on=caps_on)
            if len(events) == 4 and events[0].ki.wVk == VK_SHIFT:
                send_inputs([events[0]])
                try:
                    time.sleep(0.002)
                    send_inputs([events[1], events[2]])
                finally:
                    send_inputs([events[3]])
            elif events and (events[0].ki.dwFlags & KEYEVENTF_UNICODE):
                for j in range(0, len(events), 2):
                    send_inputs(events[j : j + 2])
                    if j + 2 < len(events):
                        time.sleep(0.002)
            else:
                send_inputs(events)

        if delay_s > 0 and i + 1 < len(normalized):
            _pause(delay_s)


def _open_clipboard_retry(attempts: int = 5, wait_s: float = 0.015) -> bool:
    for _ in range(attempts):
        if user32.OpenClipboard(None):
            return True
        time.sleep(wait_s)
    return False


def get_clipboard_text() -> str | None:
    """Return current clipboard Unicode text, or None if unavailable/non-text."""
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    if not _open_clipboard_retry():
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _set_clipboard_bytes(fmt: int, data: bytes) -> None:
    """Add one format to the clipboard, which the caller must have opened and emptied."""
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not hmem:
        raise MemoryError("GlobalAlloc failed for clipboard data")
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        raise RuntimeError("GlobalLock failed for clipboard data")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(hmem)
    # Ownership transfers to the OS on success; only free on failure.
    if not user32.SetClipboardData(fmt, hmem):
        err = ctypes.get_last_error()
        kernel32.GlobalFree(hmem)
        raise RuntimeError(f"SetClipboardData failed (last_error={err})")


def _replace_clipboard(items: list[tuple[int, bytes]]) -> None:
    if not _open_clipboard_retry():
        raise RuntimeError(f"OpenClipboard failed (last_error={ctypes.get_last_error()})")
    try:
        if not user32.EmptyClipboard():
            raise RuntimeError(f"EmptyClipboard failed (last_error={ctypes.get_last_error()})")
        for fmt, data in items:
            _set_clipboard_bytes(fmt, data)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> None:
    """Write Unicode text to the Windows clipboard."""
    _replace_clipboard([(CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))])


_MAX_CLIPBOARD_SNAPSHOT = 256 * 1024 * 1024
# Live OLE bookkeeping: meaningless once the owning app has lost the clipboard.
_OLE_CLIPBOARD_FORMATS = {"DataObject", "Ole Private Data"}


def _clipboard_format_name(fmt: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    return buf.value if user32.GetClipboardFormatNameW(fmt, buf, len(buf)) else ""


def snapshot_clipboard() -> tuple[list[tuple[int, bytes]], bool]:
    """Copy the clipboard (text, images, files, rich formats) so it can be put back.

    The second value is False if some content could not be copied.
    """
    if not _open_clipboard_retry():
        return [], False
    items: list[tuple[int, bytes]] = []
    complete = True
    total = 0
    try:
        formats: list[int] = []
        fmt = user32.EnumClipboardFormats(0)
        while fmt:
            formats.append(int(fmt))
            fmt = user32.EnumClipboardFormats(fmt)

        # Windows derives these from a sibling format, so copying the sibling is enough.
        derived: set[int] = set()
        if CF_UNICODETEXT in formats:
            derived |= {CF_TEXT, CF_OEMTEXT}
        dibs = [f for f in formats if f in (CF_DIB, CF_DIBV5)]
        if dibs:
            derived |= {CF_BITMAP, *dibs[1:]}

        for fmt in formats:
            if fmt in derived or _clipboard_format_name(fmt) in _OLE_CLIPBOARD_FORMATS:
                continue
            # GDI handles and private/owner-drawn formats are not plain memory blocks.
            if fmt in (CF_BITMAP, 3, 9, 14) or 0x80 <= fmt <= 0x8E or 0x200 <= fmt <= 0x3FF:
                complete = False
                continue
            handle = user32.GetClipboardData(fmt)
            size = kernel32.GlobalSize(handle) if handle else 0
            if not size or total + size > _MAX_CLIPBOARD_SNAPSHOT:
                complete = False
                continue
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                complete = False
                continue
            try:
                items.append((fmt, ctypes.string_at(ptr, size)))
                total += size
            finally:
                kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    return items, complete


def paste_text(text: str, restore_clipboard: bool = True) -> bool:
    """Paste text via Ctrl+V, then put the previous clipboard back.

    Returns False if the previous clipboard could not be fully restored.
    """
    raise_if_cancelled()
    prior, restored = snapshot_clipboard() if restore_clipboard else ([], False)
    try:
        set_clipboard_text(text)
        _pause(0.02)
        send_key_chord("ctrl+v")
        time.sleep(0.08)
    finally:
        if restore_clipboard and (prior or restored):
            try:
                _replace_clipboard(prior)
            except Exception:
                restored = False
    return restored


def _resolve_app_path(target: str) -> str:
    """Resolve an app name or path to an executable path.

    Order: existing path -> App Paths registry (HKCU/HKLM, with/without .exe) ->
    PATH directories -> the raw target (ShellExecute gets a final say).
    """
    t = target.strip().strip('"')
    if not t:
        raise ValueError("launch target cannot be empty")
    if os.path.exists(t):
        return t
    looks_like_path = os.path.sep in t or "/" in t or "\\" in t
    candidates = [t] if t.lower().endswith(".exe") else [t + ".exe", t]
    if not looks_like_path:
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for cand in candidates:
                try:
                    with winreg.OpenKey(
                        hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{cand}"
                    ) as key:
                        val, _ = winreg.QueryValueEx(key, None)
                        if val and os.path.exists(str(val)):
                            return str(val)
                except OSError:
                    continue
        for cand in candidates:
            for directory in os.environ.get("PATH", "").split(os.pathsep):
                if not directory:
                    continue
                p = os.path.join(directory, cand)
                if os.path.exists(p):
                    return p
    return t


def launch_app(target: str, args: str | list[str] | None = None, activate: bool = True) -> dict:
    """Launch an application by path or app name (App Paths registry / PATH).

    .exe targets are started detached via Popen (pid returned); anything else
    (.lnk, documents, shell names) goes through ShellExecute. Does not wait for
    the app — chain a wait_for_window step to verify it appeared. activate=False asks the app
    to open without taking focus, which most but not all apps respect.
    """
    path = _resolve_app_path(target)
    arglist = [args] if isinstance(args, str) else [str(a) for a in (args or [])]
    show = 1 if activate else SW_SHOWNOACTIVATE
    if path.lower().endswith(".exe") and os.path.exists(path):
        startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=show)
        proc = subprocess.Popen(
            [path, *arglist],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            startupinfo=None if activate else startup,
        )
        return {"launched": True, "path": path, "pid": proc.pid, "args": arglist, "method": "popen"}
    ret = shell32.ShellExecuteW(
        None, "open", path, " ".join(arglist) if arglist else None, None, show
    )
    code = ret if isinstance(ret, int) else (ret.value if ret else 0)
    if code <= 32:
        raise RuntimeError(f"launch failed for {target!r} (resolved {path!r}, ShellExecute code {code})")
    return {"launched": True, "path": path, "pid": None, "args": arglist, "method": "shell"}
