"""Wake process runtime: event loop, raw input, cursor hiding, and system reactions."""

from __future__ import annotations

import atexit
import collections
import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, TextIO

from .model import Monitor
from .porthole import Porthole
from .text import read_dark_theme

logger = logging.getLogger("wincua.wake.runtime")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)
wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
try:
    _mag = ctypes.WinDLL("magnification", use_last_error=True)
    _mag.MagInitialize.restype = wintypes.BOOL
    _mag.MagUninitialize.restype = wintypes.BOOL
    _mag.MagShowSystemCursor.argtypes = [wintypes.BOOL]
    _mag.MagShowSystemCursor.restype = wintypes.BOOL
except Exception:
    _mag = None

try:
    _winmm = ctypes.WinDLL("winmm", use_last_error=True)
    _winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
    _winmm.timeBeginPeriod.restype = wintypes.DWORD
    _winmm.timeEndPeriod.argtypes = [wintypes.UINT]
    _winmm.timeEndPeriod.restype = wintypes.DWORD
except Exception:
    _winmm = None

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
MDT_EFFECTIVE_DPI = 0

# Wait flags
QS_ALLINPUT = 0x04FF
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
MWMO_INPUTAVAILABLE = 0x0004
PM_REMOVE = 0x0001

# Window / messages
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010

WM_DISPLAYCHANGE = 0x007E
WM_SETTINGCHANGE = 0x001A
WM_DPICHANGED = 0x02E0
WM_INPUT = 0x00FF
WM_POWERBROADCAST = 0x0218
WM_WTSSESSION_CHANGE = 0x02B1
WM_DESTROY = 0x0002
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_APMRESUMESUSPEND = 0x0007
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
NOTIFY_FOR_THIS_SESSION = 0

# Raw input
RIDEV_REMOVE = 0x00000001
RIDEV_INPUTSINK = 0x00000100
RID_INPUT = 0x10000003
RIM_TYPEMOUSE = 0
RIM_TYPEHID = 2
HID_USAGE_PAGE_GENERIC = 0x01
HID_USAGE_GENERIC_MOUSE = 0x02
HID_USAGE_PAGE_DIGITIZER = 0x0D
HID_USAGE_DIGITIZER_PEN = 0x02
HID_USAGE_DIGITIZER_TOUCH_PAD = 0x05
MOUSE_MOVE_ABSOLUTE = 0x0001

SPI_GETCLIENTAREAANIMATION = 0x1042
CURSOR_HARD_LIMIT_S = 30.0
RAW_MOVE_JITTER_PX = 4.0
# Waits before each renderer rebuild; the GPU can take a few seconds to return after sleep.
REBUILD_BACKOFF_S = (0.0, 0.5, 1.0, 2.0)

_RUNTIME_CLASS_NAME = "WinCUAWakeRuntimeHost"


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


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Structure):
    _fields_ = [
        ("usButtonFlags", wintypes.USHORT),
        ("usButtonData", wintypes.USHORT),
    ]


class _RAWMOUSE_U(ctypes.Union):
    _fields_ = [
        ("ulButtons", wintypes.ULONG),
        ("buttons", _RAWMOUSE_BUTTONS),
    ]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("usFlags", wintypes.USHORT),
        ("_u", _RAWMOUSE_U),
        ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG),
        ("lLastY", wintypes.LONG),
        ("ulExtraInformation", wintypes.ULONG),
    ]


class RAWINPUT(ctypes.Structure):
    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("mouse", RAWMOUSE),
    ]


# Explicit 64-bit safe signatures
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.SetEvent.argtypes = [wintypes.HANDLE]
kernel32.SetEvent.restype = wintypes.BOOL
kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
kernel32.ResetEvent.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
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
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.MsgWaitForMultipleObjectsEx.argtypes = [
    wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
]
user32.MsgWaitForMultipleObjectsEx.restype = wintypes.DWORD
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITORENUMPROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
user32.SystemParametersInfoW.restype = wintypes.BOOL
user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
user32.RegisterRawInputDevices.restype = wintypes.BOOL
user32.GetRawInputData.argtypes = [
    ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT), wintypes.UINT,
]
user32.GetRawInputData.restype = wintypes.UINT
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
shcore.GetDpiForMonitor.argtypes = [wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
shcore.GetDpiForMonitor.restype = ctypes.c_long
wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
wtsapi32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL


def ensure_dpi_awareness() -> None:
    """Enable Per-Monitor v2 DPI awareness before creating any windows."""
    try:
        user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    except Exception:
        pass


def get_monitors() -> list[Monitor]:
    """Enumerate monitors in physical pixels with DPI scale and work area."""
    monitors: list[Monitor] = []

    def _cb(hmon: int, _hdc: int, _lprect: Any, _lparam: int) -> bool:
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return True
        rc = mi.rcMonitor
        wk = mi.rcWork
        dpi_x = wintypes.UINT(96)
        dpi_y = wintypes.UINT(96)
        try:
            hr = shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            scale = (dpi_x.value / 96.0) if (hr == 0 and dpi_x.value > 0) else 1.0
        except Exception:
            scale = 1.0
        monitors.append(
            Monitor(
                x=int(rc.left),
                y=int(rc.top),
                width=int(rc.right - rc.left),
                height=int(rc.bottom - rc.top),
                scale=scale,
                work=(int(wk.left), int(wk.top), int(wk.right - wk.left), int(wk.bottom - wk.top)),
            )
        )
        return True

    proc = MONITORENUMPROC(_cb)
    user32.EnumDisplayMonitors(None, None, proc, 0)
    if not monitors:
        monitors.append(Monitor(x=0, y=0, width=1920, height=1080, scale=1.0, work=(0, 0, 1920, 1040)))
    return monitors


def get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 0, 0


def read_reduced_motion() -> bool:
    """Read SPI_GETCLIENTAREAANIMATION; True when Windows Animation effects are off."""
    enabled = wintypes.BOOL(1)
    if user32.SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(enabled), 0):
        return not bool(enabled.value)
    return False


def parse_event_line(line: str) -> dict[str, Any] | None:
    """Parse one UTF-8 JSON event line; return None if malformed or not an object with 't'."""
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("t"), str):
        return None
    return obj


def compute_wait_ms(
    scene_wake: float | None,
    porthole_wake: float | None,
    now: float,
    cursor_deadline: float | None,
) -> int:
    """Return timeout in ms for MsgWaitForMultipleObjectsEx (-1 for INFINITE)."""
    candidates: list[float] = []
    if scene_wake is not None:
        candidates.append(max(0.0, float(scene_wake)))
    if porthole_wake is not None:
        candidates.append(max(0.0, float(porthole_wake)))
    if cursor_deadline is not None:
        candidates.append(max(0.0, cursor_deadline - now))
    if not candidates:
        return -1
    best = min(candidates)
    if best <= 0.0:
        return 0
    return max(1, int(math.ceil(best * 1000.0)))


class EventQueue:
    """Thread-safe queue where `stop` and `quit` jump ahead of any backlog."""

    def __init__(self, wake_cb: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._normal: collections.deque[dict[str, Any]] = collections.deque()
        self._urgent: collections.deque[dict[str, Any]] = collections.deque()
        self._eof = False
        self._wake_cb = wake_cb

    def push(self, event: dict[str, Any]) -> None:
        t = event.get("t")
        with self._lock:
            if t == "stop":
                # Drop queued actions that precede an emergency stop.
                self._normal.clear()
                self._urgent.append(event)
            elif t == "quit":
                self._urgent.append(event)
            else:
                self._normal.append(event)
        if self._wake_cb is not None:
            self._wake_cb()

    def set_eof(self) -> None:
        with self._lock:
            self._eof = True
        if self._wake_cb is not None:
            self._wake_cb()

    def drain(self) -> tuple[list[dict[str, Any]], bool]:
        with self._lock:
            out: list[dict[str, Any]] = []
            if self._urgent:
                out.extend(self._urgent)
                self._urgent.clear()
            if self._normal:
                out.extend(self._normal)
                self._normal.clear()
            eof = self._eof
        return out, eof


# Tiny watchdog that outlives this process, so even TerminateProcess on it cannot leave
# the OS cursor permanently invisible.
_WATCHDOG_CODE = (
    "import ctypes, ctypes.wintypes as wt, sys\n"
    "pid = int(sys.argv[1])\n"
    "k = ctypes.WinDLL('kernel32', use_last_error=True)\n"
    "k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]\n"
    "k.OpenProcess.restype = wt.HANDLE\n"
    "k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]\n"
    "k.WaitForSingleObject.restype = wt.DWORD\n"
    "k.CloseHandle.argtypes = [wt.HANDLE]\n"
    "h = k.OpenProcess(0x00100000, False, pid)\n"  # SYNCHRONIZE
    "if h:\n"
    "    k.WaitForSingleObject(h, 0xFFFFFFFF)\n"
    "    k.CloseHandle(h)\n"
    "m = ctypes.WinDLL('magnification', use_last_error=True)\n"
    "m.MagInitialize.restype = wt.BOOL\n"
    "m.MagShowSystemCursor.argtypes = [wt.BOOL]\n"
    "m.MagShowSystemCursor.restype = wt.BOOL\n"
    "m.MagUninitialize.restype = wt.BOOL\n"
    "if m.MagInitialize():\n"
    "    m.MagShowSystemCursor(True)\n"
    "    m.MagUninitialize()\n"
)


class CursorGuard:
    """Manages Magnification API cursor hiding with timer resolution and a crash watchdog."""

    def __init__(self, *, spawn_watchdog: bool = True) -> None:
        self._mag_inited = False
        self._hidden = False
        self._timer_held = False
        self._spawn_watchdog = spawn_watchdog
        self._watchdog: subprocess.Popen[bytes] | None = None
        atexit.register(self.restore)
        # Started now rather than on first hide, where it would stall the arrival animation.
        self._start_watchdog()

    @property
    def is_hidden(self) -> bool:
        return self._hidden

    def _start_watchdog(self) -> None:
        if not self._spawn_watchdog or (self._watchdog is not None and self._watchdog.poll() is None):
            return
        try:
            creationflags = 0x08000000  # CREATE_NO_WINDOW
            self._watchdog = subprocess.Popen(
                [sys.executable, "-c", _WATCHDOG_CODE, str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
        except Exception as exc:
            logger.warning("Failed to spawn cursor watchdog: %s", exc)
            self._watchdog = None

    def _stop_watchdog(self) -> None:
        proc = self._watchdog
        self._watchdog = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def hide(self) -> bool:
        if self._hidden:
            return True
        if _mag is None:
            return False
        if not self._mag_inited:
            if not _mag.MagInitialize():
                logger.warning("MagInitialize failed")
                return False
            self._mag_inited = True
        self._start_watchdog()
        if not _mag.MagShowSystemCursor(False):
            logger.warning("MagShowSystemCursor(FALSE) failed (err=%s)", ctypes.get_last_error())
            return False
        self._hidden = True
        if _winmm is not None and not self._timer_held:
            _winmm.timeBeginPeriod(1)
            self._timer_held = True
        return True

    def show(self) -> None:
        if self._hidden:
            if _mag is not None:
                _mag.MagShowSystemCursor(True)
            self._hidden = False
        if self._timer_held:
            if _winmm is not None:
                _winmm.timeEndPeriod(1)
            self._timer_held = False

    def restore(self) -> None:
        self.show()
        self._stop_watchdog()
        if self._mag_inited and _mag is not None:
            _mag.MagUninitialize()
            self._mag_inited = False


class RawMoveTracker:
    """Filters Raw Input mouse/pen/touchpad motion to detect physical user movement."""

    def __init__(self, threshold_px: float = RAW_MOVE_JITTER_PX) -> None:
        self.threshold_px = float(threshold_px)
        self._accum_x = 0.0
        self._accum_y = 0.0
        self._last_abs: tuple[int, int] | None = None

    def feed(self, hdevice: int | None, is_absolute: bool, dx: int, dy: int) -> bool:
        """Return True when physical movement exceeds the jitter threshold.

        SendInput events arrive with a null hDevice handle and are ignored.
        """
        if not hdevice:
            return False
        if is_absolute:
            if self._last_abs is None:
                self._last_abs = (dx, dy)
                return False
            ddx = dx - self._last_abs[0]
            ddy = dy - self._last_abs[1]
            self._last_abs = (dx, dy)
            # Absolute HID coordinates are typically 0..65535; scale roughly or treat tiny delta as noise.
            if abs(ddx) <= 2 and abs(ddy) <= 2:
                return False
            self._accum_x = 0.0
            self._accum_y = 0.0
            return True
        self._accum_x += dx
        self._accum_y += dy
        if math.hypot(self._accum_x, self._accum_y) >= self.threshold_px:
            self._accum_x = 0.0
            self._accum_y = 0.0
            return True
        return False

    def reset(self) -> None:
        self._accum_x = 0.0
        self._accum_y = 0.0
        self._last_abs = None


class ProtocolWriter:
    """Thread-safe UTF-8 JSON-lines writer for stdout only."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._lock = threading.Lock()
        self._stream = stream

    def send(self, msg_type: str, **fields: Any) -> None:
        payload: dict[str, Any] = {"t": msg_type}
        payload.update(fields)
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
        with self._lock:
            out = self._stream if self._stream is not None else sys.stdout
            try:
                out.write(line)
                out.flush()
            except Exception:
                pass


def _default_renderer_factory(monitors: list[Monitor], *, hidden_from_capture: bool = True) -> Any:
    from .renderer import Renderer

    return Renderer(monitors, hidden_from_capture=hidden_from_capture)


def _default_scene_factory(
    monitors: list[Monitor],
    *,
    reduced_motion: bool = False,
    dark: bool = True,
    cursor: tuple[float, float] = (0, 0),
) -> Any:
    from .scene import Scene

    return Scene(monitors, reduced_motion=reduced_motion, dark=dark, cursor=cursor)


_host_class_registered = False
_host_wndproc_keepalive: WNDPROC | None = None
_host_runtimes: dict[int, WakeRuntime] = {}


def _host_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    rt = _host_runtimes.get(int(hwnd))
    if rt is not None:
        res = rt._handle_window_message(msg, wparam, lparam)
        if res is not None:
            return res
    return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _ensure_host_class() -> None:
    global _host_class_registered, _host_wndproc_keepalive
    if _host_class_registered:
        return
    _host_wndproc_keepalive = WNDPROC(_host_wndproc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = _host_wndproc_keepalive
    wc.hInstance = kernel32.GetModuleHandleW(None)
    wc.lpszClassName = _RUNTIME_CLASS_NAME
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        err = ctypes.get_last_error()
        if err != 1410:
            raise OSError(err, "RegisterClassExW failed for WinCUAWakeRuntimeHost")
    _host_class_registered = True


class WakeRuntime:
    """Main-thread event loop connecting stdin events, Scene, Renderer, and Porthole."""

    def __init__(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        renderer_factory: Callable[..., Any] | None = None,
        scene_factory: Callable[..., Any] | None = None,
        cursor_guard: Any | None = None,
        porthole_enabled: bool | None = None,
        hidden_from_capture: bool = True,
        porthole_hidden_from_capture: bool = True,
        # time.monotonic() only ticks every 15.6 ms before Python 3.13: too coarse for animation.
        clock: Callable[[], float] = time.perf_counter,
        enable_signals: bool = True,
    ) -> None:
        self._stdin = stdin
        self._writer = ProtocolWriter(stdout)
        self._renderer_factory = renderer_factory or _default_renderer_factory
        self._scene_factory = scene_factory or _default_scene_factory
        self._cursor = cursor_guard if cursor_guard is not None else CursorGuard()
        if porthole_enabled is None:
            env_ph = os.environ.get("WINCUA_PORTHOLE", "1").strip().lower()
            porthole_enabled = env_ph not in ("0", "false", "off", "no")
        self._porthole_enabled = bool(porthole_enabled)
        self._hidden_from_capture = hidden_from_capture
        self._porthole_hidden_from_capture = porthole_hidden_from_capture
        self._clock = clock
        self._enable_signals = enable_signals
        raw_hide = os.environ.get("WINCUA_CURSOR_HIDE", "1").strip().lower()
        self._may_hide_cursor = raw_hide not in ("0", "false", "off", "no")

        self._wake_event = kernel32.CreateEventW(None, False, False, None)
        self._queue = EventQueue(wake_cb=self._signal_wake)
        self._raw_tracker = RawMoveTracker()

        self._host_hwnd: int | None = None
        self._monitors: list[Monitor] = []
        self._dark = True
        self._reduced_motion = False
        self._renderer: Any | None = None
        self._scene: Any | None = None
        self._porthole: Porthole | None = None

        self._mode = "idle"
        self._watch_hwnd: int | None = None
        self._running = True
        self._locked = False
        self._needs_rebuild = False
        self._rebuild_theme = False
        self._needs_redraw = True
        self._last_event_time = clock()
        self._scene_due: float | None = None
        self._last_had_cursor = False
        self._raw_input_on = False
        self._last_cursor_pos: tuple[int, int] = (0, 0)
        self._pending_user_moved = False
        self._reader_thread: threading.Thread | None = None
        self._renderer_failures = 0
        self._retry_at: float | None = None
        self._z_order_synced = False

    def _signal_wake(self) -> None:
        if self._wake_event:
            kernel32.SetEvent(self._wake_event)

    def _create_host_window(self) -> None:
        _ensure_host_class()
        hinst = kernel32.GetModuleHandleW(None)
        hwnd = user32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            _RUNTIME_CLASS_NAME,
            "",
            WS_POPUP,
            0, 0, 0, 0,
            None, None, hinst, None,
        )
        if not hwnd:
            raise OSError(ctypes.get_last_error(), "CreateWindowExW failed for runtime host")
        self._host_hwnd = int(hwnd)
        _host_runtimes[self._host_hwnd] = self

        try:
            wtsapi32.WTSRegisterSessionNotification(self._host_hwnd, NOTIFY_FOR_THIS_SESSION)
        except Exception:
            pass

    def _set_raw_input(self, on: bool) -> None:
        """Listen for physical mouse, pen, and touchpad motion only while the agent has control.

        A gaming mouse reports 1000 times a second, so listening while idle would cost real CPU.
        """
        if on == self._raw_input_on or not self._host_hwnd:
            return
        flags, target = (RIDEV_INPUTSINK, self._host_hwnd) if on else (RIDEV_REMOVE, None)
        devices = (RAWINPUTDEVICE * 3)(
            RAWINPUTDEVICE(HID_USAGE_PAGE_GENERIC, HID_USAGE_GENERIC_MOUSE, flags, target),
            RAWINPUTDEVICE(HID_USAGE_PAGE_DIGITIZER, HID_USAGE_DIGITIZER_TOUCH_PAD, flags, target),
            RAWINPUTDEVICE(HID_USAGE_PAGE_DIGITIZER, HID_USAGE_DIGITIZER_PEN, flags, target),
        )
        if not user32.RegisterRawInputDevices(devices, 3, ctypes.sizeof(RAWINPUTDEVICE)):
            logger.warning("RegisterRawInputDevices failed (err=%s)", ctypes.get_last_error())
            return
        self._raw_input_on = on
        self._raw_tracker.reset()
        self._pending_user_moved = False

    def _destroy_host_window(self) -> None:
        if self._host_hwnd:
            hwnd = self._host_hwnd
            _host_runtimes.pop(hwnd, None)
            try:
                wtsapi32.WTSUnRegisterSessionNotification(hwnd)
            except Exception:
                pass
            try:
                user32.DestroyWindow(hwnd)
            except Exception:
                pass
            self._host_hwnd = None

    def _handle_window_message(self, msg: int, wparam: int, lparam: int) -> int | None:
        if msg == WM_INPUT:
            self._handle_raw_input(lparam)
            return 0
        if msg in (WM_DISPLAYCHANGE, WM_DPICHANGED):
            self._needs_rebuild = True
            self._needs_redraw = True
            return 0
        if msg == WM_SETTINGCHANGE:
            self._rebuild_theme = True
            self._needs_redraw = True
            return 0
        if msg == WM_POWERBROADCAST:
            if wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                self._needs_rebuild = True
                self._needs_redraw = True
            return 1
        if msg == WM_WTSSESSION_CHANGE:
            if wparam == WTS_SESSION_LOCK:
                self._locked = True
                self._cursor.show()
            elif wparam == WTS_SESSION_UNLOCK:
                self._locked = False
                self._needs_rebuild = True
                self._needs_redraw = True
            return 0
        if msg == WM_DESTROY:
            return 0
        return None

    def _handle_raw_input(self, lparam: int) -> None:
        size = wintypes.UINT(0)
        hdr_size = ctypes.sizeof(RAWINPUTHEADER)
        if user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(size), hdr_size) != 0:
            return
        if size.value < hdr_size or size.value > 4096:
            return
        buf = (ctypes.c_ubyte * size.value)()
        copied = user32.GetRawInputData(lparam, RID_INPUT, buf, ctypes.byref(size), hdr_size)
        if copied == 0 or copied == 0xFFFFFFFF:
            return
        header = ctypes.cast(buf, ctypes.POINTER(RAWINPUTHEADER)).contents
        if not header.hDevice:
            return
        if header.dwType == RIM_TYPEMOUSE and size.value >= ctypes.sizeof(RAWINPUT):
            ri = ctypes.cast(buf, ctypes.POINTER(RAWINPUT)).contents
            is_abs = bool(ri.mouse.usFlags & MOUSE_MOVE_ABSOLUTE)
            if self._raw_tracker.feed(header.hDevice, is_abs, int(ri.mouse.lLastX), int(ri.mouse.lLastY)):
                self._pending_user_moved = True
        elif header.dwType == RIM_TYPEHID:
            # Touchpad and pen reports arrive here with a non-null device handle.
            self._pending_user_moved = True

    def _start_reader(self) -> None:
        stream = self._stdin
        if stream is None:
            # Explicitly open stdin fd as UTF-8 so non-ASCII window/action titles never fail.
            raw = getattr(sys.stdin, "buffer", None)
            if raw is None:
                stream = sys.stdin
            else:
                import io

                stream = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n")

        def _read_loop() -> None:
            try:
                for line in stream:
                    ev = parse_event_line(line)
                    if ev is not None:
                        self._queue.push(ev)
            except Exception as exc:
                logger.warning("stdin reader stopped: %s", exc)
            finally:
                self._queue.set_eof()

        t = threading.Thread(target=_read_loop, name="wake-stdin", daemon=True)
        self._reader_thread = t
        t.start()

    def _init_scene_and_renderer(self) -> None:
        self._monitors = get_monitors()
        self._dark = read_dark_theme()
        self._reduced_motion = read_reduced_motion()
        self._last_cursor_pos = get_cursor_pos()

        self._scene = self._scene_factory(
            self._monitors,
            reduced_motion=self._reduced_motion,
            dark=self._dark,
            cursor=self._last_cursor_pos,
        )
        self._renderer = self._renderer_factory(
            self._monitors, hidden_from_capture=self._hidden_from_capture
        )
        self._porthole = Porthole(
            self._monitors,
            on_stop=self._on_porthole_stop,
            dark=self._dark,
            reduced_motion=self._reduced_motion,
            hidden_from_capture=self._porthole_hidden_from_capture,
            enabled=self._porthole_enabled,
        )
        self._renderer_failures = 0

    def _rebuild(self, *, theme_only: bool = False) -> bool:
        now = self._clock()
        new_dark = read_dark_theme()
        new_reduced = read_reduced_motion()
        new_monitors = get_monitors()

        current = (self._dark, self._reduced_motion, self._monitors)
        if theme_only and (new_dark, new_reduced, new_monitors) == current:
            return True

        self._dark = new_dark
        self._reduced_motion = new_reduced
        self._monitors = new_monitors
        self._last_cursor_pos = get_cursor_pos()

        self._drop_renderer()
        try:
            self._scene = self._scene_factory(
                self._monitors,
                reduced_motion=self._reduced_motion,
                dark=self._dark,
                cursor=self._last_cursor_pos,
            )
            self._renderer = self._renderer_factory(
                self._monitors, hidden_from_capture=self._hidden_from_capture
            )
            if self._porthole is not None:
                self._porthole.set_theme(self._dark)
                self._porthole.set_reduced_motion(self._reduced_motion)
                self._porthole.set_monitors(self._monitors)
                if self._mode == "background" and self._watch_hwnd:
                    self._porthole.set_state(True, self._watch_hwnd, now)
                view, src = self._porthole.mapping
                self._scene.set_porthole(view, src)
            if self._mode in ("control", "background"):
                self._scene.handle({"t": "begin", "mode": self._mode}, now)
            elif self._mode == "hold":
                self._scene.handle({"t": "hold"}, now)
            if self._watch_hwnd is not None:
                self._scene.handle({"t": "watch", "hwnd": self._watch_hwnd}, now)
            self._needs_redraw = True
            return True
        except Exception as exc:
            logger.error("Failed to rebuild Wake renderer: %s", exc)
            return False

    def _drop_renderer(self) -> None:
        renderer, self._renderer = self._renderer, None
        if renderer is not None:
            try:
                renderer.close()
            except Exception:
                pass

    def _renderer_failed(self, now: float) -> bool:
        """Drop the renderer, give the pointer back, and schedule a rebuild. False = give up."""
        self._drop_renderer()
        self._cursor.show()
        if self._renderer_failures >= len(REBUILD_BACKOFF_S):
            return False
        self._retry_at = now + REBUILD_BACKOFF_S[self._renderer_failures]
        self._renderer_failures += 1
        return True

    def _on_porthole_stop(self) -> None:
        self._writer.send("stop")
        now = self._clock()
        self._mode = "idle"
        self._watch_hwnd = None
        if self._scene is not None:
            self._scene.handle({"t": "stop"}, now)
        if self._porthole is not None:
            self._porthole.set_state(False, None, now)
        self._apply_cursor(now)
        self._needs_redraw = True

    def _apply_cursor(self, now: float) -> None:
        # The time limit is a safety net: if the server goes quiet, the pointer comes back and
        # stays back until the next event.
        quiet = now - self._last_event_time >= CURSOR_HARD_LIMIT_S
        want_hidden = (
            self._may_hide_cursor
            and self._scene is not None
            and self._renderer is not None
            and not self._locked
            and not quiet
            and bool(self._scene.hides_cursor)
        )
        if want_hidden == self._cursor.is_hidden:
            return
        if want_hidden:
            self._cursor.hide()
        else:
            self._cursor.show()

    def _pump_messages(self) -> None:
        msg = wintypes.MSG()
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            if msg.message == 0x0012:  # WM_QUIT
                self._running = False
                return
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _process_events(self, now: float) -> bool:
        events, eof = self._queue.drain()
        if eof:
            self._running = False
            return False
        if not events:
            return False

        self._last_event_time = now
        for ev in events:
            t = ev.get("t")
            if t == "quit":
                self._running = False
                return False
            if t == "begin":
                mode = ev.get("mode")
                if mode in ("control", "background"):
                    if mode != self._mode and self._scene is not None:
                        # Raw input was off until now, so tell the scene where the pointer is.
                        self._last_cursor_pos = get_cursor_pos()
                        self._scene.user_moved(*map(float, self._last_cursor_pos), now)
                    self._mode = mode
            elif t == "end":
                self._mode = "idle"
            elif t == "hold":
                self._mode = "hold"
            elif t == "stop":
                self._mode = "idle"
                self._watch_hwnd = None
                self._cursor.show()
            elif t == "watch":
                hwnd = ev.get("hwnd")
                self._watch_hwnd = int(hwnd) if hwnd else None

            if self._scene is not None:
                self._scene.handle(ev, now)

        self._set_raw_input(self._mode == "control")
        if self._porthole is not None:
            if self._scene is not None:
                self._porthole.set_action_text(getattr(self._scene, "action_text", ""))
            bg_active = self._mode == "background" and self._watch_hwnd is not None
            was_visible = self._porthole.visible
            self._porthole.set_state(bg_active, self._watch_hwnd, now)
            if self._porthole.visible and not was_visible:
                self._z_order_synced = False

        self._needs_redraw = True
        return True

    def _keep_overlay_above_porthole(self) -> None:
        # The cursor and target outline for background work are drawn by the overlay, over the porthole.
        for hwnd in getattr(self._renderer, "hwnds", None) or ():
            user32.SetWindowPos(
                wintypes.HWND(int(hwnd)), HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            )

    def _sync_images(self) -> None:
        if self._scene is None or self._renderer is None:
            return
        images = self._scene.take_images()
        if images:
            for key, img in images.items():
                self._renderer.set_image(key, img)

    def _draw_step(self, now: float) -> tuple[float | None, float | None]:
        scene_wake: float | None = None
        porthole_wake: float | None = None

        if self._porthole is not None:
            mapping_changed, porthole_wake = self._porthole.tick(now)
            if self._scene is not None:
                self._porthole.set_action_text(getattr(self._scene, "action_text", ""))
                if mapping_changed:
                    view, src = self._porthole.mapping
                    self._scene.set_porthole(view, src)
                    self._needs_redraw = True
                    self._z_order_synced = False

        if self._scene is None or self._renderer is None or self._locked:
            self._scene_due = None
            self._apply_cursor(now)
            return None, porthole_wake

        # Draw whenever a time the scene asked for has come, even if the scene now reports that
        # nothing more will change. Otherwise the last frame of every animation goes missing.
        scene_wake = self._scene.next_wake(now)
        due = self._scene_due is not None and now >= self._scene_due
        should_draw = self._needs_redraw or due or scene_wake == 0

        if should_draw:
            frame = self._scene.frame(now)
            self._sync_images()
            self._renderer.draw(frame)
            self._renderer_failures = 0
            self._last_had_cursor = bool(frame.cursors)
            self._needs_redraw = False
            # Keep Wake overlay above the porthole when the porthole appears or moves.
            if self._porthole is not None and self._porthole.visible and not self._z_order_synced:
                self._keep_overlay_above_porthole()
                self._z_order_synced = True
            scene_wake = self._scene.next_wake(now)
            self._scene_due = None

        if self._scene_due is None and scene_wake is not None:
            self._scene_due = now + scene_wake

        self._apply_cursor(now)
        return (None if self._scene_due is None else max(0.0, self._scene_due - now)), porthole_wake

    def _shutdown(self) -> None:
        self._cursor.restore()
        if self._porthole is not None:
            try:
                self._porthole.close()
            except Exception:
                pass
            self._porthole = None
        self._drop_renderer()
        self._destroy_host_window()
        if self._wake_event:
            kernel32.CloseHandle(self._wake_event)
            self._wake_event = None

    def run(self) -> int:
        ensure_dpi_awareness()
        if self._enable_signals:
            def _handle_sig(_signum: int, _frame: Any) -> None:
                self._running = False
                self._signal_wake()

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, _handle_sig)
                except (ValueError, OSError):
                    pass

        try:
            self._create_host_window()
            try:
                self._init_scene_and_renderer()
            except Exception as exc:
                reason = f"renderer init failed: {exc}"[:200]
                logger.error("%s", reason)
                self._writer.send("failed", reason=reason)
                return 1

            self._writer.send("ready")
            self._start_reader()

            handles = (wintypes.HANDLE * 1)(self._wake_event)
            while self._running:
                now = self._clock()
                self._pump_messages()
                if not self._running:
                    break

                if self._pending_user_moved:
                    self._pending_user_moved = False
                    cx, cy = get_cursor_pos()
                    self._last_cursor_pos = (cx, cy)
                    if self._scene is not None:
                        self._scene.user_moved(float(cx), float(cy), now)
                        if self._last_had_cursor:
                            self._needs_redraw = True

                self._process_events(now)
                if not self._running:
                    break

                if self._retry_at is not None and now >= self._retry_at:
                    self._retry_at = None
                    self._needs_rebuild = True
                if (self._needs_rebuild or self._rebuild_theme) and not self._locked:
                    theme_only = self._rebuild_theme and not self._needs_rebuild
                    self._needs_rebuild = False
                    self._rebuild_theme = False
                    if not self._rebuild(theme_only=theme_only) and not self._renderer_failed(now):
                        self._writer.send("failed", reason="renderer rebuild failed repeatedly")
                        return 1

                try:
                    scene_wake, porthole_wake = self._draw_step(now)
                except Exception as exc:
                    logger.error("draw failed: %s", exc)
                    if not self._renderer_failed(now):
                        self._writer.send("failed", reason=f"renderer error: {exc}"[:200])
                        return 1
                    continue
                if self._retry_at is not None:
                    scene_wake = max(0.0, self._retry_at - now)

                cursor_deadline = (
                    (self._last_event_time + CURSOR_HARD_LIMIT_S)
                    if self._cursor.is_hidden
                    else None
                )
                wait_ms = compute_wait_ms(
                    scene_wake,
                    porthole_wake,
                    now,
                    cursor_deadline,
                )
                if wait_ms == 0:
                    if self._renderer is not None and hasattr(self._renderer, "wait_for_vsync"):
                        try:
                            self._renderer.wait_for_vsync(timeout_ms=16)
                        except Exception:
                            time.sleep(0.008)
                    else:
                        time.sleep(0.008)
                    continue

                timeout = INFINITE if wait_ms < 0 else wait_ms
                user32.MsgWaitForMultipleObjectsEx(
                    1, handles, timeout, QS_ALLINPUT, MWMO_INPUTAVAILABLE
                )
            return 0
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            logger.exception("Wake runtime crashed: %s", exc)
            self._writer.send("failed", reason=f"runtime crash: {exc}"[:200])
            return 1
        finally:
            self._shutdown()
