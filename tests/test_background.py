"""Temporary captures, covered-window capture, and background mode.

The live tests use small private windows that never take focus.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import threading
import time
from collections.abc import Callable, Iterator
from ctypes import wintypes
from pathlib import Path

import pytest
from PIL import Image

from wincua import actions, background, capture, server, steps, uia, win32
from wincua.overlay import OverlayController

WS_POPUP_VISIBLE = 0x90000000
WS_CHILD_VISIBLE = 0x50000000
WS_VSCROLL = 0x00200000
WS_EX_TOPMOST_NOACTIVATE_TOOL = 0x08000000 | 0x80 | 0x8
SS_FILLED = 0x4
BS_AUTOCHECKBOX = 0x3
ES_MULTILINE = 0x4

_u32 = ctypes.WinDLL("user32")
_u32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    *[ctypes.c_int] * 4,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
_u32.CreateWindowExW.restype = wintypes.HWND
_u32.DestroyWindow.argtypes = [wintypes.HWND]


def _create(cls: str, text: str, style: int, x: int, y: int, w: int, h: int, parent=None) -> int:
    ex = 0 if parent else WS_EX_TOPMOST_NOACTIVATE_TOOL
    return _u32.CreateWindowExW(ex, cls, text, style, x, y, w, h, parent, None, None, None)


@pytest.fixture
def make_window() -> Iterator[Callable[[Callable[[], int]], int]]:
    """Build a window on its own thread, which keeps pumping messages until the test ends."""
    threads: list[tuple[threading.Thread, int]] = []

    def _make(build: Callable[[], int]) -> int:
        ready = threading.Event()
        out: dict[str, int] = {}

        def _run() -> None:
            hwnd = build()
            out["hwnd"], out["tid"] = hwnd, threading.get_native_id()
            ready.set()
            msg = wintypes.MSG()
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))
            _u32.DestroyWindow(hwnd)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        assert ready.wait(5) and out["hwnd"]
        threads.append((thread, out["tid"]))
        time.sleep(0.2)
        return out["hwnd"]

    win32.ensure_dpi_awareness()
    yield _make
    for thread, tid in reversed(threads):
        _u32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
        thread.join(5)


@pytest.fixture
def background_on(monkeypatch) -> Iterator[None]:
    """Background mode, with any real input or window switch treated as a failure."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("background mode touched the user's input or focus")

    monkeypatch.setattr(win32, "send_inputs", _forbidden)
    monkeypatch.setattr(background, "_forced", False)
    background.set_enabled(True)
    yield
    win32.block_input(False)


@pytest.fixture
def session_dir(tmp_path, monkeypatch) -> Iterator[Path]:
    """Use a private temp capture folder with a very short keep time."""
    folder = tmp_path / str(os.getpid())
    monkeypatch.delenv("WINCUA_CAPTURE_DIR", raising=False)
    monkeypatch.setenv("WINCUA_CAPTURE_KEEP_MINUTES", "0.005")
    monkeypatch.setattr(capture, "_SESSION_DIR", folder)
    yield folder
    if capture._cleanup_timer is not None:
        capture._cleanup_timer.cancel()


def _gone(path: Path, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return not path.exists()


# --- Temporary captures ---


def test_captures_deleted_once_idle_but_not_during_a_call(session_dir) -> None:
    img = Image.new("RGB", (50, 50), "red")
    with capture.captures_in_use():
        first = capture._save_capture(img)
        time.sleep(0.6)
        assert first.exists()
    # Another call before the quiet period ends keeps the file.
    with capture.captures_in_use():
        time.sleep(0.6)
        assert first.exists()
    assert _gone(first)
    assert not session_dir.exists()


def test_keep_zero_disables_deletion(session_dir, monkeypatch) -> None:
    monkeypatch.setenv("WINCUA_CAPTURE_KEEP_MINUTES", "0")
    with capture.captures_in_use():
        path = capture._save_capture(Image.new("RGB", (50, 50)))
    time.sleep(0.5)
    assert capture.delete_session_captures() == 0
    assert path.exists()


def test_custom_capture_folder_is_never_cleaned(session_dir, tmp_path, monkeypatch) -> None:
    mine = tmp_path / "mine"
    monkeypatch.setenv("WINCUA_CAPTURE_DIR", str(mine))
    with capture.captures_in_use():
        path = capture._save_capture(Image.new("RGB", (50, 50)))
    capture.delete_session_captures()
    time.sleep(0.5)
    assert path.exists()


def test_temp_captures_are_compact(session_dir) -> None:
    img = Image.effect_noise((600, 400), 40).convert("RGB")
    path = capture._save_capture(img)
    with Image.open(path) as saved:
        assert saved.mode == "P" and saved.size == img.size


def test_inline_capture_leaves_no_file(session_dir) -> None:
    meta, jpeg = capture.capture_to_file(
        region={"x": 0, "y": 0, "width": 60, "height": 40}, inline=True
    )
    assert jpeg and meta["path"] is None
    assert not session_dir.exists()


def test_leftovers_from_dead_sessions_are_removed(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(capture, "is_process_running", lambda pid: pid == 222)
    old = time.time() - 3 * 86400

    def _make(rel: str, *, aged: bool = False) -> Path:
        path = tmp_path / rel
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x")
        if aged:
            os.utime(path, (old, old))
        return path

    dead = _make("111/cap_00001.png")
    live_old = _make("222/cap_00001.png", aged=True)
    live_new = _make("222/cap_00002.png")
    foreign = _make("333/notes.txt")
    not_a_session = _make("keep/cap_00001.png", aged=True)

    assert capture.prune_captures(tmp_path) == 2
    assert not dead.parent.exists()
    assert not live_old.exists() and live_new.exists()
    assert foreign.exists() and not_a_session.exists()


def test_is_process_running() -> None:
    assert win32.is_process_running(os.getpid()) is True
    assert win32.is_process_running(0x7FFFFFFC) is False


# --- Covered windows ---


def test_covered_window_is_read_directly(make_window) -> None:
    hwnd = make_window(lambda: _create("STATIC", "HELLO " * 40, WS_POPUP_VISIBLE, 200, 200, 300, 200))
    clear = capture.grab(hwnd=hwnd)
    assert clear.source == "screen" and clear.note is None

    make_window(lambda: _create("STATIC", "", WS_POPUP_VISIBLE | SS_FILLED, 180, 180, 340, 240))
    covered = capture.grab(hwnd=hwnd)
    assert covered.source == "window" and covered.note
    assert covered.rect == clear.rect and covered.image.size == clear.image.size
    assert capture.thumbnail_diff(clear.image, covered.image) < 0.01

    on_top = capture.grab(hwnd=hwnd, source="screen")
    low, high = on_top.image.convert("L").getextrema()
    assert low == high  # only the cover is visible

    region = {"x": 10, "y": 10, "width": 100, "height": 50}
    part = capture.grab(hwnd=hwnd, region=region, coord_space="window")
    assert part.source == "window" and part.image.size == (100, 50)
    assert capture.thumbnail_diff(part.image, clear.image.crop((10, 10, 110, 60))) < 0.01


def test_unreadable_covered_window_says_so(monkeypatch) -> None:
    rect = win32.Rect(10, 10, 80, 60)
    monkeypatch.setattr(capture, "get_window_rect", lambda hwnd: rect)
    monkeypatch.setattr(capture, "is_window_covered", lambda hwnd, area: True)
    monkeypatch.setattr(capture, "print_window", lambda hwnd: None)
    shot = capture.grab(hwnd=1)
    assert shot.source == "screen" and "could not be read" in shot.note
    with pytest.raises(RuntimeError, match="window_capture_failed"):
        capture.grab(hwnd=1, source="window")

    monkeypatch.setattr(capture, "print_window", lambda hwnd: (bytes(80 * 60 * 4), rect))
    assert "single flat colour" in capture.grab(hwnd=1).note


def test_capture_rejects_bad_source() -> None:
    with pytest.raises(ValueError, match="Invalid source"):
        capture.grab(source="nope")
    with pytest.raises(ValueError, match="hwnd is required"):
        capture.grab(source="window")


# --- Background mode ---


def _form() -> int:
    top = _create("STATIC", "wincua-form", WS_POPUP_VISIBLE, 200, 200, 320, 260)
    _create("BUTTON", "Tick me", WS_CHILD_VISIBLE | BS_AUTOCHECKBOX, 10, 10, 200, 30, top)
    _create("EDIT", "", WS_CHILD_VISIBLE, 10, 50, 200, 30, top)
    lines = "\r\n".join(f"line {i}" for i in range(200))
    _create("EDIT", lines, WS_CHILD_VISIBLE | WS_VSCROLL | ES_MULTILINE, 10, 90, 280, 150, top)
    return top


def _elements(hwnd: int, role: str) -> list[dict]:
    return uia.get_ui_tree(hwnd, roles=[role], timeout_ms=8000)["elements"]


def test_background_actions_work_on_a_covered_window(make_window, background_on) -> None:
    hwnd = make_window(_form)
    make_window(lambda: _create("STATIC", "", WS_POPUP_VISIBLE | SS_FILLED, 180, 180, 360, 300))

    actions.click(element_id=_elements(hwnd, "CheckBox")[0]["id"])
    assert _elements(hwnd, "CheckBox")[0]["toggle_state"] == "on"

    field = _elements(hwnd, "Edit")[0]["id"]
    actions.type_text("first", element_id=field)
    with pytest.raises(ValueError, match="field_not_empty"):
        actions.type_text("second", element_id=field)
    actions.type_text("second", element_id=field, select_all=True)
    assert _elements(hwnd, "Edit")[0]["name"] == "second"  # unlabelled, so its text is its name

    assert win32.user32.GetForegroundWindow() != hwnd


def test_background_scroll(make_window, background_on) -> None:
    hwnd = make_window(_form)
    down = actions.scroll(delta_y=-3, hwnd=hwnd)
    assert down["changed"] is True and down["vertical_percent"] > 0
    lines = _elements(hwnd, "Edit")[1]["id"]
    up = actions.scroll(delta_y=10, element_id=lines)
    assert up["changed"] is True and up["vertical_percent"] == 0
    assert actions.scroll(delta_y=1, hwnd=hwnd)["changed"] is False
    with pytest.raises(ValueError, match="not_scrollable"):
        actions.scroll(delta_x=1, hwnd=hwnd)


def test_background_batch(make_window, background_on) -> None:
    hwnd = make_window(_form)
    overlay = OverlayController(enabled=False, esc_abort=False)
    try:
        res = asyncio.run(
            steps.run_steps(
                [
                    {"action": "focus_window"},
                    {"action": "click", "role": "CheckBox", "query": "Tick"},
                    {"action": "type_text", "role": "Edit", "text": "Peter"},
                    {"action": "wait_settled"},
                    {"action": "click_text", "text": "Tick me"},
                ],
                overlay,
                hwnd=hwnd,
            )
        )
    finally:
        overlay.close()
    assert res["failed_step_index"] == 4
    assert "background_unavailable" in res["error"]
    assert _elements(hwnd, "Edit")[0]["name"] == "Peter"


@pytest.mark.parametrize(
    "act",
    [
        lambda: actions.click(x=5, y=5),
        lambda: actions.click(element_id="e1", button="right"),
        lambda: actions.click(element_id="e1", clicks=2),
        lambda: actions.move(x=5, y=5),
        lambda: actions.type_text("x"),
        lambda: actions.type_text("x", element_id="e1", press_enter=True),
        lambda: actions.press_key("enter"),
        lambda: win32.send_mouse_click(5, 5),
        lambda: win32.send_unicode_text("x"),
        lambda: win32.send_key_chord("a"),
    ],
)
def test_background_refuses_real_input(background_on, act) -> None:
    with pytest.raises(RuntimeError, match="background_unavailable"):
        act()


def test_forced_background_cannot_be_turned_off(background_on) -> None:
    background.force()
    with pytest.raises(server.ToolError, match="background-only"):
        asyncio.run(server.background_mode(False))
    assert background.is_enabled()


def test_focus_is_given_back_unless_the_user_switched(monkeypatch) -> None:
    home, app = 10, 20
    state = {"front": home, "keys": 0}
    returned: list[int] = []

    def _focus(hwnd):
        returned.append(hwnd)
        state["front"] = hwnd

    monkeypatch.setattr(background, "_guard_home", None)
    monkeypatch.setattr(win32, "get_window_pid", lambda hwnd: hwnd * 100)
    monkeypatch.setattr(win32, "focus_window", _focus)

    class _User32:
        GetForegroundWindow = staticmethod(lambda: state["front"])
        GetAsyncKeyState = staticmethod(lambda vk: state["keys"])
        IsWindow = staticmethod(lambda hwnd: True)

    monkeypatch.setattr(win32, "user32", _User32)

    with background.keep_focus(app * 100, watch_s=0.4):
        state["front"] = app
        time.sleep(0.15)
    assert returned == [home]
    time.sleep(0.4)

    returned.clear()
    with background.keep_focus(app * 100, watch_s=0.4):
        state["keys"] = -0x8000
        time.sleep(0.1)
        state["front"] = app
        time.sleep(0.2)
    assert returned == []


def test_background_abort_lasts_until_the_agent_returns() -> None:
    overlay = OverlayController(enabled=False, esc_abort=False, abort_reset_s=0.05)
    try:
        overlay.trigger_abort(hold_s=60)
        time.sleep(0.1)
        with pytest.raises(RuntimeError, match="user_aborted"):
            overlay.check_aborted()
    finally:
        overlay.close()
