"""Non-blocking subprocess client and process-wide event hook for Wake."""

from __future__ import annotations

import atexit
import collections
import contextlib
import contextvars
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger("wincua.wake.client")

CREATE_NO_WINDOW = 0x08000000
READY_TIMEOUT_S = 4.0
RETRY_COOLDOWN_S = 600.0
QUIT_TIMEOUT_S = 0.8
MAX_QUEUE = 256
MAX_TEXT_LEN = 120
MAX_ACTION_LEN = 120

CRITICAL_EVENTS = frozenset({
    "begin",
    "idle",
    "end",
    "hold",
    "stop",
    "type_end",
    "watch",
    "quit",
})

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_WS_RE = re.compile(r"\s+")

_presenter: Callable[..., None] | None = None
_pace_active: Callable[[], bool] | None = None
_step_progress: contextvars.ContextVar[tuple[int, int] | None] = contextvars.ContextVar(
    "wincua_wake_step_progress", default=None
)

_quiet: contextvars.ContextVar[bool] = contextvars.ContextVar("wincua_wake_quiet", default=False)
_READING_EVENTS = frozenset({"look", "found", "action"})


def set_presenter(fn: Callable[..., None] | None) -> None:
    """Install the module-level event sink called by tools and actions."""
    global _presenter
    _presenter = fn


def set_pace_check(fn: Callable[[], bool] | None) -> None:
    """Install the predicate telling actions whether Wake is live and wants travel waits."""
    global _pace_active
    _pace_active = fn


def present(event_type: str, **fields: Any) -> None:
    """Send an event to the installed presenter. Cheap no-op when unset; never raises."""
    fn = _presenter
    if fn is None or (_quiet.get() and event_type in _READING_EVENTS):
        return
    try:
        fn(event_type, **fields)
    except Exception:
        pass


def should_pace() -> bool:
    """True when mouse actions should wait for Wake's cursor to arrive."""
    pace = os.environ.get("WINCUA_PACE", "natural").strip().lower()
    if pace == "fast":
        return False
    check = _pace_active
    if check is None:
        return False
    try:
        return bool(check())
    except Exception:
        return False


def is_listening() -> bool:
    return _presenter is not None


@contextlib.contextmanager
def quiet(on: bool = True) -> Iterator[None]:
    """Do not show reads made inside this block: repeated polls and lookups for another action."""
    token = _quiet.set(on)
    try:
        yield
    finally:
        _quiet.reset(token)


@contextlib.contextmanager
def step_progress(step: int | None, steps: int | None) -> Iterator[None]:
    """Attach 1-based run_steps progress to action events emitted inside this block."""
    token = _step_progress.set((step, steps) if step is not None and steps is not None else None)
    try:
        yield
    finally:
        _step_progress.reset(token)


def emit_action(text: str, *, step: int | None = None, steps: int | None = None) -> None:
    """Emit a sanitized single-line action description, inheriting run_steps progress."""
    if _presenter is None:
        return
    clean = sanitize_text(text, max_len=MAX_ACTION_LEN)
    if not clean:
        return
    if step is None or steps is None:
        prog = _step_progress.get()
        if prog is not None:
            step, steps = prog
    present("action", text=clean, step=step, steps=steps)


def sanitize_text(text: str | None, max_len: int = MAX_TEXT_LEN) -> str | None:
    """Strip control characters, collapse to one line, and trim to max_len."""
    if text is None:
        return None
    cleaned = _CONTROL_RE.sub(" ", str(text))
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)].rstrip() + "..."
    return cleaned


def rect_to_list(rect: Any) -> list[float] | None:
    """Convert a Rect or dict{x, y, width, height} into [x, y, w, h], or None."""
    if rect is None:
        return None
    if isinstance(rect, dict):
        try:
            return [
                float(rect["x"]),
                float(rect["y"]),
                float(rect["width"]),
                float(rect["height"]),
            ]
        except (KeyError, TypeError, ValueError):
            return None
    if isinstance(rect, (list, tuple)) and len(rect) == 4:
        try:
            return [float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])]
        except (TypeError, ValueError):
            return None
    try:
        return [float(rect.x), float(rect.y), float(rect.width), float(rect.height)]
    except AttributeError:
        return None


_KEY_LABELS = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "lctrl": "Ctrl",
    "rctrl": "Ctrl",
    "shift": "Shift",
    "lshift": "Shift",
    "rshift": "Shift",
    "alt": "Alt",
    "menu": "Alt",
    "lalt": "Alt",
    "ralt": "Alt",
    "win": "Win",
    "super": "Win",
    "meta": "Win",
    "lwin": "Win",
    "rwin": "Win",
    "enter": "Enter",
    "return": "Enter",
    "esc": "Esc",
    "escape": "Esc",
    "tab": "Tab",
    "space": "Space",
    "backspace": "Backspace",
    "bs": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PgUp",
    "pgup": "PgUp",
    "pagedown": "PgDn",
    "pgdn": "PgDn",
    "left": "Left",
    "right": "Right",
    "up": "Up",
    "down": "Down",
    "capslock": "CapsLock",
    "numlock": "NumLock",
    "scrolllock": "ScrollLock",
    "printscreen": "PrtSc",
    "prtsc": "PrtSc",
    "pause": "Pause",
}


def format_key_names(spec: str) -> list[str]:
    """Turn a key chord like 'ctrl+shift+s' into readable names like ['Ctrl', 'Shift', 'S']."""
    cleaned = str(spec or "").strip()
    if not cleaned:
        return []
    low = cleaned.lower()
    if low == "+":
        tokens = ["+"]
    elif low.endswith("++"):
        tokens = [t.strip() for t in low[:-2].split("+") if t.strip()] + ["+"]
    else:
        tokens = [t.strip() for t in low.split("+") if t.strip()]
    out: list[str] = []
    for tok in tokens:
        if tok in _KEY_LABELS:
            out.append(_KEY_LABELS[tok])
        elif len(tok) == 1:
            out.append(tok.upper())
        elif tok.startswith("f") and tok[1:].isdigit():
            out.append(tok.upper())
        else:
            out.append(tok.capitalize())
    return out


_FRIENDLY_EXE = {
    "msedge": "Edge",
    "chrome": "Chrome",
    "firefox": "Firefox",
    "code": "VS Code",
    "windowsterminal": "Terminal",
    "wt": "Terminal",
    "pwsh": "PowerShell",
    "powershell": "PowerShell",
    "cmd": "Command Prompt",
    "explorer": "Explorer",
    "notepad": "Notepad",
    "mspaint": "Paint",
    "calc": "Calculator",
    "winword": "Word",
    "excel": "Excel",
    "powerpnt": "PowerPoint",
    "outlook": "Outlook",
    "olk": "Outlook",
    "teams": "Teams",
    "ms-teams": "Teams",
    "systemsettings": "Settings",
    "applicationframehost": "App",
}


def friendly_app_name(hwnd: int | None) -> str:
    """Best-effort short human name for the window's app."""
    if not hwnd:
        return ""
    try:
        from . import win32 as _win32  # local import avoids import cycles
    except ImportError:
        from .. import win32 as _win32
    try:
        pid = _win32.get_window_pid(int(hwnd))
        exe = _win32._get_process_exe(pid) if pid else ""
        stem = os.path.splitext(exe)[0]
        if stem:
            low = stem.lower()
            if low in _FRIENDLY_EXE:
                return _FRIENDLY_EXE[low]
            return sanitize_text(stem, max_len=28) or ""
        title = _win32._get_window_title(int(hwnd))
        return sanitize_text(title, max_len=28) or ""
    except Exception:
        return ""


def _resolve_python_executable() -> str:
    """Pick a python interpreter suitable for running `python -m wincua.wake` without a console."""
    exe = Path(sys.executable)
    name = exe.name.lower()
    if name == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.exists():
            return str(sibling)
        return str(exe)
    if "python" in name:
        return str(exe)
    # GUI script wrappers (e.g. wincua-tray.exe) live alongside python.exe in Scripts/.
    for cand in (
        exe.with_name("python.exe"),
        Path(sys.prefix) / "Scripts" / "python.exe",
        Path(sys.prefix) / "python.exe",
        getattr(sys, "_base_executable", None),
    ):
        if cand and Path(cand).exists() and "python" in Path(cand).name.lower():
            return str(cand)
    return str(exe)


class WakeClient:
    """Manages the lazy Wake subprocess and non-blocking JSON-lines IPC."""

    def __init__(
        self,
        *,
        command: list[str] | None = None,
        ready_timeout_s: float = READY_TIMEOUT_S,
        retry_cooldown_s: float = RETRY_COOLDOWN_S,
        max_queue: int = MAX_QUEUE,
        on_stop: Callable[[], None] | None = None,
        on_failed: Callable[[], None] | None = None,
        register_atexit: bool = True,
    ) -> None:
        self._command = list(command) if command is not None else None
        self._ready_timeout_s = max(0.05, float(ready_timeout_s))
        self._retry_cooldown_s = max(0.0, float(retry_cooldown_s))
        self._max_queue = max(16, int(max_queue))
        self.on_stop = on_stop
        self.on_failed = on_failed

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: collections.deque[tuple[str, bytes]] = collections.deque()

        self._proc: subprocess.Popen[bytes] | None = None
        self._writer: threading.Thread | None = None
        self._reader: threading.Thread | None = None
        self._err_reader: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None

        self._state = "stopped"  # stopped | starting | ready | failed | closed
        self._generation = 0
        self._next_retry_at = 0.0
        self._failed_logged = False
        self._ready_event = threading.Event()
        self._stop_writer = False
        if register_atexit:
            atexit.register(self.close)

    @property
    def alive(self) -> bool:
        with self._lock:
            proc = self._proc
            return self._state in ("starting", "ready") and proc is not None and proc.poll() is None

    @property
    def ready(self) -> bool:
        with self._lock:
            proc = self._proc
            return self._state == "ready" and proc is not None and proc.poll() is None

    def _build_command(self) -> list[str]:
        if self._command is not None:
            return list(self._command)
        return [_resolve_python_executable(), "-m", "wincua.wake"]

    def start(self) -> bool:
        """Start the Wake child process lazily if allowed by cooldown. Never raises."""
        with self._lock:
            if self._state == "closed":
                return False
            if self._state in ("starting", "ready") and self._proc is not None and self._proc.poll() is None:
                return True
            if time.monotonic() < self._next_retry_at:
                return False

            self._generation += 1
            gen = self._generation
            self._state = "starting"
            self._stop_writer = False
            self._ready_event.clear()
            self._queue.clear()

        cmd = self._build_command()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                close_fds=True,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            )
        except Exception as exc:
            self._fail(gen, f"failed to launch Wake ({cmd[0]}): {exc}")
            return False

        with self._lock:
            if self._generation != gen or self._state == "closed":
                _kill_process(proc)
                return False
            self._proc = proc
            self._writer = threading.Thread(
                target=self._writer_loop, args=(gen, proc), name="wincua-wake-writer", daemon=True
            )
            self._reader = threading.Thread(
                target=self._reader_loop, args=(gen, proc), name="wincua-wake-reader", daemon=True
            )
            self._err_reader = threading.Thread(
                target=self._stderr_loop, args=(proc,), name="wincua-wake-stderr", daemon=True
            )
            self._watchdog = threading.Thread(
                target=self._ready_watchdog, args=(gen, proc), name="wincua-wake-watchdog", daemon=True
            )
            self._writer.start()
            self._reader.start()
            self._err_reader.start()
            self._watchdog.start()
        return True

    def send(self, event_type: str, **fields: Any) -> None:
        """Queue an event for Wake. Never blocks and never raises."""
        try:
            payload: dict[str, Any] = {"t": str(event_type)}
            for k, v in fields.items():
                if v is not None or k in ("rect", "text", "step", "steps", "hwnd"):
                    payload[k] = v
            raw = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        except Exception:
            return

        need_start = False
        with self._cond:
            if self._state == "closed":
                return
            if self._state in ("stopped", "failed"):
                if event_type in ("quit", "end", "idle", "hold", "stop", "type_end"):
                    return
                if event_type == "wait" and not fields.get("on", True):
                    return
                if time.monotonic() < self._next_retry_at:
                    return
                need_start = True

            if not need_start:
                self._enqueue_locked(event_type, raw)
                self._cond.notify()
                return

        if need_start and self.start():
            with self._cond:
                if self._state in ("starting", "ready"):
                    self._enqueue_locked(event_type, raw)
                    self._cond.notify()

    def _enqueue_locked(self, event_type: str, raw: bytes) -> None:
        if event_type == "stop":
            # Anything still queued happened before Escape; delivering it afterwards would
            # bring the overlay straight back.
            self._queue.clear()
            self._queue.append((event_type, raw))
            return
        if len(self._queue) >= self._max_queue:
            if event_type in CRITICAL_EVENTS:
                self._drop_oldest_cosmetic_locked()
            else:
                if not self._drop_oldest_cosmetic_locked():
                    return
        self._queue.append((event_type, raw))

    def _drop_oldest_cosmetic_locked(self) -> bool:
        for idx, (ev_type, _) in enumerate(self._queue):
            if ev_type not in CRITICAL_EVENTS:
                del self._queue[idx]
                return True
        return False

    def _writer_loop(self, gen: int, proc: subprocess.Popen[bytes]) -> None:
        pipe = proc.stdin
        if pipe is None:
            self._fail(gen, "Wake stdin pipe unavailable")
            return
        try:
            while True:
                with self._cond:
                    while not self._queue and not self._stop_writer and self._generation == gen:
                        self._cond.wait(timeout=0.5)
                    if self._generation != gen:
                        return
                    if not self._queue:
                        if self._stop_writer:
                            return
                        continue
                    _, raw = self._queue.popleft()
                pipe.write(raw)
                pipe.flush()
        except Exception as exc:
            with self._lock:
                if self._generation != gen or self._state == "closed":
                    return
            self._fail(gen, f"Wake stdin write failed: {exc}")

    def _reader_loop(self, gen: int, proc: subprocess.Popen[bytes]) -> None:
        pipe = proc.stdout
        if pipe is None:
            self._fail(gen, "Wake stdout pipe unavailable")
            return
        try:
            for raw_line in pipe:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                t = msg.get("t")
                if t == "ready":
                    with self._lock:
                        if self._generation != gen or self._state == "closed":
                            return
                        self._state = "ready"
                        self._failed_logged = False
                        self._ready_event.set()
                elif t == "stop":
                    cb = self.on_stop
                    if cb is not None:
                        try:
                            cb()
                        except Exception:
                            logger.exception("on_stop callback failed")
                elif t == "failed":
                    reason = str(msg.get("reason") or "reported failure")
                    self._fail(gen, f"Wake reported failure: {reason}")
                    return
        except Exception as exc:
            with self._lock:
                if self._generation != gen or self._state == "closed":
                    return
            self._fail(gen, f"Wake stdout read failed: {exc}")
            return

        with self._lock:
            if self._generation != gen or self._state in ("closed", "failed"):
                return
        self._fail(gen, f"Wake exited unexpectedly (code={proc.poll()})")

    def _stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        pipe = proc.stderr
        if pipe is None:
            return
        try:
            for raw_line in pipe:
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    logger.debug("wake: %s", line)
        except Exception:
            pass

    def _ready_watchdog(self, gen: int, proc: subprocess.Popen[bytes]) -> None:
        if self._ready_event.wait(timeout=self._ready_timeout_s):
            return
        with self._lock:
            if self._generation != gen or self._state != "starting":
                return
        self._fail(gen, f"Wake did not become ready within {self._ready_timeout_s:.1f}s")

    def _fail(self, gen: int, reason: str) -> None:
        notify = False
        log_msg = False
        proc: subprocess.Popen[bytes] | None = None
        with self._cond:
            if self._generation != gen or self._state in ("closed", "failed"):
                return
            self._state = "failed"
            self._stop_writer = True
            self._next_retry_at = time.monotonic() + self._retry_cooldown_s
            self._queue.clear()
            proc = self._proc
            self._proc = None
            self._ready_event.set()
            if not self._failed_logged:
                self._failed_logged = True
                log_msg = True
            notify = True
            self._cond.notify_all()

        if log_msg:
            logger.warning("%s; falling back to classic overlay", reason)
        if proc is not None:
            _kill_process(proc)
        if notify:
            cb = self.on_failed
            if cb is not None:
                try:
                    cb()
                except Exception:
                    logger.exception("on_failed callback failed")

    def close(self) -> None:
        """Send quit, wait briefly for exit, then terminate our child process."""
        with self._cond:
            if self._state == "closed":
                return
            self._state = "closed"
            self._stop_writer = True
            proc = self._proc
            self._proc = None
            self._queue.clear()
            # Sent by the writer thread: writing here could block for good on a hung child.
            self._queue.append(("quit", b'{"t":"quit"}\n'))
            self._ready_event.set()
            self._cond.notify_all()

        if proc is None:
            return
        try:
            proc.wait(timeout=QUIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        _kill_process(proc)


def _kill_process(proc: subprocess.Popen[bytes]) -> None:
    # Kill before closing stdin: closing waits for a write that is still blocked on the pipe.
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.5)
    except Exception:
        pass
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except Exception:
            pass
