"""Explicit-clock state machine and choreography for Wake."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from .bar import StatusBar
from .model import (
    ACT,
    EVERYWHERE,
    MAX_FOUND,
    NEUTRAL,
    RESUME_WINDOW_S,
    SENSE,
    Cursor,
    Edge,
    Frame,
    Glint,
    Monitor,
    RectF,
    Rim,
    Trail,
    Wave,
)
from .motion import (
    ArcPath,
    Spring1D,
    clamp,
    ease_in_out_cubic,
    ease_out_cubic,
    furthest_corner_distance,
    lerp,
    point_to_rect_distance,
    rect_center,
    rect_expand,
    smoothstep,
)

_ARRIVAL_WAVE_S = 0.900
_RESUME_FADE_S = 0.200
_RELEASE_S = 0.600
_STOP_BURST_S = 0.240
_STOP_BAR_S = 1.400
_PRESS_DOWN_S = 0.070
_PRESS_UP_S = 0.180
_RIPPLE_S = 0.380
_DOUBLE_GAP_S = 0.090
_TAIL_S = 0.130  # how far back in time the trail reaches
_TRAIL_POINTS = 32
_DRAG_SNAP_S = 0.180
_DRAG_MAX_S = 10.0
_SCROLL_DUR_S = 0.420
_TYPE_IDLE_LIMIT_S = 30.0
_TYPE_FADE_OUT_S = 0.220
_LOOK_MIN_S = 0.450
_LOOK_MAX_S = 2.500
_FOUND_IN_S = 0.180
_FOUND_DIM_AT_S = 0.800
_FOUND_DIM_S = 0.400
_FOUND_OUT_S = 0.240
_WORDS_HOLD_S = 1.000
_CONTROLS_HOLD_S = 10.0  # long enough for the model to choose one of them
_WAIT_SPIN_STEP_S = 1.0 / 30.0
_WAIT_SPEED_RAD_S = 5.0
_WAIT_FADE_S = 0.160
_WAIT_MAX_S = 60.0
_REDUCED_FADE_S = 0.180
_MARK_FADE_S = 0.420
_LOCK_HOLD_AFTER_ARRIVE_S = 0.420
_LOCK_FADE_S = 0.240

_DEFAULT_MONITOR = Monitor(0, 0, 1920, 1080, 1.0, (0, 0, 1920, 1080))
_HOLD_MESSAGE = "Annotations on screen"
_STOP_MESSAGE = "Stopped. You have control."
_ACTING = ("control", "background")
_CURSOR_U = 23.0
_TONES = (ACT, SENSE)
_TONE_MIN_S = 1.000  # once blue, it stays that long unless the agent acts, so it never flickers
_TONE_WAIT_S = 0.350  # shorter waits are part of an action
_RIM_DEPTH_U = 46.0
_RIM_LIGHT = 0.92
_RIM_BEND_U = 13.0
_RIM_RIPPLE_U = 9.0
_RIM_SETTLE_S = 0.350  # how long the glass takes to come to rest after the arrival wave
_SHIFT_S = 0.620
_SHIFT_FEATHER_U = 150.0
_LOOK_ON_DARK = (0.74, 0.74, 0.76)
_LOOK_ON_LIGHT = (0.36, 0.36, 0.38)


def _num(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _rect_or_none(val: Any) -> RectF | None:
    if isinstance(val, dict):
        val = (val.get("x"), val.get("y"), val.get("width", val.get("w")), val.get("height", val.get("h")))
    if isinstance(val, (list, tuple)) and len(val) == 4:
        x, y, w, h = (_num(v, math.nan) for v in val)
        if all(math.isfinite(v) for v in (x, y, w, h)) and w >= 0.0 and h >= 0.0:
            return (x, y, w, h)
    return None


def _near(a: RectF, b: RectF, tol: float = 2.0) -> bool:
    return all(abs(p - q) <= tol for p, q in zip(a, b))


@dataclass(slots=True)
class _WaveState:
    t0: float
    duration: float
    x: float
    y: float
    r0: float
    r1: float
    width: float
    bend0: float
    bend1: float
    light0: float
    kind: str


@dataclass(slots=True)
class _Ripple:
    x: float
    y: float
    t0: float
    solid: bool
    scale: float


@dataclass(slots=True)
class _LockState:
    rect: RectF
    t0: float
    arrive_t: float
    hold_until: float
    scale: float
    was_found: bool


@dataclass(slots=True)
class _LookState:
    rect: list[Spring1D]
    opacity: Spring1D
    t0: float
    until: float
    scale: float
    reads: bool = False  # more than a screenshot


@dataclass(slots=True)
class _Sweep:
    """A circle running over the screen edges: light arriving, light leaving, or a change of colour."""

    kind: str  # "arrive" | "leave" | "shift"
    t0: float
    x: float
    y: float
    reach: float
    feather: float
    p0: float = 0.0
    forward: bool = True

    def progress(self, now: float) -> float:
        step = (now - self.t0) / _SHIFT_S
        return clamp(self.p0 + (step if self.forward else -step))

    def radius(self, now: float) -> float:
        if self.kind == "arrive":
            return self.reach * ease_out_cubic((now - self.t0) / _ARRIVAL_WAVE_S)
        if self.kind == "leave":
            return self.reach * (1.0 - ease_in_out_cubic((now - self.t0) / _RELEASE_S))
        return self.reach * ease_out_cubic(self.progress(now))

    def done(self, now: float) -> bool:
        if self.kind == "arrive":
            return now >= self.t0 + _ARRIVAL_WAVE_S + _RIM_SETTLE_S
        if self.kind == "leave":
            return now >= self.t0 + _RELEASE_S
        return self.progress(now) == (1.0 if self.forward else 0.0)


@dataclass(slots=True)
class _FoundItem:
    rect: RectF
    t_on: float
    scale: float


@dataclass(slots=True)
class _MarkFlash:
    rect: RectF
    color: tuple[float, float, float]
    t0: float
    dur: float
    scale: float


@dataclass(slots=True)
class _DragState:
    start_x: float
    start_y: float
    to_x: float
    to_y: float
    t0: float
    dur: float
    active: bool = True
    snap_t0: float | None = None
    scale: float = 1.0


@dataclass(slots=True)
class _ScrollState:
    angle: float
    direction: float
    t0: float


@dataclass(slots=True)
class _TypeState:
    rect: RectF | None
    t0: float
    dur: float
    scale: float
    end_t: float | None = None


class Scene:
    """Pure explicit-clock choreography engine mapping Wake events to Frame objects."""

    def __init__(
        self,
        monitors: list[Monitor],
        *,
        reduced_motion: bool = False,
        dark: bool = True,
        cursor: tuple[float, float] = (0.0, 0.0),
    ) -> None:
        self._monitors = list(monitors) if monitors else [_DEFAULT_MONITOR]
        self._reduced = bool(reduced_motion)
        self._dark = bool(dark)
        self._mode = "off"
        self._last_end_t: float | None = None
        self._stop_bar_until = -1.0
        self._user_cursor = (float(cursor[0]), float(cursor[1]))
        self._user_has_control = True
        self._cursor_present = False
        self._acted = False  # the cursor has gone somewhere on its own this session
        self._x = float(cursor[0])
        self._y = float(cursor[1])
        self._vx = 0.0
        self._vy = 0.0
        self._cursor_opacity = Spring1D(0.0, target=0.0, omega=22.0, zeta=1.0)
        self._press_t0: float | None = None
        self._wait_on = False
        self._wait_t0 = 0.0
        self._wait_until = -1.0
        self._busy = Spring1D(0.0, target=0.0, omega=4.6 / _WAIT_FADE_S, zeta=1.0)
        self._path: ArcPath | None = None
        self._path_t0 = 0.0
        self._tail: list[tuple[float, ArcPath]] = []  # recent paths, oldest first
        self._rim_light = Spring1D(0.0, target=0.0, omega=20.0, zeta=1.0)
        self._sweep: _Sweep | None = None
        self._tone = 0  # index into _TONES
        self._tone_t0 = -1e18
        self._tone_mix = Spring1D(0.0, target=0.0, omega=18.0, zeta=1.0)
        self._rim_tone = 0  # follows _tone once the change of colour has run around the edge
        self._wait_from = 0.0
        self._waves: list[_WaveState] = []
        self._ripples: list[_Ripple] = []
        self._lock: _LockState | None = None
        self._drag: _DragState | None = None
        self._scroll: _ScrollState | None = None
        self._type: _TypeState | None = None
        self._look: _LookState | None = None
        self._look_area: RectF | None = None
        self._found: list[_FoundItem] = []
        self._found_words = False
        self._found_t0 = 0.0
        self._found_off = 0.0
        self._marks: list[_MarkFlash] = []
        self._porthole_view: RectF | None = None
        self._porthole_source: RectF | None = None
        self._bg_action_text = ""
        self._bar = StatusBar(self._monitors, dark=self._dark, reduced_motion=self._reduced)
        self._bar.set_monitor(self._monitor_index_for_point(self._user_cursor[0], self._user_cursor[1]))
        self._max_now = -1e18

    @property
    def hides_cursor(self) -> bool:
        if self._mode != "control" or self._user_has_control or not self._cursor_present:
            return False
        now = self._max_now if self._max_now > -1e17 else 0.0
        return self._cursor_opacity.at(now) > 0.05

    @property
    def action_text(self) -> str:
        return self._bg_action_text if self._mode == "background" else self._bar.action_text

    def set_porthole(self, view: RectF | None, source: RectF | None) -> None:
        if view is not None and (view[2] <= 0.0 or view[3] <= 0.0):
            view = None
        if source is not None and (source[2] <= 0.0 or source[3] <= 0.0):
            source = None
        self._porthole_view = view
        self._porthole_source = source

    def take_images(self) -> dict[str, Any]:
        return self._bar.take_images()

    def _safe_now(self, now: float) -> float:
        if not math.isfinite(now):
            return self._max_now if self._max_now > -1e17 else 0.0
        self._max_now = max(self._max_now, now)
        return self._max_now

    def _monitor_index_for_point(self, x: float, y: float) -> int:
        def distance(m: Monitor) -> float:
            return point_to_rect_distance(x, y, (float(m.x), float(m.y), float(m.width), float(m.height)))

        for i, m in enumerate(self._monitors):
            if m.x <= x < m.x + m.width and m.y <= y < m.y + m.height:
                return i
        return min(range(len(self._monitors)), key=lambda i: distance(self._monitors[i]))

    def _monitor_for_point(self, x: float, y: float) -> Monitor:
        return self._monitors[self._monitor_index_for_point(x, y)]

    def _scale_at(self, x: float, y: float) -> float:
        s = self._monitor_for_point(x, y).scale
        return s if (math.isfinite(s) and s > 0.0) else 1.0

    def _virtual_bounds(self) -> RectF:
        x0 = min(m.x for m in self._monitors)
        y0 = min(m.y for m in self._monitors)
        x1 = max(m.x + m.width for m in self._monitors)
        y1 = max(m.y + m.height for m in self._monitors)
        return (float(x0), float(y0), float(x1 - x0), float(y1 - y0))

    # -- where the cursor is -------------------------------------------------

    def _motion_at(self, now: float) -> tuple[float, float, float, float]:
        if self._path is not None:
            return self._path.sample(now - self._path_t0)
        d = self._drag
        if d is not None and d.active:
            dt = now - d.t0
            if 0.0 <= dt < d.dur:
                u = dt / d.dur
                s = ease_in_out_cubic(u)
                ds_dt = (12.0 * u * u if u < 0.5 else 12.0 * (1.0 - u) * (1.0 - u)) / d.dur
                dx, dy = d.to_x - d.start_x, d.to_y - d.start_y
                return d.start_x + dx * s, d.start_y + dy * s, dx * ds_dt, dy * ds_dt
            return d.to_x, d.to_y, 0.0, 0.0
        return self._x, self._y, 0.0, 0.0

    def _settle_motion(self, now: float) -> None:
        self._x, self._y, self._vx, self._vy = self._motion_at(now)
        if self._path is not None and now >= self._path_t0 + self._path.duration:
            self._path = None
        if self._drag is not None and self._drag.active and now >= self._drag.t0 + self._drag.dur:
            self._drag.active = False
            self._drag.snap_t0 = now

    def _place_cursor(self, x: float, y: float, now: float) -> None:
        """Put the agent's cursor at (x, y) and end whatever motion it was in."""
        if math.hypot(x - self._x, y - self._y) > 4.0 * self._scale_at(x, y):
            self._tail.clear()  # it jumped, so the trail would point somewhere else
        self._x, self._y = x, y
        self._vx = self._vy = 0.0
        self._path = None
        self._cursor_present = True
        if self._mode == "control":
            self._user_has_control = False
            self._cursor_opacity.set_target(1.0, now, omega=26.0, zeta=1.0)
        else:
            self._cursor_opacity.snap(1.0, now)

    def _clear_ephemeral(self) -> None:
        self._waves.clear()
        self._ripples.clear()
        self._tail.clear()
        self._lock = None
        self._drag = None
        self._scroll = None
        self._type = None
        self._look = None
        self._found.clear()
        self._marks.clear()
        self._path = None
        self._press_t0 = None
        self._wait_on = False
        self._busy.snap(0.0, self._max_now)
        self._sweep = None

    def user_moved(self, x: float, y: float, now: float) -> None:
        now = self._safe_now(now)
        if math.isfinite(x) and math.isfinite(y):
            self._user_cursor = (float(x), float(y))
        if self._mode == "control" and not self._user_has_control:
            self._user_has_control = True
            self._cursor_present = False
            self._cursor_opacity.snap(0.0, now)
            self._path = None
            self._drag = None
            self._scroll = None
            self._type = None
            self._lock = None
            self._press_t0 = None
            self._tail.clear()
            self._ripples.clear()
            self._drop_found(now)

    # -- events --------------------------------------------------------------

    def handle(self, event: dict, now: float) -> None:
        if not isinstance(event, dict):
            return
        now = self._safe_now(now)
        t = event.get("t")
        if t == "begin":
            self._on_begin(event, now)
        elif t == "idle":
            self._set_wait(False, now)
            self._end_look(now)
        elif t == "end":
            self._on_end(now)
        elif t == "hold":
            self._on_hold(now)
        elif t == "stop":
            self._on_stop(now)
        elif t == "quit":
            self._clear_ephemeral()
            self._mode = "off"
            self._leave_cursor(now)
            self._rim_light.snap(0.0, now)
            self._bar.hide(now, fade_s=0.05)
        elif t == "say":
            self._on_say(event, now)
        elif t == "action":
            self._on_action(event, now)
        elif self._mode in _ACTING:
            handler = {
                "intent": self._on_intent,
                "press": self._on_press,
                "drag": self._on_drag,
                "scroll": self._on_scroll,
                "type": self._on_type,
                "type_end": self._on_type_end,
                "keys": lambda _event, t: self._start_acting(t),
                "look": self._on_look,
                "found": self._on_found,
                "wait": self._on_wait,
                "mark": self._on_mark,
            }.get(t)
            if handler is not None:
                handler(event, now)

    def _leave_cursor(self, now: float) -> None:
        self._user_has_control = True
        self._cursor_present = False
        self._cursor_opacity.snap(0.0, now)

    def _on_begin(self, event: dict, now: float) -> None:
        mode = event.get("mode", "control")
        if mode not in _ACTING:
            mode = "control"
        if mode == self._mode:
            return

        if mode == "background":
            self._clear_ephemeral()
            self._mode = "background"
            self._stop_bar_until = -1.0
            self._leave_cursor(now)
            self._reset_tone(now)
            self._rim_light.snap(0.0, now)
            self._bar.hide(now, fade_s=0.05)
            return

        is_resume = (
            self._last_end_t is not None
            and (now - self._last_end_t) < RESUME_WINDOW_S
            and self._mode != "stopped"
        )
        self._clear_ephemeral()
        self._stop_bar_until = -1.0
        if self._mode == "hold" or not is_resume:
            self._bar.clear_text(now)
        self._mode = "control"
        self._acted = False
        self._reset_tone(now)
        x, y = self._user_cursor
        self._place_cursor(x, y, now)
        self._bar.set_monitor(self._monitor_index_for_point(x, y))
        if self._reduced or is_resume:
            dur = _REDUCED_FADE_S if self._reduced else _RESUME_FADE_S
            omega = 4.6 / dur
            self._cursor_opacity.set_target(1.0, now, omega=omega, zeta=1.0)
            self._rim_light.set_target(1.0, now, omega=omega, zeta=1.0)
            self._bar.show(now, fade_s=dur)
            return
        scale = self._scale_at(x, y)
        reach = furthest_corner_distance(x, y, self._virtual_bounds()) + 120.0 * scale
        self._waves.append(_WaveState(
            t0=now, duration=_ARRIVAL_WAVE_S, x=x, y=y, r0=0.0, r1=reach,
            width=220.0 * scale, bend0=26.0 * scale, bend1=6.0 * scale, light0=0.95, kind="arrival",
        ))
        self._sweep = _Sweep("arrive", now, x, y, reach, 120.0 * scale)
        self._rim_light.snap(1.0, now)
        self._bar.show(now, fade_s=0.280)

    def _on_end(self, now: float) -> None:
        if self._mode == "off":
            return
        self._last_end_t = now
        if self._mode == "background":
            self._clear_ephemeral()
            self._mode = "off"
            return
        if self._mode == "stopped":
            return

        self._settle_motion(now)
        x, y = (self._x, self._y) if self._cursor_present else self._user_cursor
        lit = self._sweep.radius(now) if self._sweep is not None and self._sweep.kind == "arrive" else EVERYWHERE
        self._clear_ephemeral()
        self._user_has_control = True
        self._cursor_present = False
        dur = _REDUCED_FADE_S if self._reduced else _RELEASE_S
        if not self._reduced:
            scale = self._scale_at(x, y)
            reach = furthest_corner_distance(x, y, self._virtual_bounds()) + 80.0 * scale
            self._sweep = _Sweep("leave", now, x, y, min(reach, lit), 80.0 * scale)
            self._waves.append(_WaveState(
                t0=now, duration=_RELEASE_S, x=x, y=y, r0=reach, r1=0.0,
                width=160.0 * scale, bend0=10.0 * scale, bend1=2.0 * scale, light0=0.85, kind="release",
            ))
        self._cursor_opacity.set_target(0.0, now, omega=4.6 / dur, zeta=1.0)
        self._rim_light.set_target(0.0, now, omega=4.6 / dur, zeta=1.0)
        self._bar.hide(now, fade_s=dur)
        self._mode = "releasing"

    def _on_hold(self, now: float) -> None:
        self._last_end_t = now
        self._clear_ephemeral()
        self._leave_cursor(now)
        self._rim_light.set_target(0.0, now, omega=20.0, zeta=1.0)
        self._tone = 0
        self._tone_mix.set_target(0.0, now)
        self._bar.clear_text(now)
        self._bar.set_action(_HOLD_MESSAGE, None, None, now)
        self._bar.show(now, fade_s=0.180, hint="Esc to clear")
        self._mode = "hold"

    def _on_stop(self, now: float) -> None:
        self._settle_motion(now)
        x, y = (self._x, self._y) if self._cursor_present else self._user_cursor
        self._clear_ephemeral()
        self._last_end_t = None
        self._mode = "stopped"
        self._leave_cursor(now)
        self._rim_light.snap(0.0, now)
        self._stop_bar_until = now + _STOP_BAR_S
        scale = self._scale_at(x, y)
        self._waves.append(_WaveState(
            t0=now, duration=_STOP_BURST_S, x=x, y=y, r0=0.0, r1=260.0 * scale,
            width=52.0 * scale, bend0=18.0 * scale, bend1=0.0, light0=1.0, kind="stop",
        ))
        self._bar.show_stop(_STOP_MESSAGE, now, hold_s=_STOP_BAR_S)

    def _on_intent(self, event: dict, now: float) -> None:
        self._settle_motion(now)
        self._acted = True
        rect = _rect_or_none(event.get("rect"))
        cx, cy = rect_center(rect) if rect is not None else (self._x, self._y)
        tx = _num(event.get("x"), cx)
        ty = _num(event.get("y"), cy)

        if self._mode == "control":
            if self._user_has_control or not self._cursor_present:
                self._place_cursor(self._user_cursor[0], self._user_cursor[1], now)
            self._bar.set_monitor(self._monitor_index_for_point(tx, ty))
        else:
            self._cursor_present = True
            self._cursor_opacity.snap(1.0, now)

        scale = self._scale_at(tx, ty)
        dur = clamp(_num(event.get("travel_ms"), 0.0) / 1000.0, 0.0, 0.220)
        start = (self._x, self._y)
        if self._reduced or dur <= 1e-4 or math.hypot(tx - start[0], ty - start[1]) <= 2.0 * scale:
            self._x, self._y = tx, ty
            self._vx = self._vy = 0.0
            self._path = None
            arrive_t = now
        else:
            self._path = ArcPath.build(start, (tx, ty), (self._vx, self._vy), duration_s=dur, scale=scale)
            self._path_t0 = now
            self._tail.append((now, self._path))
            arrive_t = now + dur

        self._scroll = None
        if event.get("kind") != "type":
            self._on_type_end(event, now)
        self._set_wait(False, now)
        self._end_look(now)

        self._lock = None
        if rect is not None and (rect[2] > 0.0 or rect[3] > 0.0):
            self._lock = _LockState(
                rect=rect, t0=now, arrive_t=arrive_t, hold_until=arrive_t + _LOCK_HOLD_AFTER_ARRIVE_S, scale=scale,
                was_found=now < self._found_off and any(_near(it.rect, rect) for it in self._found),
            )
        self._start_acting(now)

    def _on_press(self, event: dict, now: float) -> None:
        self._settle_motion(now)
        x = _num(event.get("x"), self._x)
        y = _num(event.get("y"), self._y)
        solid = str(event.get("button", "left")).lower() != "right"
        clicks = int(clamp(_num(event.get("clicks"), 1.0), 1.0, 2.0))
        scale = self._scale_at(x, y)
        self._place_cursor(x, y, now)
        self._press_t0 = now
        self._start_acting(now)
        self._ripples += [_Ripple(x, y, now + i * _DOUBLE_GAP_S, solid, scale) for i in range(clicks)]
        self._ripples = self._ripples[-6:]

    def _on_drag(self, event: dict, now: float) -> None:
        self._settle_motion(now)
        sx = _num(event.get("x"), self._x)
        sy = _num(event.get("y"), self._y)
        tx = _num(event.get("to_x"), sx)
        ty = _num(event.get("to_y"), sy)
        dur = clamp(_num(event.get("ms"), 240.0) / 1000.0, 0.0, _DRAG_MAX_S)
        scale = self._scale_at(sx, sy)
        self._place_cursor(sx, sy, now)
        self._scroll = None
        self._tail.clear()
        self._start_acting(now)
        if self._reduced or dur <= 1e-4:
            self._x, self._y = tx, ty
            self._drag = _DragState(sx, sy, tx, ty, now, 0.0, active=False, snap_t0=now, scale=scale)
        else:
            self._drag = _DragState(sx, sy, tx, ty, now, dur, active=True, scale=scale)

    def _on_scroll(self, event: dict, now: float) -> None:
        self._settle_motion(now)
        dx = _num(event.get("dx"), 0.0)
        dy = _num(event.get("dy"), 0.0)
        self._place_cursor(_num(event.get("x"), self._x), _num(event.get("y"), self._y), now)
        self._start_acting(now)
        if abs(dx) > abs(dy):
            angle, direction = 0.0, (1.0 if dx > 0.0 else -1.0)
        else:
            # Windows wheel dy > 0 scrolls up (-y), dy < 0 scrolls down (+y).
            angle, direction = math.pi * 0.5, (-1.0 if dy > 0.0 else 1.0)
        self._scroll = _ScrollState(angle=angle, direction=direction, t0=now)

    def _on_type(self, event: dict, now: float) -> None:
        self._settle_motion(now)
        rect = _rect_or_none(event.get("rect"))
        cx, cy = rect_center(rect) if rect is not None else (self._x, self._y)
        x = _num(event.get("x"), cx)
        y = _num(event.get("y"), cy)
        dur = clamp(_num(event.get("ms"), 0.0) / 1000.0, 0.0, _TYPE_IDLE_LIMIT_S)
        self._place_cursor(x, y, now)
        self._start_acting(now)
        self._scroll = None
        self._type = _TypeState(rect=rect, t0=now, dur=dur, scale=self._scale_at(x, y))

    def _on_type_end(self, _event: dict, now: float) -> None:
        if self._type is not None and self._type.end_t is None:
            self._type.end_t = now

    def _on_look(self, event: dict, now: float) -> None:
        """Four corner marks settle on whatever is being read. Reading again never restarts them."""
        rect = _rect_or_none(event.get("rect"))
        m = self._monitor_for_point(*(rect_center(rect) if rect is not None else (self._x, self._y)))
        x, y, w, h = area = rect or (float(m.x), float(m.y), float(m.width), float(m.height))
        if self._look_area is not None and not _near(area, self._look_area):
            self._drop_found(now)  # those belong to another window
        self._look_area = area
        # Just outside the window, clear of its text, but on screen when it is maximized.
        scale = self._scale_at(*rect_center(area))
        gap, inset = 7.0 * scale, 10.0 * scale
        x0, y0 = max(x - gap, m.x + inset), max(y - gap, m.y + inset)
        x1, y1 = min(x + w + gap, m.x + m.width - inset), min(y + h + gap, m.y + m.height - inset)
        if x1 - x0 < 60.0 * scale or y1 - y0 < 60.0 * scale:
            return
        target = (x0, y0, x1 - x0, y1 - y0)
        until = now + (_LOOK_MIN_S if event.get("kind") == "capture" else _LOOK_MAX_S)
        look = self._look
        if look is None:
            start = target if self._reduced else rect_expand(target, 7.0 * scale)
            look = self._look = _LookState([Spring1D(v, t0=now) for v in start], Spring1D(0.0, t0=now), now, until, scale)
        for spring, v in zip(look.rect, target):
            if self._reduced:
                spring.snap(v, now)
            elif spring.target != v:
                spring.set_target(v, now, omega=20.0)
        if look.opacity.target != 1.0:
            look.opacity.set_target(1.0, now, omega=24.0)
        look.t0, look.until, look.scale = now, until, scale
        look.reads |= event.get("kind") != "capture"

    def _end_look(self, now: float) -> None:
        if self._look is not None:
            self._look.until = min(self._look.until, max(self._look.t0 + _LOOK_MIN_S, now))

    def _on_found(self, event: dict, now: float) -> None:
        raw_rects = event.get("rects")
        if not isinstance(raw_rects, list):
            return
        self._end_look(now)
        rects = [r for r in map(_rect_or_none, raw_rects[:MAX_FOUND]) if r is not None and r[2] > 0.5 and r[3] > 0.5]
        if not rects:
            return
        # Whatever is already lit stays lit, so reading twice does not flicker.
        lit = {tuple(map(round, it.rect)): it.t_on for it in self._found} if now < self._found_off else {}
        self._found = [
            _FoundItem(r, lit.get(tuple(map(round, r)), now), self._scale_at(*rect_center(r))) for r in rects
        ]
        self._found_words = str(event.get("kind", "ocr")).lower() != "tree"
        self._found_t0 = now
        self._found_off = now + (_WORDS_HOLD_S if self._found_words else _CONTROLS_HOLD_S)

    def _drop_found(self, now: float) -> None:
        self._found_off = min(self._found_off, now)

    # -- colour ----------------------------------------------------------------

    def _start_acting(self, now: float) -> None:
        self._drop_found(now)
        if self._look is not None:
            self._look.reads = False
        self._tone_t0 = -1e18

    def _reset_tone(self, now: float) -> None:
        self._tone = self._rim_tone = 0
        self._tone_mix.snap(0.0, now)

    def _tone_wanted(self, now: float) -> int:
        """Blue while it reads, chooses from what it found, or waits. Green for everything else."""
        look = self._look
        if (
            (look is not None and look.reads and now < look.until)
            or (self._found and now < self._found_off)
            or (self._wait_on and now >= self._wait_from + _TONE_WAIT_S)
        ):
            return 1
        return self._tone if now < self._tone_t0 + _TONE_MIN_S else 0

    def _advance_tone(self, now: float) -> None:
        sweep = self._sweep
        if sweep is not None and sweep.done(now):
            if sweep.kind == "shift" and sweep.forward:
                self._rim_tone = 1 - self._rim_tone
            sweep = self._sweep = None
        if self._mode not in _ACTING:
            return
        want = self._tone_wanted(now)
        if want != self._tone:
            self._tone = want
            self._tone_t0 = now if want else -1e18
            self._tone_mix.set_target(float(want), now)
        if self._reduced or self._mode != "control":
            self._rim_tone = self._tone
        elif sweep is None:
            if self._rim_tone != self._tone:
                x, y = (self._x, self._y) if self._cursor_present else self._user_cursor
                feather = _SHIFT_FEATHER_U * self._scale_at(x, y)
                reach = furthest_corner_distance(x, y, self._virtual_bounds()) + 1.6 * feather
                self._sweep = _Sweep("shift", now, x, y, reach, feather)
        elif sweep.kind == "shift" and sweep.forward == (self._rim_tone == self._tone):
            # It changed its mind on the way, so the colour runs back to where it came from.
            sweep.p0, sweep.t0, sweep.forward = sweep.progress(now), now, not sweep.forward

    def _tone_color(self, now: float) -> tuple[float, float, float]:
        mix = clamp(self._tone_mix.at(now))
        return tuple(a * (1.0 - mix) + b * mix for a, b in zip(ACT, SENSE))

    def _set_wait(self, on: bool, now: float) -> None:
        if on == self._wait_on:
            return
        if on and self._busy.at(now) < 0.05:
            self._wait_t0 = now
        self._wait_from = now
        self._wait_on = on
        self._busy.set_target(1.0 if on else 0.0, now)

    def _on_wait(self, event: dict, now: float) -> None:
        self._set_wait(bool(event.get("on", False)), now)
        self._wait_until = now + _WAIT_MAX_S

    def _on_say(self, event: dict, now: float) -> None:
        if self._mode == "stopped":
            return  # A tool that is still winding down must not replace the stop message.
        self._bar.set_say(event.get("text"), now)

    def _on_action(self, event: dict, now: float) -> None:
        if self._mode == "stopped":
            return
        text = event.get("text")
        step, steps = (
            int(v) if isinstance(v, (int, float)) and math.isfinite(v) else None
            for v in (event.get("step"), event.get("steps"))
        )
        if text is not None:
            self._bg_action_text = str(text).replace("\u2014", "-").strip()
        self._bar.set_action(text, step, steps, now)

    def _on_mark(self, event: dict, now: float) -> None:
        rect = _rect_or_none(event.get("rect"))
        if rect is None or (rect[2] <= 0.5 and rect[3] <= 0.5):
            return
        raw = event.get("color")
        color = ACT
        if isinstance(raw, (list, tuple)) and len(raw) >= 3:
            color = tuple(clamp(_num(v, d)) for v, d in zip(raw, ACT))
        self._marks.append(_MarkFlash(rect, color, now, _MARK_FADE_S, self._scale_at(*rect_center(rect))))
        self._marks = self._marks[-24:]

    # -- time ----------------------------------------------------------------

    def _advance(self, now: float) -> None:
        self._waves = [w for w in self._waves if now < w.t0 + w.duration]
        if self._mode == "stopped" and now >= self._stop_bar_until and not self._waves:
            self._mode = "off"
        if (
            self._mode == "releasing" and not self._waves
            and self._cursor_opacity.settled(now, 0.005, 0.02) and self._rim_light.settled(now, 0.005, 0.02)
        ):
            self._mode = "off"
        self._ripples = [r for r in self._ripples if now < r.t0 + _RIPPLE_S]
        self._tail = [(t0, path) for t0, path in self._tail if now < t0 + path.duration + _TAIL_S]
        self._marks = [mk for mk in self._marks if now < mk.t0 + mk.dur]
        if self._lock is not None and now >= self._lock.hold_until + _LOCK_FADE_S:
            self._lock = None
        if self._drag is not None and self._drag.snap_t0 is not None and now >= self._drag.snap_t0 + _DRAG_SNAP_S:
            self._drag = None
        if self._press_t0 is not None and now >= self._press_t0 + _PRESS_DOWN_S + _PRESS_UP_S:
            self._press_t0 = None
        if self._scroll is not None and now >= self._scroll.t0 + _SCROLL_DUR_S:
            self._scroll = None
        tp = self._type
        if tp is not None:
            if tp.end_t is None and now >= tp.t0 + max(tp.dur + 2.0, _TYPE_IDLE_LIMIT_S):
                tp.end_t = now
            if tp.end_t is not None and now >= tp.end_t + _TYPE_FADE_OUT_S:
                self._type = None
        look = self._look
        if look is not None:
            if now >= look.until and look.opacity.target != 0.0:
                look.opacity.set_target(0.0, now, omega=18.0)
            if look.opacity.target == 0.0 and look.opacity.settled(now, 0.01, 0.1):
                self._look = None
        if self._found and now >= self._found_off + _FOUND_OUT_S:
            self._found = []
        if self._wait_on and now >= self._wait_until:
            self._set_wait(False, now)
        self._advance_tone(now)

    def _look_wake(self, now: float, look: _LookState) -> float:
        still = look.opacity.settled(now, 0.005, 0.02) and all(s.settled(now, 0.2, 1.0) for s in look.rect)
        return max(0.0, look.until - now) if still else 0.0

    def _found_wake(self, now: float) -> float:
        """Seconds until the found marks next change. They are still for most of their life."""
        dim = self._found_t0 + _FOUND_DIM_AT_S
        if now >= self._found_off or now < self._found_t0 + _FOUND_IN_S or dim <= now < dim + _FOUND_DIM_S:
            return 0.0
        return max(0.0, min(dim if now < dim else self._found_off, self._found_off) - now)

    def next_wake(self, now: float) -> float | None:
        now = self._safe_now(now)
        if (
            self._waves or self._ripples or self._tail or self._marks
            or self._path is not None or self._drag is not None or self._lock is not None
            or self._press_t0 is not None or self._scroll is not None or self._type is not None
            or self._sweep is not None
            or not self._cursor_opacity.settled(now, 0.005, 0.02)
            or not self._rim_light.settled(now, 0.005, 0.02)
            or not self._tone_mix.settled(now, 0.005, 0.02)
            or not self._busy.settled(now, 0.005, 0.02)
        ):
            return 0.0
        waits = [self._bar.next_wake(now)] if self._mode != "background" else []
        if self._look is not None:
            waits.append(self._look_wake(now, self._look))
        if self._found:
            waits.append(self._found_wake(now))
        if self._wait_on:
            waits.append(_WAIT_SPIN_STEP_S)
        if self._mode in _ACTING and now < self._tone_t0 + _TONE_MIN_S:
            waits.append(self._tone_t0 + _TONE_MIN_S - now)
        if self._mode == "stopped" and now < self._stop_bar_until:
            waits.append(max(0.01, self._stop_bar_until - now))
        return min((w for w in waits if w is not None), default=None)

    # -- drawing -------------------------------------------------------------

    def _build_waves(self, now: float) -> list[Wave]:
        out: list[Wave] = []
        for w in self._waves:
            u = clamp((now - w.t0) / w.duration)
            p = ease_in_out_cubic(u) if w.kind == "release" else ease_out_cubic(u)
            if w.kind == "arrival":
                light = w.light0 * (1.0 - smoothstep((u - 0.55) / 0.45))
            elif w.kind == "release":
                light = w.light0 * math.sin(u * math.pi)
            else:
                light = w.light0 * (1.0 - u) * (1.0 - u)
            bend = 0.0 if self._reduced else lerp(w.bend0, w.bend1, p)
            if light > 0.003 or abs(bend) > 0.01:
                out.append(Wave(
                    x=w.x, y=w.y, radius=lerp(w.r0, w.r1, p), width=w.width, bend=bend, light=light,
                    color=_TONES[self._rim_tone],
                ))
        return out

    def _build_rims(self, now: float) -> list[Rim]:
        light = clamp(self._rim_light.at(now)) * _RIM_LIGHT
        if light <= 0.004:
            return []
        color = self._tone_color(now) if self._reduced else _TONES[self._rim_tone]
        look: dict[str, Any] = {"color": color}
        bend = ripple = 0.0
        sw = self._sweep
        if sw is not None:
            look |= {"x": sw.x, "y": sw.y, "radius": sw.radius(now), "feather": sw.feather, "outer": color}
            if sw.kind == "shift":
                look |= {"color": _TONES[1 - self._rim_tone], "outer_light": 1.0}
                ripple = _RIM_RIPPLE_U
            elif sw.kind == "arrive":
                bend = _RIM_BEND_U * (1.0 - smoothstep((now - sw.t0 - 0.45) / (_ARRIVAL_WAVE_S + _RIM_SETTLE_S - 0.45)))
            else:
                bend = _RIM_BEND_U * math.sin(clamp((now - sw.t0) / _RELEASE_S) * math.pi)
        rims: list[Rim] = []
        for m in self._monitors:
            s = m.scale if (math.isfinite(m.scale) and m.scale > 0.0) else 1.0
            rims.append(Rim(
                rect=(float(m.x), float(m.y), float(m.width), float(m.height)), depth=_RIM_DEPTH_U * s, light=light,
                bend=bend * s, ripple=ripple * s, **look,
            ))
        return rims

    def _build_look(self, now: float) -> list[Edge]:
        look = self._look
        if look is None or (op := clamp(look.opacity.at(now))) <= 0.004:
            return []
        x, y, w, h = (spring.at(now) for spring in look.rect)
        s = look.scale
        return [Edge(
            rect=(x, y, w, h), radius=12.0 * s, thickness=2.0 * s, opacity=0.95 * op,
            color=_LOOK_ON_DARK if self._dark else _LOOK_ON_LIGHT, corners=24.0 * s,
        )]

    def _build_found(self, now: float) -> tuple[list[Glint], list[Edge]]:
        glints: list[Glint] = []
        edges: list[Edge] = []
        level = 1.0 - 0.45 * smoothstep((now - self._found_t0 - _FOUND_DIM_AT_S) / _FOUND_DIM_S)
        level *= 1.0 - smoothstep((now - self._found_off) / _FOUND_OUT_S)
        for it in self._found:
            a = level * smoothstep((now - it.t_on) / _FOUND_IN_S)
            if a <= 0.01 or (self._lock is not None and _near(it.rect, self._lock.rect)):
                continue
            radius = min(4.0 * it.scale, min(it.rect[2], it.rect[3]) * 0.3)
            if self._found_words:
                glints.append(Glint(rect=it.rect, radius=radius, opacity=0.24 * a, color=NEUTRAL))
            else:
                edges.append(Edge(rect=it.rect, radius=radius, thickness=it.scale, opacity=0.62 * a, color=NEUTRAL))
        return glints, edges

    def _build_action(self, now: float) -> tuple[list[Glint], list[Edge]]:
        """Everything flat that belongs to the action being taken."""
        glints: list[Glint] = []
        edges: list[Edge] = []
        lk = self._lock
        if lk is not None:
            # The chosen control: its grey outline turns green and tightens as the cursor lands.
            u = ease_out_cubic((now - lk.t0) / max(lk.arrive_t - lk.t0, 0.120))
            op = (lerp(0.6, 1.0, u) if lk.was_found else u) * (1.0 - smoothstep((now - lk.hold_until) / _LOCK_FADE_S))
            grow = 2.0 if self._reduced else lerp(0.0 if lk.was_found else 7.0, 2.0, u)
            rect = rect_expand(lk.rect, grow * lk.scale)
            if op > 0.005:
                radius = min(6.0 * lk.scale, min(rect[2], rect[3]) * 0.3)
                color = tuple(lerp(a, b, u) for a, b in zip(NEUTRAL, ACT)) if lk.was_found else ACT
                glints.append(Glint(rect=rect, radius=radius, opacity=0.13 * op, color=ACT))
                edges.append(Edge(
                    rect=rect, radius=radius, thickness=lerp(1.0, 2.0, u) * lk.scale, opacity=op, color=color,
                ))

        for r in self._ripples:
            u = (now - r.t0) / _RIPPLE_S
            if not 0.0 <= u < 1.0:
                continue
            fade = (1.0 - u) ** 1.5
            rad = (20.0 if self._reduced else lerp(5.0, 26.0, ease_out_cubic(u))) * r.scale
            rect = (r.x - rad, r.y - rad, rad * 2.0, rad * 2.0)
            if r.solid:
                glints.append(Glint(rect=rect, radius=rad, opacity=0.26 * fade, color=ACT))
            edges.append(Edge(rect=rect, radius=rad, thickness=lerp(2.4, 1.0, u) * r.scale, opacity=0.95 * fade))

        tp = self._type
        if tp is not None and tp.rect is not None and tp.rect[2] > 2.0:
            done = 1.0 if tp.dur <= 1e-4 else clamp((now - tp.t0) / tp.dur)
            fade = 1.0 if tp.end_t is None else 1.0 - smoothstep((now - tp.end_t) / _TYPE_FADE_OUT_S)
            if fade > 0.005 and done > 0.0:
                line = 2.5 * tp.scale
                x, y, w, h = tp.rect
                rect = (x, y + h - line, max(line, w * done), line)
                glints.append(Glint(rect=rect, radius=line * 0.5, opacity=fade, color=ACT))

        for mk in self._marks:
            u = (now - mk.t0) / mk.dur
            away = 0.0 if self._reduced else 1.0 - ease_out_cubic(u / 0.7)
            edges.append(Edge(
                rect=rect_expand(mk.rect, 14.0 * away * mk.scale), radius=(8.0 + 6.0 * away) * mk.scale,
                thickness=2.0 * mk.scale, opacity=0.8 * smoothstep(u / 0.25) * (1.0 - smoothstep((u - 0.6) / 0.4)),
                color=mk.color,
            ))
        return glints, edges

    def _build_trails(self, now: float) -> list[Trail]:
        out: list[Trail] = []
        color = self._tone_color(now)
        d = self._drag
        if d is not None:
            sx, sy, ex, ey, opacity = d.start_x, d.start_y, self._x, self._y, 0.55
            if d.snap_t0 is not None:
                # The thread is pulled in to where the thing was dropped.
                u = ease_out_cubic((now - d.snap_t0) / _DRAG_SNAP_S)
                sx, sy, ex, ey, opacity = lerp(sx, d.to_x, u), lerp(sy, d.to_y, u), d.to_x, d.to_y, 0.55 * (1.0 - u)
            if opacity > 0.01:
                out.append(Trail(points=[(sx, sy), (ex, ey)], width=3.0 * d.scale, opacity=opacity, tail=1.0, color=color))
        if self._reduced or not self._tail:
            return out

        # The trail is where the cursor was over the last moments, read back from the path itself.
        # Nothing is recorded per frame, so it has no kinks at any frame rate.
        scale = self._scale_at(self._x, self._y)
        body = _CURSOR_U * 0.34 * scale  # leaves from the arrow's body, not from its tip

        def place(t: float) -> tuple[float, float]:
            t0, path = next((seg for seg in reversed(self._tail) if seg[0] <= t), self._tail[0])
            x, y, _, _ = path.sample(t - t0)
            return x + body, y + body

        step = _TAIL_S / (_TRAIL_POINTS - 1)
        pts = [place(now - _TAIL_S + i * step) for i in range(_TRAIL_POINTS)]
        length = sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))
        if length > 1.0:
            strength = smoothstep(length / (50.0 * scale))
            out.append(Trail(points=pts, width=9.0 * scale * strength, opacity=0.9 * strength, color=color))
        return out

    def _press_amount(self, now: float) -> float:
        if self._drag is not None and self._drag.active:
            return ease_out_cubic((now - self._drag.t0) / _PRESS_DOWN_S)
        if self._press_t0 is None:
            return 0.0
        dt = now - self._press_t0
        if dt < _PRESS_DOWN_S:
            return ease_out_cubic(dt / _PRESS_DOWN_S)
        return 1.0 - ease_out_cubic((dt - _PRESS_DOWN_S) / _PRESS_UP_S)

    def _build_cursor(self, now: float) -> Cursor | None:
        op = clamp(self._cursor_opacity.at(now))
        if op <= 0.004 or (self._mode in _ACTING and not self._cursor_present):
            return None
        x, y, vx, _ = self._motion_at(now)
        scale = self._scale_at(x, y)
        caret = 0.0
        if self._type is not None:
            caret = smoothstep((now - self._type.t0) / 0.12)
            if self._type.end_t is not None:
                caret *= 1.0 - smoothstep((now - self._type.end_t) / _TYPE_FADE_OUT_S)
            if self._type.rect is not None and self._type.rect[2] > 2.0:
                # The field has its own caret, and the progress line shows where the agent is.
                op *= 1.0 - caret
                if op <= 0.004:
                    return None
        wheel = wheel_pos = 0.0
        wheel_angle = math.pi * 0.5
        if self._scroll is not None:
            u = clamp((now - self._scroll.t0) / _SCROLL_DUR_S)
            wheel = smoothstep(u / 0.22) * (1.0 - smoothstep((u - 0.74) / 0.26))
            wheel_angle = self._scroll.angle
            wheel_pos = lerp(-1.0, 1.0, ease_in_out_cubic((u - 0.10) / 0.72)) * self._scroll.direction
        return Cursor(
            x=x,
            y=y,
            size=_CURSOR_U * scale,
            opacity=op,
            lean=0.0 if self._reduced else 0.20 * math.tanh(vx / (4200.0 * scale)),
            press=self._press_amount(now),
            caret=caret,
            wheel=wheel,
            wheel_angle=wheel_angle,
            wheel_pos=wheel_pos,
            busy=clamp(self._busy.at(now)) * (1.0 - caret) * (1.0 - wheel),
            spin=((now - self._wait_t0) * _WAIT_SPEED_RAD_S) % math.tau if self._wait_on else 0.0,
            color=self._tone_color(now),
        )

    def _map_to_porthole(self, frame: Frame, view: RectF, src: RectF) -> Frame:
        vx, vy, vw, vh = view
        sx, sy, sw, sh = src
        kx = vw / sw
        ky = vh / sh
        ks = min(kx, ky)

        def map_rect(r: RectF) -> RectF | None:
            x0, y0 = max(sx, r[0]), max(sy, r[1])
            x1, y1 = min(sx + sw, r[0] + r[2]), min(sy + sh, r[1] + r[3])
            if x1 <= x0 or y1 <= y0:
                return None
            return (vx + (x0 - sx) * kx, vy + (y0 - sy) * ky, (x1 - x0) * kx, (y1 - y0) * ky)

        glints = [
            replace(g, rect=r, radius=g.radius * ks) for g in frame.glints if (r := map_rect(g.rect)) is not None
        ]
        edges = [
            replace(
                e, rect=r, radius=e.radius * ks, thickness=max(1.0, e.thickness * ks),
                corners=max(5.0, e.corners * ks) if e.corners else 0.0,
            )
            for e in frame.edges if (r := map_rect(e.rect)) is not None
        ]
        cursors = [
            replace(c, x=vx + (c.x - sx) * kx, y=vy + (c.y - sy) * ky, size=max(13.0, c.size * ks))
            for c in frame.cursors if sx <= c.x <= sx + sw and sy <= c.y <= sy + sh
        ]
        return Frame(glints=glints, edges=edges, cursors=cursors)

    def frame(self, now: float) -> Frame:
        now = self._safe_now(now)
        self._settle_motion(now)
        self._advance(now)
        found_glints, found_edges = self._build_found(now)
        glints, edges = self._build_action(now)
        glints = found_glints + glints
        edges = self._build_look(now) + found_edges + edges
        cursor = self._build_cursor(now)
        cursors = [cursor] if cursor is not None else []

        if self._mode == "background":
            if self._porthole_view is None or self._porthole_source is None:
                return Frame()
            flat = Frame(glints=glints, edges=edges, cursors=cursors)
            return self._map_to_porthole(flat, self._porthole_view, self._porthole_source)

        panels, top_glints, top_edges, sprites = self._bar.build(
            now,
            point=(cursor.x, cursor.y) if cursor is not None and self._acted else None,
            target=self._lock.rect if self._lock is not None else None,
            accent=self._tone_color(now),
        )
        return Frame(
            waves=self._build_waves(now),
            rims=self._build_rims(now),
            trails=self._build_trails(now),
            glints=glints,
            edges=edges,
            panels=panels,
            top_glints=top_glints,
            top_edges=top_edges,
            sprites=sprites,
            cursors=cursors,
        )
