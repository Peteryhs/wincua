"""The status capsule: one line at the bottom of the screen saying what the agent is doing."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .model import ACT, Edge, Glint, Monitor, Panel, RectF, Sprite
from .motion import Spring1D, clamp, ease_out_cubic, rect_expand, rect_intersects, smoothstep
from .text import SpriteCache, theme_colors

_HEIGHT_U = 40.0
_MARGIN_U = 20.0
_AVOID_U = 36.0
_PAD_LEFT_U = 15.0
_PAD_RIGHT_U = 17.0
_MARK_U = 14.0  # box around the dot or the progress ring
_MARK_GAP_U = 9.0
_SAY_GAP_U = 10.0
_HINT_GAP_U = 22.0
_WIDTH_STEP_U = 32.0  # widths snap to this, so the capsule does not twitch with every new line
_MAX_SAY_U = 300.0
_MAX_ACTION_U = 340.0
_MAX_ACTION_AFTER_SAY_U = 260.0
_RISE_U = 8.0
_TEXT_XFADE_S = 0.160
_FLIP_OUT_S = 0.110
_FLIP_IN_S = 0.200
_REDUCED_FADE_S = 0.180


@dataclass(slots=True)
class _TextSlot:
    current: str = ""
    prev: str = ""
    change_t: float = -10.0

    def set(self, text: str, now: float) -> None:
        clean = text.replace("\u2014", "-").strip()
        if clean != self.current:
            self.prev, self.current, self.change_t = self.current, clean, now

    def swap(self, now: float) -> float:
        """0..1 progress from the previous text to the current one."""
        return clamp((now - self.change_t) / _TEXT_XFADE_S)


class StatusBar:
    """[dot or progress ring]  headline  action            Esc to stop"""

    def __init__(self, monitors: list[Monitor], *, dark: bool = True, reduced_motion: bool = False) -> None:
        self._monitors = monitors
        self._dark = dark
        self._reduced = reduced_motion
        self._sprites = SpriteCache()

        self._opacity = Spring1D(0.0, target=0.0, omega=22.0, zeta=1.0)
        self._width = Spring1D(0.0, target=0.0, omega=26.0, zeta=1.0)
        self._ring = Spring1D(0.0, target=0.0, omega=18.0, zeta=1.0)
        self._monitor_idx = 0
        self._fresh = True  # no size on screen yet, so do not animate from the last one
        self._at_top = False
        self._flip_t0: float | None = None
        self._flip_done = True
        self._show_t0 = -10.0

        self._say = _TextSlot()
        self._action = _TextSlot()
        self._step: int | None = None
        self._steps: int | None = None
        self._stop_mode = False
        self._stop_until = -1.0
        self._hint = ""

    @property
    def action_text(self) -> str:
        return self._action.current

    def take_images(self) -> dict[str, Any]:
        return self._sprites.take_pending()

    def set_monitor(self, idx: int) -> None:
        if 0 <= idx < len(self._monitors) and idx != self._monitor_idx:
            self._monitor_idx = idx
            self._fresh = True

    def show(self, now: float, *, fade_s: float = 0.200, hint: str = "Esc to stop") -> None:
        self._stop_mode = False
        self._hint = hint
        if self._opacity.at(now) < 0.05:
            self._show_t0 = now
            self._fresh = True
        omega = 4.6 / max(0.05, _REDUCED_FADE_S if self._reduced else fade_s)
        self._opacity.set_target(1.0, now, omega=omega, zeta=1.0)

    def hide(self, now: float, *, fade_s: float = 0.220) -> None:
        omega = 4.6 / max(0.05, _REDUCED_FADE_S if self._reduced else fade_s)
        self._opacity.set_target(0.0, now, omega=omega, zeta=1.0)

    def show_stop(self, message: str, now: float, hold_s: float = 1.400) -> None:
        self._stop_mode = True
        self._stop_until = now + hold_s
        self._step = self._steps = None
        self._say.set("", now)
        self._action.set(message, now)
        self._say.prev = self._action.prev = ""
        self._opacity.snap(1.0, now)

    def clear_text(self, now: float) -> None:
        """Forget the previous session's text."""
        self._say.set("", now)
        self._action.set("", now)
        self._step = self._steps = None

    def set_say(self, text: str | None, now: float) -> None:
        self._say.set("" if text is None else str(text), now)

    def set_action(self, text: str | None, step: int | None, steps: int | None, now: float) -> None:
        if text is not None:
            self._action.set(str(text), now)
        steps = steps if (steps is not None and steps > 0) else None
        if steps is None:
            self._step = self._steps = None
            return
        # `step` is the one running now, so only the steps before it are finished.
        done = clamp(((step or 1) - 1) / steps)
        if self._steps is None or self._reduced:
            self._ring.snap(done, now)
        else:
            self._ring.set_target(done, now)
        self._step, self._steps = step, steps

    def next_wake(self, now: float) -> float | None:
        if (
            not self._opacity.settled(now, 0.005, 0.02)
            or not self._width.settled(now, 0.5, 1.0)
            or not self._ring.settled(now, 0.002, 0.02)
            or self._say.prev or self._action.prev
            or self._flip_t0 is not None
        ):
            return 0.0
        if self._stop_mode:
            return max(0.01, self._stop_until - now)
        return None

    def _advance(self, now: float) -> None:
        for slot in (self._say, self._action):
            if slot.prev and slot.swap(now) >= 1.0:
                slot.prev = ""
        if self._stop_mode and now >= self._stop_until:
            self._stop_mode = False
            self.hide(now, fade_s=0.220)

    def _choose_side(
        self, now: float, bottom: RectF, top: RectF, avoid: float,
        point: tuple[float, float] | None, target: RectF | None,
    ) -> float:
        """Move out of the way by fading, never by flying across the screen. Returns 0..1 visibility.

        It stays where it is until something gets close, so working near an edge does not make it hop.
        """
        def blocked(area: RectF) -> bool:
            zone = rect_expand(area, avoid)
            at = (point[0], point[1], 0.01, 0.01) if point is not None else None
            return (at is not None and rect_intersects(zone, at)) or (target is not None and rect_intersects(zone, target))

        want_top = self._at_top
        if blocked(top if self._at_top else bottom) and not blocked(bottom if self._at_top else top):
            want_top = not self._at_top
        if self._fresh:
            self._at_top, self._flip_t0 = want_top, None
            return 1.0
        if self._flip_t0 is None:
            if want_top == self._at_top:
                return 1.0
            self._flip_t0, self._flip_done = now, False
        dt = now - self._flip_t0
        if dt < _FLIP_OUT_S:
            return 1.0 - smoothstep(dt / _FLIP_OUT_S)
        if not self._flip_done:
            self._at_top, self._flip_done = want_top, True
            self._show_t0 = self._flip_t0 + _FLIP_OUT_S
        if dt >= _FLIP_OUT_S + _FLIP_IN_S:
            self._flip_t0 = None
            return 1.0
        return smoothstep((dt - _FLIP_OUT_S) / _FLIP_IN_S)

    def build(
        self,
        now: float,
        *,
        point: tuple[float, float] | None = None,
        target: RectF | None = None,
        accent: tuple[float, float, float] = ACT,
    ) -> tuple[list[Panel], list[Glint], list[Edge], list[Sprite]]:
        self._advance(now)
        op = clamp(self._opacity.at(now))
        if op <= 0.004:
            return [], [], [], []

        m = self._monitors[self._monitor_idx]
        s = m.scale if (math.isfinite(m.scale) and m.scale > 0.0) else 1.0
        wx, wy, ww, wh = (float(v) for v in (m.work or (m.x, m.y, m.width, m.height)))
        theme = theme_colors(self._dark)
        fit = min(1.0, ww / s / 760.0)  # narrow screens get shorter lines

        def text(label: str, weight: int, color: tuple[float, float, float], limit: float, size: float = 13.5):
            return self._sprites.get_text(label, size_u=size, scale=s, weight=weight, color=color, max_width_u=limit) if label else None

        has_say = bool(self._say.current)
        say = text(self._say.current, 600, theme.primary, _MAX_SAY_U * fit)
        say_prev = text(self._say.prev, 600, theme.primary, _MAX_SAY_U * fit)
        act_color = theme.secondary if has_say else theme.primary
        act_limit = (_MAX_ACTION_AFTER_SAY_U if has_say else _MAX_ACTION_U) * fit
        action_label = self._action.current or ("" if has_say else "Agent has control")
        act = text(action_label, 400 if has_say else 500, act_color, act_limit)
        act_prev = text(self._action.prev, 400 if has_say else 500, act_color, act_limit)
        hint = None if self._stop_mode else text(self._hint, 400, theme.secondary, 120.0, 12.0)

        text_x = (_PAD_LEFT_U + _MARK_U + _MARK_GAP_U) * s
        say_w = say[1] + _SAY_GAP_U * s if say else 0.0
        body_w = text_x + say_w + (act[1] if act else -_SAY_GAP_U * s)
        if hint:
            want_w = body_w + (_HINT_GAP_U + _PAD_RIGHT_U) * s + hint[1]
            want_w = math.ceil(want_w / (_WIDTH_STEP_U * s)) * _WIDTH_STEP_U * s
        else:
            want_w = body_w + (_PAD_RIGHT_U + 4.0) * s
        want_w = min(ww - 32.0 * s, want_w)
        h = round(_HEIGHT_U * s)

        def area(top: bool, width: float) -> RectF:
            y = wy + _MARGIN_U * s if top else wy + wh - _MARGIN_U * s - h
            return (wx + (ww - width) * 0.5, y, width, float(h))

        shown = self._choose_side(now, area(False, want_w), area(True, want_w), _AVOID_U * s, point, target)
        if self._fresh or self._reduced:
            self._width.snap(want_w, now)
            self._fresh = False
        elif abs((self._width.target or 0.0) - want_w) > 0.5:
            self._width.set_target(want_w, now)
        w = self._width.at(now)
        x, y, _, _ = area(self._at_top, w)
        x = float(round(x))
        if not self._reduced:
            rise = (1.0 - ease_out_cubic((now - self._show_t0) / 0.320)) * _RISE_U * s
            y += -rise if self._at_top else rise
        op *= shown

        panels = [Panel(rect=(x, y, w, float(h)), radius=h * 0.5, opacity=op, fill=theme.panel, border=theme.border)]
        mid = y + h * 0.5
        glints, edges = self._build_mark(now, x + (_PAD_LEFT_U + _MARK_U * 0.5) * s, mid, s, op, theme.secondary, accent)

        sprites: list[Sprite] = []

        def put(sprite: tuple[str, int, int] | None, left: float, alpha: float, dy: float = 0.0) -> None:
            if sprite is not None and alpha > 0.01:
                key, sw, sh = sprite
                # Whole pixels keep the text sharp.
                at = (float(round(left)), float(round(mid - sh * 0.5 + dy)), float(sw), float(sh))
                sprites.append(Sprite(key, at, op * alpha))

        def put_slot(slot: _TextSlot, cur, prev, left: float) -> None:
            u = slot.swap(now)
            lift = 0.0 if self._reduced else 5.0 * s
            put(prev, left, 1.0 - smoothstep(u * 2.0), -lift * smoothstep(u))
            put(cur, left, smoothstep((u - 0.25) / 0.75) if slot.prev else 1.0, lift * (1.0 - ease_out_cubic(u)))

        put_slot(self._say, say, say_prev, x + text_x)
        put_slot(self._action, act, act_prev, x + text_x + say_w)
        if hint:
            put(hint, x + w - _PAD_RIGHT_U * s - hint[1], 1.0)
        return panels, glints, edges, sprites

    def _build_mark(
        self, now: float, cx: float, cy: float, s: float, op: float,
        muted: tuple[float, float, float], accent: tuple[float, float, float],
    ) -> tuple[list[Glint], list[Edge]]:
        """A dot while working; during run_steps, a ring that fills as steps finish."""
        if self._steps is None:
            r = 3.5 * s
            color = muted if self._stop_mode else accent
            return [Glint(rect=(cx - r, cy - r, r * 2.0, r * 2.0), radius=r, opacity=op, color=color)], []
        r = 5.75 * s
        rect = (cx - r, cy - r, r * 2.0, r * 2.0)
        ring = Edge(rect=rect, radius=r, thickness=2.25 * s, opacity=op * 0.28, color=muted)
        done = clamp(self._ring.at(now))
        # Edge grows both ways from `start` (0 = the top), so the start turns with it to fill clockwise.
        fill = Edge(rect=rect, radius=r, thickness=2.25 * s, progress=done, start=done * 0.5, opacity=op, color=accent)
        return [], [ring, fill]
