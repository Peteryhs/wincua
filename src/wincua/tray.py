"""Low-power, zero-polling native Win32 system tray host for wincua OAuth + Tailscale Funnel."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from .capture import prune_in_background
from .http_server import build_oauth_http_app, default_clients_path
from .win32 import _get_process_path, ensure_dpi_awareness, is_process_running, set_clipboard_text

logger = logging.getLogger("wincua.tray")

CREATE_NO_WINDOW = 0x08000000
_MUTEX_NAME = r"Local\WinCUATraySingleInstance"
_CLASS_NAME = "WinCUATrayWindow"
_ICON_ID = 1

# Win32 constants
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_NULL = 0x0000
WM_USER = 0x0400
WM_TRAY = WM_USER + 20
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002
NIIF_ERROR = 0x00000003

MF_STRING = 0x0000
MF_GRAYED = 0x0001
MF_SEPARATOR = 0x0800
TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080

DIB_RGB_COLORS = 0
BI_RGB = 0
ERROR_ALREADY_EXISTS = 183

# Menu command IDs
IDM_STATUS = 100
IDM_COPY_SECRET = 101
IDM_COPY_URL = 102
IDM_NEW_SECRET = 103
IDM_TOGGLE_SERVER = 104
IDM_QUIT = 105
IDM_SIGN_OUT = 106

# Win32 DLL bindings
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NotifyIconTimeoutOrVersion(ctypes.Union):
    _fields_ = [("uTimeout", wintypes.UINT), ("uVersion", wintypes.UINT)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("u", _NotifyIconTimeoutOrVersion),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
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


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


# Explicit prototypes for 64-bit / ARM64 safety
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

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
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
]
user32.TrackPopupMenu.restype = wintypes.UINT
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
user32.CreateIconIndirect.restype = wintypes.HICON
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int

gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
gdi32.CreateBitmap.restype = wintypes.HBITMAP
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def _default_log_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "wincua" / "tray.log"


def _configure_logging() -> None:
    log_path = _default_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=str(log_path),
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    except OSError:
        logging.basicConfig(level=logging.INFO)


def _create_circle_icon(r: int, g: int, b: int, size: int = 32) -> wintypes.HICON:
    """Create a 32x32 anti-aliased colored circle HICON with zero external deps."""
    buf = bytearray(size * size * 4)
    center = (size - 1) / 2.0
    radius = size * 0.42
    ring = radius - 2.0
    for y in range(size):
        for x in range(size):
            dist = math.hypot(x - center, y - center)
            # Soft 1px outer edge anti-aliasing
            alpha = max(0.0, min(1.0, radius + 0.5 - dist))
            if alpha <= 0.0:
                continue
            # Slight brighter inner fill vs darker subtle border
            shade = 0.72 if dist > ring else 1.0
            a = round(alpha * 255)
            idx = (y * size + x) * 4
            buf[idx] = round(b * shade * alpha)
            buf[idx + 1] = round(g * shade * alpha)
            buf[idx + 2] = round(r * shade * alpha)
            buf[idx + 3] = a

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    bits_ptr = ctypes.c_void_p()
    hdc = user32.GetDC(None)
    try:
        hbm_color = gdi32.CreateDIBSection(
            hdc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
    finally:
        user32.ReleaseDC(None, hdc)
    if not hbm_color or not bits_ptr.value:
        raise RuntimeError(f"CreateDIBSection failed (last_error={ctypes.get_last_error()})")

    hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)
    if not hbm_mask:
        gdi32.DeleteObject(hbm_color)
        raise RuntimeError(f"CreateBitmap failed (last_error={ctypes.get_last_error()})")

    try:
        ctypes.memmove(bits_ptr.value, bytes(buf), len(buf))
        info = ICONINFO(fIcon=True, xHotspot=0, yHotspot=0, hbmMask=hbm_mask, hbmColor=hbm_color)
        hicon = user32.CreateIconIndirect(ctypes.byref(info))
        if not hicon:
            raise RuntimeError(f"CreateIconIndirect failed (last_error={ctypes.get_last_error()})")
        return hicon
    finally:
        gdi32.DeleteObject(hbm_color)
        gdi32.DeleteObject(hbm_mask)


def _tailscale_exe() -> str:
    installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    return shutil.which("tailscale") or str(installed)


def detect_tailscale_url(wait_s: float = 0.0) -> str | None:
    """Return https://<Self.DNSName> once Tailscale is connected, or None if it isn't within wait_s."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            res = subprocess.run(
                [_tailscale_exe(), "status", "--json"],
                capture_output=True,
                encoding="utf-8",
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            data = json.loads(res.stdout) if res.returncode == 0 else {}
            dns = str((data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
            if dns and data.get("BackendState") == "Running":
                return f"https://{dns}"
        except Exception as exc:
            logger.warning("Failed to detect Tailscale URL: %s", exc)
        if time.monotonic() >= deadline:
            return None
        time.sleep(2.0)


_APPROVAL_URL = re.compile(r"https://login\.tailscale\.com/\S+")


def start_tailscale_funnel(port: int, timeout_s: float = 15.0) -> tuple[bool, str, subprocess.Popen[str] | None]:
    """Start Tailscale Funnel in background for the given local port.

    Until Funnel is approved for the tailnet, the command prints a link and waits. The link is opened
    and the still-running command returned: it turns Funnel on by itself once approved.
    """
    lines: list[str] = []
    try:
        proc = subprocess.Popen(
            [_tailscale_exe(), "funnel", "--bg", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError as exc:
        return False, str(exc), None
    reader = threading.Thread(target=lambda: lines.extend(iter(proc.stdout.readline, "")), daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout_s
    while True:
        done = proc.poll() is not None
        if done:
            reader.join(timeout=2.0)
        output = "".join(lines).strip()
        link = _APPROVAL_URL.search(output)
        if link:
            webbrowser.open(link.group())
            return False, "Approve Funnel on the Tailscale page that just opened.", None if done else proc
        if done:
            return proc.returncode == 0, output or f"exit code {proc.returncode}", None
        if time.monotonic() >= deadline:
            proc.kill()
            return False, output or "Tailscale did not respond", None
        time.sleep(0.05)


def stop_tailscale_funnel() -> None:
    """Reset Tailscale Funnel rules."""
    try:
        res = subprocess.run(
            [_tailscale_exe(), "funnel", "reset"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            logger.warning("tailscale funnel reset failed: %s", (res.stderr or res.stdout).strip())
    except Exception as exc:
        logger.warning("tailscale funnel reset error: %s", exc)


class _ServerController:
    """Owns the uvicorn OAuth HTTP server thread and optional Tailscale Funnel."""

    def __init__(
        self,
        *,
        public_url: str | None,
        host: str = "127.0.0.1",
        port: int = 8765,
        path: str = "/mcp",
        pair_ttl_s: float = 180.0,
        max_attempts: int = 5,
        extra_redirect_hosts: list[str] | None = None,
        manage_funnel: bool = True,
        clients_path: Path | None = None,
    ) -> None:
        # Without a fixed address, each start asks Tailscale for the current one.
        self._detect_url = public_url is None
        self.public_url = (public_url or f"http://{host}:{port}").rstrip("/")
        self.host = host
        self.port = port
        self.path = path
        self.pair_ttl_s = pair_ttl_s
        self.max_attempts = max_attempts
        self.extra_redirect_hosts = extra_redirect_hosts
        self.manage_funnel = manage_funnel
        self.clients_path = clients_path

        self._lock = threading.Lock()
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._provider: Any = None
        self._funnel_started = False
        self._funnel_pending: subprocess.Popen[str] | None = None

    @property
    def mcp_url(self) -> str:
        return f"{self.public_url}{self.path}"

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def provider(self) -> Any:
        with self._lock:
            return self._provider

    def status_text(self) -> str:
        prov = self.provider
        if not self.is_running or prov is None:
            return "Stopped"
        return str(prov.status_summary())

    def start(self) -> tuple[bool, str]:
        """Start uvicorn in a daemon thread (and optionally Tailscale Funnel)."""
        import uvicorn

        from .server import mcp

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True, "Already running"

            if self._detect_url:
                url = detect_tailscale_url()
                if url is None:
                    return False, "Tailscale isn't connected. Open it and sign in, then choose Start Server & Funnel here."
                self.public_url = url

            app, provider = build_oauth_http_app(
                mcp,
                public_url=self.public_url,
                path=self.path,
                pair_ttl_s=self.pair_ttl_s,
                max_attempts=self.max_attempts,
                extra_redirect_hosts=self.extra_redirect_hosts,
                clients_path=self.clients_path,
            )
            cfg = uvicorn.Config(
                app,
                host=self.host,
                port=self.port,
                log_level="warning",
                log_config=None,
                access_log=False,
            )
            server = uvicorn.Server(cfg)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            startup_err: list[BaseException] = []

            def _run() -> None:
                try:
                    server.run()
                except BaseException as exc:
                    startup_err.append(exc)
                    logger.exception("uvicorn server crashed")

            thread = threading.Thread(target=_run, name="wincua-uvicorn", daemon=True)
            self._server = server
            self._provider = provider
            self._thread = thread
            thread.start()

        deadline = time.monotonic() + 5.0
        bound = False
        while time.monotonic() < deadline:
            if startup_err or not thread.is_alive():
                break
            try:
                with socket.create_connection((self.host, self.port), timeout=0.15):
                    bound = True
                    break
            except OSError:
                time.sleep(0.05)

        if not bound:
            err_msg = str(startup_err[0]) if startup_err else f"Port {self.port} failed to bind"
            self.stop()
            return False, err_msg

        if self.manage_funnel:
            ok, msg, pending = start_tailscale_funnel(self.port)
            with self._lock:
                self._funnel_started = ok or pending is not None
                self._funnel_pending = pending
            if not ok:
                logger.warning("Tailscale Funnel is not on yet: %s", msg)
                return True, msg if "Approve" in msg else f"Server started locally, but Funnel failed: {msg}"
        logger.info("wincua server started on %s:%d (%s)", self.host, self.port, self.mcp_url)
        return True, "Running"

    def stop(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            funnel_started = self._funnel_started
            self._server = None
            self._thread = None
            self._provider = None
            self._funnel_started = False
            pending = self._funnel_pending
            self._funnel_pending = None

        if pending is not None and pending.poll() is None:
            pending.kill()
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        if funnel_started:
            stop_tailscale_funnel()
        logger.info("wincua server stopped")

    def reopen_pairing(self) -> str | None:
        prov = self.provider
        if not self.is_running or prov is None:
            return None
        return str(prov.reopen_pairing(pair_ttl_s=self.pair_ttl_s))


class _TrayApp:
    """Zero-polling Win32 message-loop system tray application."""

    def __init__(self, controller: _ServerController) -> None:
        self._controller = controller
        self._hwnd: wintypes.HWND | None = None
        self._icons: dict[str, wintypes.HICON] = {}
        self._taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc = WNDPROC(self._handle_message)
        self._nid = NOTIFYICONDATAW()

    def _pick_icon_key(self) -> str:
        if not self._controller.is_running:
            return "stopped"
        status = self._controller.status_text()
        if status == "Locked":
            return "locked"
        if status == "Pairing open":
            return "pairing"
        return "running"

    def _update_tray(self, *, action: int = NIM_MODIFY, title: str = "", info: str = "", flags: int = NIIF_INFO) -> None:
        if not self._hwnd:
            return
        status = self._controller.status_text()
        tip = f"wincua — {status}"[:127]
        self._nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        self._nid.hWnd = self._hwnd
        self._nid.uID = _ICON_ID
        self._nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | (NIF_INFO if info else 0)
        self._nid.uCallbackMessage = WM_TRAY
        self._nid.hIcon = self._icons[self._pick_icon_key()]
        self._nid.szTip = tip
        if info:
            self._nid.szInfoTitle = title[:63]
            self._nid.szInfo = info[:255]
            self._nid.dwInfoFlags = flags
        else:
            self._nid.szInfoTitle = ""
            self._nid.szInfo = ""
        shell32.Shell_NotifyIconW(action, ctypes.byref(self._nid))

    def _show_menu(self) -> None:
        assert self._hwnd is not None
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            running = self._controller.is_running
            prov = self._controller.provider
            pairing_open = bool(running and prov is not None and prov.is_pairing_open)
            status = self._controller.status_text()
            ttl_min = max(1, round(self._controller.pair_ttl_s / 60))

            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, IDM_STATUS, f"wincua: {status}")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(
                menu,
                MF_STRING | (0 if pairing_open else MF_GRAYED),
                IDM_COPY_SECRET,
                "Copy Pairing Secret",
            )
            user32.AppendMenuW(menu, MF_STRING, IDM_COPY_URL, "Copy MCP URL")
            user32.AppendMenuW(
                menu,
                MF_STRING | (0 if running else MF_GRAYED),
                IDM_NEW_SECRET,
                f"New Pairing Secret ({ttl_min} min)",
            )
            user32.AppendMenuW(
                menu,
                MF_STRING | (0 if running and prov is not None and prov.has_login else MF_GRAYED),
                IDM_SIGN_OUT,
                "Sign Out Gemini",
            )
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            toggle_label = "Stop Server && Funnel" if running else "Start Server && Funnel"
            user32.AppendMenuW(menu, MF_STRING, IDM_TOGGLE_SERVER, toggle_label)
            user32.AppendMenuW(menu, MF_STRING, IDM_QUIT, "Quit")

            pt = POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            cmd = user32.TrackPopupMenu(
                menu,
                TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
            if cmd:
                self._handle_command(int(cmd))
        finally:
            user32.DestroyMenu(menu)

    def _copy_secret(self, secret: str | None, *, header: str) -> None:
        if not secret:
            self._update_tray(title="wincua", info="Pairing window is closed. Click 'New Pairing Secret'.", flags=NIIF_WARNING)
            return
        try:
            set_clipboard_text(secret)
            self._update_tray(title=header, info="Pairing secret copied to clipboard.", flags=NIIF_INFO)
        except Exception as exc:
            logger.warning("Failed to copy pairing secret: %s", exc)
            self._update_tray(title="wincua", info="Failed to copy to clipboard.", flags=NIIF_ERROR)

    def _handle_command(self, cmd: int) -> None:
        if cmd == IDM_COPY_SECRET:
            prov = self._controller.provider
            secret = prov.pairing_secret if prov is not None else None
            self._copy_secret(secret, header="wincua")
        elif cmd == IDM_COPY_URL:
            try:
                set_clipboard_text(self._controller.mcp_url)
                self._update_tray(title="wincua", info=f"Copied {self._controller.mcp_url}", flags=NIIF_INFO)
            except Exception as exc:
                logger.warning("Failed to copy MCP URL: %s", exc)
        elif cmd == IDM_NEW_SECRET:
            secret = self._controller.reopen_pairing()
            self._copy_secret(secret, header="New pairing secret ready")
        elif cmd == IDM_SIGN_OUT:
            prov = self._controller.provider
            if prov is not None:
                prov.sign_out_all()
                self._update_tray(title="wincua", info="Signed out. Gemini has to pair again.", flags=NIIF_INFO)
        elif cmd == IDM_TOGGLE_SERVER:
            if self._controller.is_running:
                self._controller.stop()
                self._update_tray(title="wincua stopped", info="Server and Funnel stopped. Gemini stays paired for next time.", flags=NIIF_INFO)
            else:
                ok, msg = self._controller.start()
                if ok:
                    prov = self._controller.provider
                    secret = prov.pairing_secret if prov is not None else None
                    if secret and not prov.has_login:
                        try:
                            set_clipboard_text(secret)
                        except Exception:
                            pass
                    paired = prov is not None and prov.has_login
                    ready = "Running; Gemini is still paired." if paired else "Running; pairing secret copied."
                    note = ready if msg == "Running" else msg
                    self._update_tray(title="wincua started", info=note, flags=NIIF_INFO if msg == "Running" else NIIF_WARNING)
                else:
                    self._update_tray(title="wincua failed to start", info=msg, flags=NIIF_ERROR)
        elif cmd == IDM_QUIT:
            self._shutdown()

    def _handle_message(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_TRAY:
            event = lparam & 0xFFFF
            if event in (WM_RBUTTONUP, WM_LBUTTONUP, WM_CONTEXTMENU):
                self._show_menu()
            return 0
        if msg == WM_COMMAND:
            self._handle_command(wparam & 0xFFFF)
            return 0
        if msg == self._taskbar_created_msg:
            self._update_tray(action=NIM_ADD)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _shutdown(self) -> None:
        self._controller.stop()
        try:
            from .capture import delete_session_captures
            from .server import _overlay
            from .wake.client import set_pace_check, set_presenter

            delete_session_captures()
            _overlay.close()
            set_presenter(None)
            set_pace_check(None)
        except Exception:
            pass
        if self._hwnd:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            user32.DestroyWindow(self._hwnd)
            self._hwnd = None

    def run(self) -> int:
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW(
            cbSize=ctypes.sizeof(WNDCLASSEXW),
            style=0,
            lpfnWndProc=self._wndproc,
            cbClsExtra=0,
            cbWndExtra=0,
            hInstance=hinst,
            hIcon=None,
            hCursor=None,
            hbrBackground=None,
            lpszMenuName=None,
            lpszClassName=_CLASS_NAME,
            hIconSm=None,
        )
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise RuntimeError(f"RegisterClassExW failed (last_error={err})")

        hwnd = user32.CreateWindowExW(
            0, _CLASS_NAME, "wincua", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not hwnd:
            raise RuntimeError(f"CreateWindowExW failed (last_error={ctypes.get_last_error()})")
        self._hwnd = hwnd

        self._icons = {
            "pairing": _create_circle_icon(34, 197, 94),   # green
            "running": _create_circle_icon(59, 130, 246),  # blue
            "locked": _create_circle_icon(239, 68, 68),    # red
            "stopped": _create_circle_icon(100, 116, 139), # gray
        }

        try:
            self._update_tray(action=NIM_ADD)
            ok, msg = self._controller.start()
            if ok:
                prov = self._controller.provider
                if prov is not None and prov.pairing_secret and not prov.has_login:
                    try:
                        set_clipboard_text(prov.pairing_secret)
                    except Exception:
                        pass
                paired = prov is not None and prov.has_login
                info = (
                    f"Ready at {self._controller.mcp_url} — "
                    + ("Gemini is still paired." if paired else "pairing secret copied.")
                    if msg == "Running"
                    else msg
                )
                self._update_tray(
                    title="wincua",
                    info=info,
                    flags=NIIF_INFO if msg == "Running" else NIIF_WARNING,
                )
            else:
                self._update_tray(title="wincua failed to start", info=msg, flags=NIIF_ERROR)

            msg_struct = MSG()
            while user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg_struct))
                user32.DispatchMessageW(ctypes.byref(msg_struct))
            return 0
        finally:
            if self._hwnd:
                self._shutdown()
            for hicon in self._icons.values():
                user32.DestroyIcon(hicon)
            self._icons.clear()


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL


def _process_parents() -> dict[int, int]:
    """Map every process id to its parent's."""
    parents: dict[int, int] = {}
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
    try:
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return parents


def close_running_tray(timeout_s: float = 20.0) -> None:
    """Quit any tray running from this same Python folder, so an installer can replace its files."""
    here = Path(sys.executable).parent
    closing: set[int] = set()
    hwnd = None
    while hwnd := user32.FindWindowExW(None, hwnd, _CLASS_NAME, None):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if Path(_get_process_path(pid.value)).parent == here:
            closing.add(pid.value)
            user32.PostMessageW(hwnd, WM_COMMAND, IDM_QUIT, 0)

    # Its overlay helpers finish slightly later and hold the same files open.
    parents = _process_parents()
    grew = bool(closing)
    while grew:
        helpers = {pid for pid, parent in parents.items() if parent in closing} - closing
        closing |= helpers
        grew = bool(helpers)
    deadline = time.monotonic() + timeout_s
    while any(is_process_running(pid) and Path(_get_process_path(pid)).parent == here for pid in closing):
        if time.monotonic() >= deadline:
            logger.warning("wincua did not close within %.0f seconds.", timeout_s)
            return
        time.sleep(0.1)


def forget_logins() -> None:
    clients = default_clients_path()
    for path in (clients, clients.with_name("oauth_tokens.json")):
        path.unlink(missing_ok=True)


def _ensure_stdio_streams() -> None:
    """Guard against pythonw.exe leaving sys.stdout/sys.stderr as None."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    _ensure_stdio_streams()
    _configure_logging()
    parser = argparse.ArgumentParser(prog="wincua-tray")
    parser.add_argument("--public-url", default=os.environ.get("WINCUA_PUBLIC_URL"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--path", default="/mcp")
    parser.add_argument("--pair-ttl", type=float, default=180.0)
    parser.add_argument("--max-pair-attempts", type=int, default=5)
    parser.add_argument("--allow-redirect-host", action="append", default=None)
    parser.add_argument("--no-funnel", action="store_true")
    parser.add_argument("--wait-tailscale", type=float, default=0.0, help="seconds to wait for Tailscale at sign-in")
    parser.add_argument("--quit", action="store_true", help="close the running tray app and exit")
    parser.add_argument("--forget-logins", action="store_true", help="delete saved Gemini logins and exit")
    ns = parser.parse_args(argv)

    if ns.quit or ns.forget_logins:
        if ns.quit:
            close_running_tray()
        if ns.forget_logins:
            forget_logins()
        return

    ensure_dpi_awareness()
    prune_in_background()
    mutex = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if mutex and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(mutex)
        logger.info("wincua-tray already running; exiting duplicate instance.")
        return

    try:
        public_url = (ns.public_url or "").strip() or None
        if public_url is None and ns.no_funnel:
            public_url = detect_tailscale_url() or f"http://{ns.host}:{ns.port}"
        elif public_url is None and ns.wait_tailscale > 0:
            detect_tailscale_url(ns.wait_tailscale)

        controller = _ServerController(
            public_url=public_url,
            host=ns.host,
            port=ns.port,
            path=ns.path,
            pair_ttl_s=ns.pair_ttl,
            max_attempts=ns.max_pair_attempts,
            extra_redirect_hosts=ns.allow_redirect_host,
            manage_funnel=not ns.no_funnel,
            clients_path=default_clients_path(),
        )
        try:
            _TrayApp(controller).run()
        except Exception:
            logger.exception("wincua-tray fatal error")
            raise
    finally:
        if mutex:
            kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
