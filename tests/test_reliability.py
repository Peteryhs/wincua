"""Regression tests for cancellation, focus safety, UIA timeouts, settling, and clipboard restore.

Input and focus calls are stubbed, so nothing here touches the live desktop except the clipboard,
which is put back.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn
from PIL import Image, ImageDraw

from wincua import actions, capture, ocr, server, steps, uia, win32
from wincua.http_server import BearerAuthASGI, HostGuardASGI, OAuthResourceGateASGI
from wincua.overlay import OverlayController


@pytest.fixture
def overlay():
    ctrl = OverlayController(enabled=False, esc_abort=False)
    yield ctrl
    ctrl.close()


@pytest.fixture
def desktop(monkeypatch):
    """Record input instead of sending it. desktop.focused controls whether focusing works."""

    class Desktop:
        focused = True
        covered = False
        log: list[tuple] = []

        def names(self) -> list[str]:
            return [entry[0] for entry in self.log]

    d = Desktop()
    d.log = []

    def _focus(hwnd):
        d.log.append(("focus", hwnd))
        return {"hwnd": hwnd, "focused": d.focused, "uipi_warning": None}

    def _point_check(hwnd, x, y):
        if d.covered:
            raise RuntimeError("focus_failed: covered")

    monkeypatch.setattr(win32, "focus_window", _focus)
    monkeypatch.setattr(win32, "_wait_foreground", lambda hwnd, **k: d.focused)
    monkeypatch.setattr(win32, "require_point_in_window", _point_check)
    monkeypatch.setattr(win32, "send_inputs", lambda events: d.log.append(("input", list(events))))
    monkeypatch.setattr(
        win32,
        "list_windows",
        lambda flt=None, *a, **k: [{"hwnd": 222, "title": flt, "is_foreground": True}],
    )
    return d


# --- Escape stops input mid-way ---


def test_escape_stops_typing(desktop, overlay, monkeypatch) -> None:
    monkeypatch.setattr(server, "_overlay", overlay)
    text = "a" * 400
    timer = threading.Timer(0.2, overlay.trigger_abort)
    timer.start()
    with pytest.raises(server.ToolError, match="user_aborted"):
        asyncio.run(server.type_text(text))
    sent = len(desktop.log)
    assert 0 < sent < len(text) // 2
    time.sleep(0.1)
    assert len(desktop.log) == sent


def test_escape_stops_typing_in_batch(desktop, overlay) -> None:
    cancel = threading.Event()
    overlay.register_cancel_event(cancel)
    timer = threading.Timer(0.2, overlay.trigger_abort)
    timer.start()
    with pytest.raises(RuntimeError, match="user_aborted"):
        asyncio.run(
            steps.run_steps(
                [{"action": "type_text", "text": "a" * 400, "optional": True}],
                overlay,
                cancel_event=cancel,
            )
        )
    assert 0 < len(desktop.log) < 200


def test_cancel_during_key_repeat_releases_everything(desktop) -> None:
    cancel = threading.Event()
    threading.Timer(0.15, cancel.set).start()
    with win32.cancel_scope(cancel), pytest.raises(RuntimeError, match="input_cancelled"):
        win32.send_key_chord("ctrl+z", repeat=200)

    held: set[int] = set()
    presses = 0
    for _, events in desktop.log:
        for ev in events:
            if ev.ki.dwFlags & win32.KEYEVENTF_KEYUP:
                held.discard(ev.ki.wVk)
            else:
                held.add(ev.ki.wVk)
                presses += ev.ki.wVk == ord("Z")
    assert held == set()
    assert 0 < presses < 50


def test_cancelled_drag_does_not_drop_on_destination(desktop) -> None:
    cancel = threading.Event()
    threading.Timer(0.05, cancel.set).start()
    with win32.cancel_scope(cancel), pytest.raises(RuntimeError, match="input_cancelled"):
        win32.send_mouse_drag(0, 0, 1000, 0, steps=200)
    last = desktop.log[-1][1][0].mi
    assert last.dwFlags & win32.MOUSEEVENTF_LEFTUP
    assert last.dx < win32.normalize_screen_coords(1000, 0)[0]


def test_nothing_is_sent_when_already_cancelled(desktop) -> None:
    cancel = threading.Event()
    cancel.set()
    with win32.cancel_scope(cancel):
        for send in (
            lambda: win32.send_mouse_click(1, 1),
            lambda: win32.send_mouse_drag(1, 1, 5, 5),
            lambda: win32.send_mouse_scroll(1, 1, delta_y=1),
            lambda: win32.send_key_chord("a"),
            lambda: win32.send_unicode_text("a"),
        ):
            with pytest.raises(RuntimeError, match="input_cancelled"):
                send()
    assert desktop.log == []


# --- Input only reaches the intended window ---


def test_keyboard_input_withheld_when_focus_fails(desktop, overlay) -> None:
    desktop.focused = False
    with pytest.raises(RuntimeError, match="focus_failed"):
        actions.type_text("secret", hwnd=111)
    with pytest.raises(RuntimeError, match="focus_failed"):
        actions.press_key("enter", hwnd=111)
    res = asyncio.run(steps.run_steps([{"action": "type_text", "text": "x"}], overlay, hwnd=111))
    assert res["ok"] is False and "focus_failed" in res["error"]
    assert "input" not in desktop.names()


def test_click_allowed_when_target_is_visible_despite_failed_focus(desktop) -> None:
    desktop.focused = False
    actions.click(x=5, y=5, hwnd=111)
    assert "input" in desktop.names()

    desktop.log.clear()
    desktop.covered = True
    with pytest.raises(RuntimeError, match="focus_failed"):
        actions.click(x=5, y=5, hwnd=111)
    assert "input" not in desktop.names()


def test_focus_window_filter_switches_window_mid_batch(desktop, overlay) -> None:
    res = asyncio.run(
        steps.run_steps(
            [
                {"action": "focus_window", "filter": "Notepad"},
                {"action": "type_text", "text": "x"},
            ],
            overlay,
            hwnd=111,
        )
    )
    assert res["ok"] is True and res["hwnd"] == 222
    assert {entry[1] for entry in desktop.log if entry[0] == "focus"} == {222}

    # An explicit hwnd on the step still wins over the filter.
    res = asyncio.run(
        steps.run_steps([{"action": "focus_window", "filter": "Notepad", "hwnd": 333}], overlay)
    )
    assert res["hwnd"] == 333


def test_click_text_focuses_before_reading_the_screen(desktop, overlay, monkeypatch) -> None:
    rect = {"x": 10, "y": 10, "width": 20, "height": 10}

    async def _fake_ocr(**kwargs):
        desktop.log.append(("ocr",))
        word = {"text": "Save", "rect": rect, "screen_rect": rect}
        return {"lines": [{"text": "Save", "rect": rect, "words": [word]}]}

    monkeypatch.setattr(ocr, "ocr_target", _fake_ocr)
    res = asyncio.run(
        steps.run_steps([{"action": "click_text", "text": "Save", "clicks": "2"}], overlay, hwnd=111)
    )
    assert res["ok"] is True
    names = desktop.names()
    assert names.index("focus") < names.index("ocr") < names.index("input")


# --- UIA timeouts ---


def test_timed_out_uia_task_never_runs_later() -> None:
    worker = uia.UIAWorker()
    started, release = threading.Event(), threading.Event()
    ran: list[str] = []

    def _block() -> None:
        started.set()
        release.wait(10)

    blocker = threading.Thread(target=lambda: worker.submit(_block))
    blocker.start()
    assert started.wait(10)
    with pytest.raises(uia.UIATimeoutError, match="uia_timeout.*nothing happened"):
        worker.submit(lambda: ran.append("queued"), timeout=0.05)
    release.set()
    blocker.join(10)
    assert worker.submit(lambda: "alive", timeout=10) == "alive"
    assert ran == []


def test_timed_out_running_uia_task_stops_before_acting() -> None:
    worker = uia.UIAWorker()
    worker.submit(lambda: None)
    release = threading.Event()
    acted: list[str] = []

    def _slow_lookup_then_act() -> None:
        release.wait(10)
        worker._check_live()
        acted.append("clicked")

    with pytest.raises(uia.UIATimeoutError, match="may still take effect"):
        worker.submit(_slow_lookup_then_act, timeout=0.1)
    release.set()
    assert worker.submit(lambda: "alive", timeout=10) == "alive"
    assert acted == []


# --- Rejected HTTP requests ---


def test_rejected_posts_get_a_response_not_a_reset() -> None:
    async def _inner(scope, receive, send):
        raise AssertionError("rejected request reached the app")

    class _Provider:
        async def load_access_token(self, token):
            return None

    cases = [
        (BearerAuthASGI(_inner, token="x"), 401),
        (HostGuardASGI(_inner, ["example.com"]), 421),
        (OAuthResourceGateASGI(_inner, _Provider(), "http://meta", "http://res"), 401),
    ]
    for app, expected in cases:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        srv = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
        )
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not srv.started and time.monotonic() < deadline:
                time.sleep(0.02)
            for i in range(60):
                body = b"{}" if i % 2 else b"x" * 200_000
                req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=body)
                with pytest.raises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(req, timeout=5)
                assert err.value.code == expected
        finally:
            srv.should_exit = True
            thread.join(5)


# --- wait_settled ---


def _frames(monkeypatch, draw) -> None:
    count = iter(range(10_000))

    def _grab(**kwargs):
        img = Image.new("RGB", (2880, 1800), "white")
        draw(ImageDraw.Draw(img), next(count))
        return img, win32.Rect(100, 50, 2880, 1800)

    monkeypatch.setattr(capture, "grab_image", _grab)


def test_wait_settled_notices_small_spinner(monkeypatch) -> None:
    def _spinner(d, i):
        d.arc((900, 500, 932, 532), i * 40, i * 40 + 90, fill=(0, 90, 200), width=4)

    _frames(monkeypatch, _spinner)
    res = capture.wait_settled(quiet_ms=150, timeout_ms=700, poll_ms=20)
    assert res["settled"] is False
    box = res["last_change_rect"]
    assert 1000 <= box["x"] <= 1032 and 550 <= box["y"] <= 582


def test_wait_settled_ignores_blinking_caret(monkeypatch) -> None:
    def _caret(d, i):
        if i % 2:
            d.rectangle((400, 300, 401, 340), fill="black")

    _frames(monkeypatch, _caret)
    assert capture.wait_settled(quiet_ms=150, timeout_ms=3000, poll_ms=20)["settled"] is True


# --- Keys, clipboard, captures, annotations ---


@pytest.mark.parametrize("char", ["?", "+", "!", "/", "a", ";"])
def test_symbol_keys_keep_their_shift(char: str) -> None:
    packed = win32.user32.VkKeyScanW(char)
    if packed == -1:
        pytest.skip(f"{char!r} is not on this keyboard layout")
    mods, vk = win32.parse_key_chord(char)
    assert vk == packed & 0xFF
    assert (win32.VK_SHIFT in mods) is bool((packed >> 8) & 1)
    # Never press Shift twice.
    assert win32.parse_key_chord(f"shift+{char}")[0].count(win32.VK_SHIFT) == 1


def test_paste_restores_image_clipboard(desktop) -> None:
    original, complete = win32.snapshot_clipboard()
    if not complete:
        pytest.skip("clipboard holds content that this test could not put back")
    header = (40).to_bytes(4, "little") + (2).to_bytes(4, "little") * 2
    header += (1).to_bytes(2, "little") + (32).to_bytes(2, "little") + bytes(24)
    dib = header + bytes(range(16))
    html = win32.user32.RegisterClipboardFormatW("HTML Format")
    try:
        win32._replace_clipboard([(win32.CF_DIB, dib), (html, b"<b>hi</b>\0")])
        assert win32.paste_text("temporary") is True
        after = dict(win32.snapshot_clipboard()[0])
        assert after[win32.CF_DIB][: len(dib)] == dib
        assert after[html].startswith(b"<b>hi</b>")
        assert win32.CF_UNICODETEXT not in after
    finally:
        win32._replace_clipboard(original)


def test_annotate_list_works_in_batch(overlay) -> None:
    res = asyncio.run(steps.run_steps([{"action": "annotate", "kind": "list"}], overlay))
    assert res["ok"] is True
    assert res["results"][0]["result"]["annotations"] == []
