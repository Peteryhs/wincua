"""Tests for Wake runtime and porthole."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from typing import Any

import pytest

from wincua.wake.model import Frame, Monitor
from wincua.wake.porthole import (
    DARK_THEME,
    LIGHT_THEME,
    Porthole,
    clamp_to_work_areas,
    compute_panel_layout,
    compute_thumbnail_mapping,
    contrast_ratio,
    work_area_for,
)
from wincua.wake.runtime import (
    CURSOR_HARD_LIMIT_S,
    REBUILD_BACKOFF_S,
    EventQueue,
    RawMoveTracker,
    WakeRuntime,
    compute_wait_ms,
    parse_event_line,
)


class FakeCursorGuard:
    def __init__(self) -> None:
        self.hidden = False
        self.hide_calls = 0
        self.show_calls = 0
        self.restore_calls = 0

    @property
    def is_hidden(self) -> bool:
        return self.hidden

    def hide(self) -> bool:
        self.hidden = True
        self.hide_calls += 1
        return True

    def show(self) -> None:
        self.hidden = False
        self.show_calls += 1

    def restore(self) -> None:
        self.hidden = False
        self.restore_calls += 1


class FakeRenderer:
    def __init__(self, monitors: list[Monitor], *, hidden_from_capture: bool = True) -> None:
        self.monitors = monitors
        self.hidden_from_capture = hidden_from_capture
        self.frames: list[Frame] = []
        self.images: dict[str, Any] = {}
        self.closed = False
        self.changed = False
        self.desktop_checks = 0
        self.fail_on_draw: Exception | None = None

    def set_image(self, key: str, image: Any) -> None:
        self.images[key] = image

    def draw(self, frame: Frame) -> None:
        if self.fail_on_draw is not None:
            raise self.fail_on_draw
        self.frames.append(frame)

    def desktop_changed(self) -> bool:
        self.desktop_checks += 1
        val = self.changed
        self.changed = False
        return val

    def wait_for_vsync(self, timeout_ms: int = 50) -> None:
        time.sleep(0.001)

    def close(self) -> None:
        self.closed = True


class FakeScene:
    def __init__(
        self,
        monitors: list[Monitor],
        *,
        reduced_motion: bool = False,
        dark: bool = True,
        cursor: tuple[float, float] = (0, 0),
    ) -> None:
        self.monitors = monitors
        self.reduced_motion = reduced_motion
        self.dark = dark
        self.cursor = cursor
        self.events: list[dict[str, Any]] = []
        self.moves: list[tuple[float, float, float]] = []
        self.porthole: tuple[Any, Any] = (None, None)
        self.hides_cursor = False
        self.action_text = ""
        self._next_wake: float | None = None
        self._frame = Frame()
        self.fail_on_frame: Exception | None = None

    def handle(self, event: dict[str, Any], now: float) -> None:
        self.events.append(event)
        if event.get("t") == "begin":
            self.hides_cursor = event.get("mode") == "control"
        elif event.get("t") in ("end", "stop"):
            self.hides_cursor = False
        elif event.get("t") == "action":
            self.action_text = str(event.get("text", ""))

    def user_moved(self, x: float, y: float, now: float) -> None:
        self.moves.append((x, y, now))
        self.hides_cursor = False

    def set_porthole(self, view: Any, source: Any) -> None:
        self.porthole = (view, source)

    def frame(self, now: float) -> Frame:
        if self.fail_on_frame is not None:
            raise self.fail_on_frame
        return self._frame

    def next_wake(self, now: float) -> float | None:
        return self._next_wake

    def take_images(self) -> dict[str, Any]:
        return {}


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


def test_parse_event_line() -> None:
    assert parse_event_line('{"t":"begin","mode":"control"}\n') == {"t": "begin", "mode": "control"}
    assert parse_event_line('  {"t":"action","text":"Click Save"}  ') == {"t": "action", "text": "Click Save"}
    assert parse_event_line("") is None
    assert parse_event_line("   ") is None
    assert parse_event_line("{not json") is None
    assert parse_event_line("[1, 2, 3]") is None
    assert parse_event_line('{"no_type": 1}') is None
    assert parse_event_line('{"t": 123}') is None


def test_stop_priority_over_backlog() -> None:
    q = EventQueue()
    for i in range(50):
        q.push({"t": "press", "x": i, "y": i})
    q.push({"t": "stop"})
    events, eof = q.drain()
    assert not eof
    assert len(events) == 1
    assert events[0]["t"] == "stop"


def test_raw_move_tracker_ignores_injected_and_jitter() -> None:
    t = RawMoveTracker(threshold_px=4.0)
    # Null device handle (SendInput) is ignored even for large moves.
    assert not t.feed(None, False, 200, 200)
    assert not t.feed(0, False, 200, 200)
    # Small physical jitter below threshold does not fire until accumulated.
    assert not t.feed(1234, False, 1, 1)
    assert not t.feed(1234, False, 1, 0)
    assert t.feed(1234, False, 3, 2)
    # Absolute reports: first establishes baseline, small delta ignored, large delta fires.
    t.reset()
    assert not t.feed(555, True, 1000, 1000)
    assert not t.feed(555, True, 1001, 1001)
    assert t.feed(555, True, 1200, 1000)


def test_compute_wait_ms_with_fake_clock() -> None:
    # Fully idle, no refraction, no cursor hidden -> INFINITE (-1).
    assert compute_wait_ms(None, None, 10.0, None) == -1
    # Animating -> 0 ms.
    assert compute_wait_ms(0.0, None, 10.0, None) == 0
    # Positive scene wake.
    assert compute_wait_ms(0.25, None, 10.0, None) == 250
    # Porthole wake sooner than scene wake.
    assert compute_wait_ms(0.5, 0.05, 10.0, None) == 50
    assert compute_wait_ms(None, None, 10.0, 10.5) == 500
    assert compute_wait_ms(None, None, 10.5, 10.5) == 0


def test_eof_exits_quickly_and_restores_cursor() -> None:
    stdout = io.StringIO()
    stdin = io.StringIO('{"t":"begin","mode":"control"}\n')
    cursor = FakeCursorGuard()
    created: dict[str, Any] = {}

    def make_renderer(mons: list[Monitor], **kw: Any) -> FakeRenderer:
        r = FakeRenderer(mons, **kw)
        created["renderer"] = r
        return r

    def make_scene(mons: list[Monitor], **kw: Any) -> FakeScene:
        s = FakeScene(mons, **kw)
        created["scene"] = s
        return s

    rt = WakeRuntime(
        stdin=stdin,
        stdout=stdout,
        renderer_factory=make_renderer,
        scene_factory=make_scene,
        cursor_guard=cursor,
        porthole_enabled=False,
        enable_signals=False,
    )
    t0 = time.monotonic()
    rc = rt.run()
    dt = time.monotonic() - t0
    assert rc == 0
    assert dt < 1.0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert lines == [{"t": "ready"}]
    assert cursor.restore_calls >= 1
    assert not cursor.is_hidden
    assert created["renderer"].closed


def test_renderer_init_failure_reports_failed_and_restores() -> None:
    stdout = io.StringIO()
    cursor = FakeCursorGuard()

    def boom(_mons: list[Monitor], **_kw: Any) -> FakeRenderer:
        raise RuntimeError("no D3D11 device")

    rt = WakeRuntime(
        stdin=io.StringIO(""),
        stdout=stdout,
        renderer_factory=boom,
        scene_factory=FakeScene,
        cursor_guard=cursor,
        porthole_enabled=False,
        enable_signals=False,
    )
    rc = rt.run()
    assert rc != 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["t"] == "failed"
    assert "no D3D11 device" in lines[0]["reason"]
    assert cursor.restore_calls >= 1


def test_pointer_restored_after_draw_exception() -> None:
    stdout = io.StringIO()
    cursor = FakeCursorGuard()
    scene_box: dict[str, FakeScene] = {}

    def make_scene(mons: list[Monitor], **kw: Any) -> FakeScene:
        s = FakeScene(mons, **kw)
        s.hides_cursor = True
        s.fail_on_frame = RuntimeError("scene exploded")
        scene_box["scene"] = s
        return s

    # Keep stdin open so the runtime actually runs draw steps and hits the exception.
    import os

    r_fd, w_fd = os.pipe()
    stdin_stream = os.fdopen(r_fd, "r", encoding="utf-8")
    rt = WakeRuntime(
        stdin=stdin_stream,
        stdout=stdout,
        renderer_factory=FakeRenderer,
        scene_factory=make_scene,
        cursor_guard=cursor,
        porthole_enabled=False,
        enable_signals=False,
    )
    try:
        rc = rt.run()
    finally:
        # Close write end first so the reader thread receives EOF and releases the read lock.
        os.close(w_fd)
        stdin_stream.close()
    assert rc != 0
    assert not cursor.is_hidden
    assert cursor.restore_calls >= 1
    msgs = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert msgs[0]["t"] == "ready"
    assert msgs[-1]["t"] == "failed"


def test_cursor_hard_limit_restores_pointer() -> None:
    clock = FakeClock(100.0)
    cursor = FakeCursorGuard()
    rt = WakeRuntime(
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        renderer_factory=FakeRenderer,
        scene_factory=FakeScene,
        cursor_guard=cursor,
        porthole_enabled=False,
        clock=clock,
        enable_signals=False,
    )
    mons = [Monitor(0, 0, 1920, 1080)]
    rt._scene = FakeScene(mons)
    rt._renderer = FakeRenderer(mons)
    rt._scene.hides_cursor = True
    rt._last_event_time = 100.0
    rt._apply_cursor(100.0)
    assert cursor.is_hidden
    clock.advance(CURSOR_HARD_LIMIT_S + 0.1)
    for _ in range(5):
        rt._apply_cursor(clock.now)
        clock.advance(0.03)
        assert not cursor.is_hidden
    assert cursor.hide_calls == 1
    # The next event starts a new time limit.
    rt._last_event_time = clock.now
    rt._apply_cursor(clock.now)
    assert cursor.is_hidden
    rt._shutdown()


def test_failed_rebuild_gives_pointer_back_and_retries() -> None:
    clock = FakeClock(100.0)
    cursor = FakeCursorGuard()
    rt = WakeRuntime(
        stdin=io.StringIO(""), stdout=io.StringIO(), renderer_factory=FakeRenderer, scene_factory=FakeScene,
        cursor_guard=cursor, porthole_enabled=False, clock=clock, enable_signals=False,
    )
    mons = [Monitor(0, 0, 1920, 1080)]
    rt._scene, rt._renderer = FakeScene(mons), FakeRenderer(mons)
    rt._scene.hides_cursor = True
    rt._apply_cursor(clock.now)
    assert cursor.is_hidden
    for delay in REBUILD_BACKOFF_S:
        assert rt._renderer_failed(clock.now)
        assert not cursor.is_hidden
        assert rt._retry_at == clock.now + delay
    assert not rt._renderer_failed(clock.now)
    rt._draw_step(clock.now)
    assert not cursor.is_hidden
    rt._shutdown()


def test_frame_is_drawn_when_a_promised_time_has_passed() -> None:
    clock = FakeClock(100.0)
    rt = WakeRuntime(
        stdin=io.StringIO(""), stdout=io.StringIO(), renderer_factory=FakeRenderer, scene_factory=FakeScene,
        cursor_guard=FakeCursorGuard(), porthole_enabled=False, clock=clock, enable_signals=False,
    )
    mons = [Monitor(0, 0, 1920, 1080)]
    scene, renderer = FakeScene(mons), FakeRenderer(mons)
    rt._scene, rt._renderer = scene, renderer
    scene._next_wake = 0.1
    rt._draw_step(clock.now)
    assert len(renderer.frames) == 1
    clock.advance(0.05)
    rt._draw_step(clock.now)
    assert len(renderer.frames) == 1
    # Once the time has passed the scene has nothing further planned, but this frame is still owed.
    scene._next_wake = None
    clock.advance(0.06)
    rt._draw_step(clock.now)
    assert len(renderer.frames) == 2
    assert rt._draw_step(clock.now)[0] is None
    assert len(renderer.frames) == 2
    rt._shutdown()


def test_stop_button_works_without_taking_focus() -> None:
    import ctypes
    import ctypes.wintypes as wt

    from wincua.wake import porthole as ph_mod

    user32 = ctypes.WinDLL("user32")
    user32.GetFocus.restype = wt.HWND
    stops: list[int] = []
    ph = Porthole([Monitor(0, 0, 1920, 1080)], on_stop=lambda: stops.append(1), reduced_motion=True)
    try:
        assert ph._ensure_window()
        inside, outside = (8 << 16) | 8, (2000 << 16) | 2000
        # Sent straight to our own button, so no real input is involved.
        ph_mod.user32.SendMessageW(ph.btn_hwnd, ph_mod.WM_LBUTTONDOWN, 1, inside)
        assert user32.GetFocus() is None
        ph_mod.user32.SendMessageW(ph.btn_hwnd, ph_mod.WM_LBUTTONUP, 0, outside)
        assert stops == []
        ph_mod.user32.SendMessageW(ph.btn_hwnd, ph_mod.WM_LBUTTONDOWN, 1, inside)
        ph_mod.user32.SendMessageW(ph.btn_hwnd, ph_mod.WM_LBUTTONUP, 0, inside)
        assert stops == [1]
    finally:
        ph.close()


def test_porthole_geometry_with_negative_monitor_coords() -> None:
    left = Monitor(x=-1920, y=-100, width=1920, height=1080, scale=1.0, work=(-1920, -100, 1920, 1040))
    primary = Monitor(x=0, y=0, width=2560, height=1440, scale=1.5, work=(0, 0, 2560, 1380))
    monitors = [left, primary]

    assert work_area_for(monitors, -500, 200) == (-1920, -100, 1920, 1040)
    assert work_area_for(monitors) == (0, 0, 2560, 1380)

    # Off-screen left/top clamps back inside the negative-coordinate monitor's work area.
    nx, ny = clamp_to_work_areas(-2500, -500, 320, 240, monitors)
    assert nx == -1920
    assert ny == -100

    # Off-screen right/bottom clamps inside the primary monitor's work area.
    nx2, ny2 = clamp_to_work_areas(3000, 2000, 480, 320, monitors)
    assert nx2 == 2560 - 480
    assert ny2 == 1380 - 320


def test_source_to_view_mapping_accounts_for_invisible_borders() -> None:
    # Outer window has 8px invisible borders on left/right/bottom and 0px on top.
    outer = (100, 200, 1016, 608)
    visible = (108, 200, 1000, 600)
    thumb_src = (1016, 608)
    dest = (12, 10, 296, 240)

    rc_src, view_local, vis_src = compute_thumbnail_mapping(outer, visible, thumb_src, dest)
    assert rc_src == (8, 0, 1008, 600)
    assert vis_src == pytest.approx((108.0, 200.0, 1000.0, 600.0))
    # Aspect ratio of view_local matches visible 1000x600 (5:3), centered vertically in dest.
    vx, vy, vw, vh = view_local
    assert vw == pytest.approx(296.0)
    assert vh == pytest.approx(296.0 * (600.0 / 1000.0))
    assert vx == pytest.approx(12.0)
    assert vy == pytest.approx(10.0 + (240.0 - vh) * 0.5)


def test_porthole_theme_contrast_and_button_height() -> None:
    for theme in (DARK_THEME, LIGHT_THEME):
        assert contrast_ratio(theme.text, theme.bg) >= 4.5
        assert contrast_ratio(theme.muted, theme.bg) >= 4.5
        assert contrast_ratio(theme.btn_text, theme.btn_bg) >= 4.5
        assert contrast_ratio(theme.btn_text, theme.btn_hover) >= 4.5

    for scale in (1.0, 1.5, 2.0):
        pw, ph, view_rc, text_rc, btn_rc = compute_panel_layout(scale, (1600, 1000))
        btn_h = btn_rc[3] - btn_rc[1]
        assert btn_h >= round(32 * scale) - 1
        assert pw == round(320 * scale)
        assert view_rc[2] > view_rc[0]
        assert text_rc[2] > text_rc[0]


def test_porthole_does_not_take_foreground() -> None:
    import ctypes
    import ctypes.wintypes as wt

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wt.HWND

    fg_before = user32.GetForegroundWindow()
    # Create a tiny hidden-from-capture test target window to watch.
    ph = Porthole(
        [Monitor(0, 0, 1920, 1080, scale=1.0, work=(0, 0, 1920, 1040))],
        dark=True,
        reduced_motion=True,
        hidden_from_capture=True,
    )
    try:
        ph.set_action_text("Click Save in Notepad")
        # Use GetDesktopWindow/Shell or create a real dummy window; use foreground safely as read-only target.
        target = fg_before or user32.GetDesktopWindow()
        ph.set_state(True, target, time.monotonic())
        ph.tick(time.monotonic())
        assert ph.hwnd is not None
        assert ph.visible
        fg_after = user32.GetForegroundWindow()
        assert fg_after == fg_before
    finally:
        ph.close()
        assert ph.hwnd is None


def test_subprocess_eof_exits_cleanly() -> None:
    code = (
        "import io, sys\n"
        "from wincua.wake.runtime import WakeRuntime\n"
        "from tests.test_wake_runtime import FakeRenderer, FakeScene, FakeCursorGuard\n"
        "rc = WakeRuntime(renderer_factory=FakeRenderer, scene_factory=FakeScene, "
        "cursor_guard=FakeCursorGuard(), porthole_enabled=False).run()\n"
        "sys.exit(rc)\n"
    )
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    assert proc.stdin is not None
    ready = json.loads(proc.stdout.readline())
    assert ready == {"t": "ready"}
    proc.stdin.close()
    rc = proc.wait(timeout=2.0)
    assert rc == 0
    assert time.monotonic() - t0 < 2.0
