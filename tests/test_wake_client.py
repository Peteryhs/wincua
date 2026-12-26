"""Tests for WakeClient, OverlayController Wake mode, and tool event integration."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from wincua import actions, capture, ocr, steps, win32
from wincua.overlay import OverlayController
from wincua.wake import client as wake_client
from wincua.wake.client import WakeClient


def _write_fake_wake(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_wake.py"
    script.write_text(body, encoding="utf-8")
    return script


def _wait_until(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_client_startup_stop_and_close(tmp_path: Path) -> None:
    log_path = tmp_path / "events.jsonl"
    script = _write_fake_wake(
        tmp_path,
        f"""
import json, sys
print(json.dumps({{"t": "ready"}}), flush=True)
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    for line in sys.stdin:
        fh.write(line)
        fh.flush()
        msg = json.loads(line)
        if msg.get("t") == "ping_stop":
            print(json.dumps({{"t": "stop"}}), flush=True)
        if msg.get("t") == "quit":
            break
""",
    )
    stopped = threading.Event()
    failed = threading.Event()
    c = WakeClient(
        command=[sys.executable, str(script)],
        ready_timeout_s=3.0,
        on_stop=stopped.set,
        on_failed=failed.set,
        register_atexit=False,
    )
    try:
        # Idle/end before start should not spawn a process.
        c.send("idle")
        assert c.alive is False

        c.send("begin", mode="control")
        assert _wait_until(lambda: c.ready)
        c.send("ping_stop")
        assert stopped.wait(timeout=3.0)
        assert not failed.is_set()
    finally:
        proc = c._proc
        c.close()

    assert proc is not None
    assert proc.poll() is not None
    assert c.alive is False
    lines = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    types = [m["t"] for m in lines]
    assert "begin" in types and "quit" in types


def test_client_never_blocks_when_child_ignores_stdin(tmp_path: Path) -> None:
    script = _write_fake_wake(
        tmp_path,
        """
import json, time
print(json.dumps({"t": "ready"}), flush=True)
time.sleep(10)
""",
    )
    c = WakeClient(
        command=[sys.executable, str(script)],
        ready_timeout_s=3.0,
        max_queue=32,
        register_atexit=False,
    )
    try:
        c.send("begin", mode="control")
        assert _wait_until(lambda: c.ready)
        t0 = time.monotonic()
        for i in range(500):
            c.send("intent", kind="move", x=i, y=i, rect=None, travel_ms=0)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"send() blocked for {elapsed:.2f}s"
    finally:
        c.close()


def test_queue_priority_drops_cosmetic_and_stop_jumps_queue() -> None:
    c = WakeClient(max_queue=20, register_atexit=False)
    try:
        with c._cond:
            c._state = "ready"
            for i in range(18):
                c._enqueue_locked("intent", f'{{"t":"intent","i":{i}}}\n'.encode())
            c._enqueue_locked("begin", b'{"t":"begin"}\n')
            c._enqueue_locked("type_end", b'{"t":"type_end"}\n')
            # Queue is now full (20). Critical event must evict cosmetic, not critical.
            c._enqueue_locked("watch", b'{"t":"watch","hwnd":1}\n')
            types = [t for t, _ in c._queue]
        assert "begin" in types
        assert "type_end" in types
        assert "watch" in types
        assert types.count("intent") == 17
        # Whatever was queued before Escape must not play after it.
        c.send("stop")
        c.send("begin", mode="control")
        assert [t for t, _ in c._queue] == ["stop", "begin"]
    finally:
        c.close()


def test_failed_and_crash_do_not_restart_loop(tmp_path: Path) -> None:
    starts_path = tmp_path / "starts.txt"
    script = _write_fake_wake(
        tmp_path,
        f"""
import json
with open({str(starts_path)!r}, "a", encoding="utf-8") as fh:
    fh.write("start\\n")
print(json.dumps({{"t": "failed", "reason": "no gpu"}}), flush=True)
""",
    )
    failed = threading.Event()
    c = WakeClient(
        command=[sys.executable, str(script)],
        ready_timeout_s=2.0,
        retry_cooldown_s=600.0,
        on_failed=failed.set,
        register_atexit=False,
    )
    try:
        c.send("begin", mode="control")
        assert failed.wait(timeout=3.0)
        assert c.alive is False
        # Repeated sends during cooldown must not restart the child.
        for _ in range(5):
            c.send("begin", mode="control")
        time.sleep(0.15)
        assert len(starts_path.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        c.close()


def test_ready_timeout_triggers_failed(tmp_path: Path) -> None:
    script = _write_fake_wake(tmp_path, "import time\ntime.sleep(10)\n")
    failed = threading.Event()
    c = WakeClient(
        command=[sys.executable, str(script)],
        ready_timeout_s=0.2,
        retry_cooldown_s=600.0,
        on_failed=failed.set,
        register_atexit=False,
    )
    try:
        c.send("begin", mode="control")
        assert failed.wait(timeout=3.0)
        assert c.alive is False
    finally:
        c.close()


def test_ready_fallback_switches_overlay_to_classic(monkeypatch) -> None:
    class FakeWake:
        ready = True
        on_stop = None
        on_failed = None

        def __init__(self) -> None:
            self.events: list[tuple[str, dict[str, Any]]] = []

        def send(self, event_type: str, **fields: Any) -> None:
            self.events.append((event_type, fields))

        def close(self) -> None:
            pass

    fake = FakeWake()
    ctrl = OverlayController(enabled=True, idle_timeout_s=5.0, esc_abort=False, ui_mode="wake", wake_client=fake)
    try:
        ctrl.begin_activity()
        assert _wait_until(lambda: ctrl.is_visible)
        assert ctrl.hwnds == []
        assert any(t == "begin" and f.get("mode") == "control" for t, f in fake.events)

        # Runtime fallback to classic mid-activity creates the classic border surfaces.
        ctrl._on_wake_failed()
        assert _wait_until(lambda: len(ctrl.hwnds) >= 1, timeout=3.0)
        assert _wait_until(lambda: ctrl.is_visible, timeout=3.0)
        assert ctrl._ui_mode == "classic"
    finally:
        ctrl.end_activity()
        ctrl.close()


def test_overlay_wake_mode_hold_stop_and_no_windows() -> None:
    class FakeWake:
        ready = True
        on_stop = None
        on_failed = None

        def __init__(self) -> None:
            self.events: list[tuple[str, dict[str, Any]]] = []

        def send(self, event_type: str, **fields: Any) -> None:
            self.events.append((event_type, fields))

        def close(self) -> None:
            pass

    fake = FakeWake()
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.15, esc_abort=False, ui_mode="wake", wake_client=fake)
    try:
        ctrl.begin_activity()
        assert _wait_until(lambda: ctrl.is_visible)
        assert ctrl.hwnds == []
        ctrl.end_activity()
        assert _wait_until(lambda: not ctrl.is_visible, timeout=2.0)
        types = [t for t, _ in fake.events]
        assert "begin" in types and "idle" in types and "end" in types

        fake.events.clear()
        cancel = threading.Event()
        ctrl.register_cancel_event(cancel)
        ctrl.trigger_abort()
        assert cancel.is_set()
        assert fake.events[0][0] == "stop"
    finally:
        ctrl.close()


@pytest.fixture
def event_log(monkeypatch):
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setenv("WINCUA_PACE", "natural")
    wake_client.set_presenter(lambda t, **kw: events.append((t, kw)))
    wake_client.set_pace_check(lambda: True)
    try:
        yield events
    finally:
        wake_client.set_presenter(None)
        wake_client.set_pace_check(None)


@pytest.fixture
def fake_desktop(monkeypatch):
    log: list[tuple[str, Any]] = []
    monkeypatch.setattr(win32, "get_cursor_pos", lambda: (0, 0))
    monkeypatch.setattr(win32, "focus_window", lambda hwnd: {"hwnd": hwnd, "focused": True, "uipi_warning": None})
    monkeypatch.setattr(win32, "focus_for_keyboard", lambda hwnd: {"hwnd": hwnd, "focused": True, "uipi_warning": None})
    monkeypatch.setattr(win32, "require_foreground", lambda hwnd, **k: log.append(("require_fg", hwnd)))
    monkeypatch.setattr(win32, "require_point_in_window", lambda hwnd, x, y: log.append(("require_pt", hwnd)))
    monkeypatch.setattr(win32, "send_mouse_click", lambda x, y, **k: log.append(("click", x, y)))
    monkeypatch.setattr(win32, "send_mouse_scroll", lambda x, y, **k: log.append(("scroll", x, y)))
    monkeypatch.setattr(win32, "send_unicode_text", lambda text, **k: log.append(("type", len(text))))
    monkeypatch.setattr(win32, "send_key_chord", lambda key, **k: log.append(("key", key)))
    return log


def test_event_order_for_click_type_scroll_ocr_and_steps(event_log, fake_desktop, monkeypatch) -> None:
    # Click emits say, action, intent, then press.
    actions.click(x=400, y=300, tell_user="Opening\nmenu\x07")
    types = [t for t, _ in event_log]
    assert types.index("say") < types.index("action") < types.index("intent") < types.index("press")
    say_msg = dict(event_log)["say"]["text"]
    assert "\n" not in say_msg and "\x07" not in say_msg
    assert say_msg == "Opening menu"

    # Typing never leaks the text content, and emits type_end even on error.
    secret = "SuperSecretPassword123!"
    event_log.clear()
    actions.type_text(secret)
    blob = json.dumps(event_log)
    assert secret not in blob
    types = [t for t, _ in event_log]
    assert types.index("type") < types.index("type_end")

    event_log.clear()
    def _boom(text, **k):
        raise RuntimeError("send failed")
    monkeypatch.setattr(win32, "send_unicode_text", _boom)
    with pytest.raises(RuntimeError, match="send failed"):
        actions.type_text(secret)
    assert secret not in json.dumps(event_log)
    assert "type_end" in [t for t, _ in event_log]

    # Scroll emits scroll event and wait true/false around diff capture.
    event_log.clear()
    img = Image.new("RGB", (20, 20), "white")
    monkeypatch.setattr(capture, "grab_image", lambda **k: (img, win32.Rect(0, 0, 20, 20)))
    monkeypatch.setattr(actions._uia, "element_from_point", lambda x, y: None)
    actions.scroll(delta_y=-3, x=100, y=100)
    stypes = [t for t, _ in event_log]
    assert "intent" in stypes and "scroll" in stypes
    waits = [f["on"] for t, f in event_log if t == "wait"]
    assert waits == [True, False]

    # OCR emits look then found.
    event_log.clear()
    rect = {"x": 10, "y": 20, "width": 30, "height": 12}
    monkeypatch.setattr(ocr, "grab", lambda **k: capture.Shot(img, win32.Rect(0, 0, 100, 100), "screen", "screen"))
    async def _fake_ocr_image(*a, **k):
        return {"text": "Hello", "width": 100, "height": 100, "lines": [{"text": "Hello", "rect": rect, "screen_rect": rect, "words": [{"text": "Hello", "rect": rect, "screen_rect": rect}]}]}
    monkeypatch.setattr(ocr, "ocr_image", _fake_ocr_image)
    asyncio.run(ocr.ocr_target())
    otypes = [t for t, _ in event_log]
    assert otypes.index("look") < otypes.index("found")

    # run_steps includes step/steps progress and clears it afterwards.
    event_log.clear()
    ctrl = OverlayController(enabled=False, esc_abort=False)
    try:
        res = asyncio.run(
            steps.run_steps(
                [{"action": "click", "x": 10, "y": 10}, {"action": "press_key", "key": "ctrl+s"}],
                ctrl,
                tell_user="Saving file",
            )
        )
    finally:
        ctrl.close()
    assert res["ok"] is True
    step_events = [f for t, f in event_log if t == "action" and f.get("step") is not None]
    assert any(f["step"] == 1 and f["steps"] == 2 for f in step_events)
    assert any(f["step"] == 2 and f["steps"] == 2 for f in step_events)
    assert event_log[-1][0] == "action"
    assert event_log[-1][1]["step"] is None and event_log[-1][1]["steps"] is None


def test_close_is_quick_when_child_never_reads(tmp_path: Path) -> None:
    script = _write_fake_wake(
        tmp_path, 'import time\nprint(\'{"t":"ready"}\', flush=True)\ntime.sleep(60)\n'
    )
    c = WakeClient(command=[sys.executable, str(script)], register_atexit=False)
    assert c.start()
    assert _wait_until(lambda: c.ready)
    for _ in range(40):
        c.send("found", kind="ocr", rects=[[1, 2, 3, 4]] * 160)  # far more than the pipe holds
    time.sleep(0.2)
    proc = c._proc
    t0 = time.monotonic()
    c.close()
    assert time.monotonic() - t0 < 3.0
    assert proc.poll() is not None


def test_background_session_stays_open_between_calls() -> None:
    class FakeWake:
        ready = True
        on_stop = on_failed = None

        def __init__(self) -> None:
            self.types: list[str] = []

        def send(self, event_type: str, **fields: Any) -> None:
            self.types.append(event_type)

        def close(self) -> None:
            pass

    fake = FakeWake()
    ctrl = OverlayController(enabled=True, idle_timeout_s=0.4, esc_abort=False, ui_mode="wake", wake_client=fake)
    try:
        for _ in range(3):
            ctrl.begin_background_activity()
            ctrl.end_background_activity()
            time.sleep(0.05)
        assert fake.types == ["begin"] * 3
        assert not ctrl.is_visible
        assert _wait_until(lambda: "end" in fake.types)
        assert fake.types == ["begin"] * 3 + ["watch", "end"]
    finally:
        ctrl.close()


def test_field_contents_are_never_shown_as_its_name(event_log, fake_desktop, monkeypatch) -> None:
    # An unlabelled field reports what is typed in it as its name.
    info = {
        "id": "e1", "hwnd": 5, "role": "Edit", "name": "hunter2-secret",
        "rect": {"x": 10, "y": 10, "width": 90, "height": 20}, "center": {"x": 55, "y": 20},
    }
    monkeypatch.setattr(actions._uia, "resolve_element", lambda *a, **k: info)
    monkeypatch.setattr(actions._uia, "element_label", lambda eid: "")
    actions.click(element_id="e1")
    actions.type_text("abc", element_id="e1")
    assert "hunter2" not in json.dumps(event_log)
    monkeypatch.setattr(actions._uia, "element_label", lambda eid: "Password")
    actions.click(element_id="e1")
    assert 'Click "Password"' in [f.get("text") for t, f in event_log if t == "action"][-1]


def test_quiet_hides_reads_but_not_actions(event_log) -> None:
    with wake_client.quiet():
        wake_client.present("look", kind="ocr", rect=None)
        wake_client.emit_action("Read text")
        wake_client.present("watch", hwnd=1)
    wake_client.present("look", kind="ocr", rect=None)
    assert [t for t, _ in event_log] == ["watch", "look"]


def test_escape_during_travel_wait_sends_no_click(event_log, fake_desktop) -> None:
    cancel = threading.Event()
    threading.Timer(0.03, cancel.set).start()
    with win32.cancel_scope(cancel), pytest.raises(RuntimeError, match="input_cancelled"):
        actions.click(x=1200, y=900)
    assert not any(entry[0] == "click" for entry in fake_desktop)
    assert not any(t == "press" for t, _ in event_log)


def test_target_checks_run_after_travel_wait(event_log, fake_desktop, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(win32, "focus_window", lambda hwnd: {"hwnd": hwnd, "focused": False, "uipi_warning": None})

    def _point_check(hwnd, x, y):
        calls.append("check")
        if len(calls) >= 2:
            raise RuntimeError("focus_failed: changed during wait")

    monkeypatch.setattr(win32, "require_point_in_window", _point_check)
    with pytest.raises(RuntimeError, match="changed during wait"):
        actions.click(x=1200, y=900, hwnd=123, focus=True)
    assert len(calls) == 2
    assert not any(entry[0] == "click" for entry in fake_desktop)


def test_tools_work_with_wake_missing(fake_desktop, monkeypatch) -> None:
    wake_client.set_presenter(None)
    wake_client.set_pace_check(None)
    res = actions.click(x=20, y=30)
    assert res["action"] == "click"
    assert ("click", 20, 30) in fake_desktop
    res2 = actions.type_text("hello")
    assert res2["length"] == 5
    res3 = actions.press_key("ctrl+s")
    assert res3["key"] == "ctrl+s"


def test_client_sanitize_and_key_names() -> None:
    assert wake_client.sanitize_text("a\nb\rc\t\x00d") == "a b c d"
    assert len(wake_client.sanitize_text("x" * 200)) == 120
    assert wake_client.format_key_names("ctrl+shift+s") == ["Ctrl", "Shift", "S"]
    assert wake_client.format_key_names("ctrl++") == ["Ctrl", "+"]
    assert wake_client.format_key_names("pgdn") == ["PgDn"]


def test_wake_client_no_stdout_leak(tmp_path: Path) -> None:
    script = _write_fake_wake(
        tmp_path,
        """
import json, sys
print(json.dumps({"t": "ready"}), flush=True)
for line in sys.stdin:
    if '"quit"' in line:
        break
""",
    )
    import io
    buf = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = buf
    try:
        c = WakeClient(command=[sys.executable, str(script)], register_atexit=False)
        c.send("begin", mode="control")
        assert _wait_until(lambda: c.ready)
        c.close()
    finally:
        sys.stdout = old_stdout
    assert buf.getvalue() == ""
