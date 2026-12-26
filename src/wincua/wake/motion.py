"""Pure stdlib motion math for Wake.

Imported by the MCP server as well as the wake process, so keep this module
free of Pillow, ctypes, numpy, or I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

RectF = tuple[float, float, float, float]


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def smoothstep(t: float) -> float:
    t = clamp(t)
    return t * t * (3.0 - 2.0 * t)


def ease_out_cubic(t: float) -> float:
    t = clamp(t)
    u = 1.0 - t
    return 1.0 - u * u * u


def ease_in_out_cubic(t: float) -> float:
    t = clamp(t)
    if t < 0.5:
        return 4.0 * t * t * t
    u = -2.0 * t + 2.0
    return 1.0 - (u * u * u) * 0.5


def travel_ms(distance: float, target_size: float, scale: float = 1.0) -> int:
    """Fitts-like travel duration in milliseconds, clamped to 0..160.

    Returns 0 for tiny moves (<= 12u). The server waits this long before
    clicking, so the cursor's travel animation arrives on time.
    """
    if not math.isfinite(distance) or distance <= 0.0:
        return 0
    if not math.isfinite(scale) or scale <= 0.0:
        scale = 1.0
    d = distance / scale
    if d <= 12.0:
        return 0
    if not math.isfinite(target_size) or target_size <= 0.0:
        w = 32.0
    else:
        w = max(8.0, target_size / scale)
    index = math.log2(1.0 + d / w)
    return min(160, int(round(28.0 + 28.0 * index)))


def spring_eval(
    x0: float,
    v0: float,
    target: float,
    dt: float,
    omega: float = 28.0,
    zeta: float = 1.0,
) -> tuple[float, float]:
    """Closed-form damped harmonic oscillator step.

    Independent of frame rate: evaluating dt=1/30 once matches dt=1/120 four times.
    Returns (position, velocity) at t + dt.
    """
    if dt <= 0.0 or omega <= 0.0:
        return x0, v0
    dx = x0 - target
    if abs(dx) < 1e-6 and abs(v0) < 1e-5:
        return target, 0.0
    if zeta < 1.0 - 1e-4:
        wd = omega * math.sqrt(1.0 - zeta * zeta)
        e = math.exp(-zeta * omega * dt)
        c = math.cos(wd * dt)
        s = math.sin(wd * dt)
        b = (v0 + zeta * omega * dx) / wd
        x = target + e * (dx * c + b * s)
        v = e * ((b * wd - zeta * omega * dx) * c - (dx * wd + zeta * omega * b) * s)
    elif zeta <= 1.0 + 1e-4:
        # Critically damped: snappy settle with zero overshoot.
        e = math.exp(-omega * dt)
        c2 = v0 + omega * dx
        x = target + e * (dx + c2 * dt)
        v = e * (c2 - omega * (dx + c2 * dt))
    else:
        root = math.sqrt(zeta * zeta - 1.0)
        r1 = -omega * (zeta - root)
        r2 = -omega * (zeta + root)
        c2 = (v0 - r1 * dx) / (r2 - r1)
        c1 = dx - c2
        e1 = math.exp(r1 * dt)
        e2 = math.exp(r2 * dt)
        x = target + c1 * e1 + c2 * e2
        v = c1 * r1 * e1 + c2 * r2 * e2
    if not (math.isfinite(x) and math.isfinite(v)):
        return target, 0.0
    return x, v


@dataclass(slots=True)
class Spring1D:
    """Rate-independent 1D spring anchored at an explicit timestamp."""

    value: float
    velocity: float = 0.0
    target: float | None = None
    t0: float = 0.0
    omega: float = 28.0
    zeta: float = 1.0
    _x0: float = 0.0
    _v0: float = 0.0

    def __post_init__(self) -> None:
        self._x0 = self.value
        self._v0 = self.velocity
        if self.target is None:
            self.target = self.value

    def set_target(self, target: float, now: float, omega: float | None = None, zeta: float | None = None) -> None:
        cur_x, cur_v = self.sample(now)
        self._x0 = cur_x
        self._v0 = cur_v
        self.value = cur_x
        self.velocity = cur_v
        self.target = target
        self.t0 = now
        if omega is not None:
            self.omega = omega
        if zeta is not None:
            self.zeta = zeta

    def snap(self, value: float, now: float, velocity: float = 0.0) -> None:
        self._x0 = value
        self._v0 = velocity
        self.value = value
        self.velocity = velocity
        self.target = value
        self.t0 = now

    def impulse(self, dv: float, now: float) -> None:
        cur_x, cur_v = self.sample(now)
        self._x0 = cur_x
        self._v0 = cur_v + dv
        self.value = cur_x
        self.velocity = self._v0
        self.t0 = now

    def sample(self, now: float) -> tuple[float, float]:
        dt = now - self.t0
        tgt = self.value if self.target is None else self.target
        if dt <= 0.0:
            return self._x0, self._v0
        x, v = spring_eval(self._x0, self._v0, tgt, dt, self.omega, self.zeta)
        if abs(x - tgt) <= 1e-4 and abs(v) <= 1e-3:
            return tgt, 0.0
        return x, v

    def at(self, now: float) -> float:
        return self.sample(now)[0]

    def settled(self, now: float, pos_eps: float = 0.01, vel_eps: float = 0.05) -> bool:
        tgt = self.value if self.target is None else self.target
        x, v = self.sample(now)
        return abs(x - tgt) <= pos_eps and abs(v) <= vel_eps


def _hermite_basis(u: float) -> tuple[float, float, float, float]:
    """Cubic Hermite values (h00, h10, h01, h11) on u in [0, 1]."""
    u2 = u * u
    u3 = u2 * u
    return (2.0 * u3 - 3.0 * u2 + 1.0, u3 - 2.0 * u2 + u, -2.0 * u3 + 3.0 * u2, u3 - u2)


def _quintic_hermite_1d(p0: float, v0: float, p1: float, T: float, u: float) -> tuple[float, float]:
    """Quintic Hermite from (p0, v0, 0) to (p1, 0, 0) over duration T; returns (pos, vel)."""
    u2 = u * u
    u3 = u2 * u
    u4 = u3 * u
    u5 = u4 * u
    d = p1 - p0
    m0 = v0 * T
    h0 = 1.0 - 10.0 * u3 + 15.0 * u4 - 6.0 * u5
    h1 = u - 6.0 * u3 + 8.0 * u4 - 3.0 * u5
    h2 = 10.0 * u3 - 15.0 * u4 + 6.0 * u5
    x = p0 * h0 + m0 * h1 + p1 * h2
    # Derivative w.r.t. u, divided by T
    dh0 = -30.0 * u2 + 60.0 * u3 - 30.0 * u4
    dh1 = 1.0 - 18.0 * u2 + 32.0 * u3 - 15.0 * u4
    dh2 = 30.0 * u2 - 60.0 * u3 + 30.0 * u4
    v = (p0 * dh0 + m0 * dh1 + p1 * dh2) / T
    _ = d
    return x, v


@dataclass(slots=True)
class ArcPath:
    """Quintic Hermite travel path with exact endpoint velocity continuity and gentle side arc.

    At t=0: pos=start, vel=v0, accel=0. At t=T: pos=end, vel=0, accel=0.
    The sideways arc is u^2 * (1-u)^2 * 16 * bow, which has zero value and zero slope at both ends.
    """

    start: tuple[float, float]
    end: tuple[float, float]
    v0: tuple[float, float]
    duration: float
    nx: float
    ny: float
    bow: float

    @classmethod
    def build(
        cls,
        start: tuple[float, float],
        end: tuple[float, float],
        v0: tuple[float, float] = (0.0, 0.0),
        duration_s: float = 0.16,
        scale: float = 1.0,
    ) -> ArcPath:
        T = max(1e-4, duration_s)
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        dist = math.hypot(dx, dy)
        if dist < 1e-3:
            return cls(start, end, v0, T, 0.0, 0.0, 0.0)

        nx = -dy / dist
        ny = dx / dist
        bow = min(56.0 * scale, dist * 0.11)
        if (v0[0] * nx + v0[1] * ny) < 0.0:
            nx, ny = -nx, -ny
        elif abs(v0[0]) + abs(v0[1]) < 1.0 and (dx > 0.0) != (dy > 0.0):
            nx, ny = -nx, -ny

        # Bound extreme backward velocity so reversal bends tightly without flying off-screen.
        vx, vy = v0
        v_mag = math.hypot(vx, vy)
        max_v = max(dist / T * 2.2, 4800.0 * scale)
        if v_mag > max_v and v_mag > 1e-6:
            # Keep direction, limit magnitude softly only above extreme speeds.
            s = max_v / v_mag
            vx *= s
            vy *= s

        return cls(start, end, (vx, vy), T, nx, ny, bow)

    def sample(self, dt: float) -> tuple[float, float, float, float]:
        """Return (x, y, vx, vy) at elapsed time dt in seconds."""
        if dt <= 0.0:
            return self.start[0], self.start[1], self.v0[0], self.v0[1]
        if dt >= self.duration:
            return self.end[0], self.end[1], 0.0, 0.0
        u = dt / self.duration
        x, vx = _quintic_hermite_1d(self.start[0], self.v0[0], self.end[0], self.duration, u)
        y, vy = _quintic_hermite_1d(self.start[1], self.v0[1], self.end[1], self.duration, u)
        if self.bow != 0.0:
            om = 1.0 - u
            bump = 16.0 * u * u * om * om
            dbump_dt = 32.0 * u * om * (1.0 - 2.0 * u) / self.duration
            x += self.nx * self.bow * bump
            y += self.ny * self.bow * bump
            vx += self.nx * self.bow * dbump_dt
            vy += self.ny * self.bow * dbump_dt
        return x, y, vx, vy


def rect_center(r: RectF) -> tuple[float, float]:
    return (r[0] + r[2] * 0.5, r[1] + r[3] * 0.5)


def rect_expand(r: RectF, pad: float) -> RectF:
    return (r[0] - pad, r[1] - pad, r[2] + 2.0 * pad, r[3] + 2.0 * pad)


def rect_intersects(a: RectF, b: RectF) -> bool:
    return (
        a[0] < b[0] + b[2]
        and a[0] + a[2] > b[0]
        and a[1] < b[1] + b[3]
        and a[1] + a[3] > b[1]
    )


def point_to_rect_distance(x: float, y: float, r: RectF) -> float:
    dx = max(r[0] - x, 0.0, x - (r[0] + r[2]))
    dy = max(r[1] - y, 0.0, y - (r[1] + r[3]))
    return math.hypot(dx, dy)


def furthest_corner_distance(x: float, y: float, r: RectF) -> float:
    rx0, ry0 = r[0], r[1]
    rx1, ry1 = r[0] + r[2], r[1] + r[3]
    dx = max(abs(x - rx0), abs(x - rx1))
    dy = max(abs(y - ry0), abs(y - ry1))
    return math.hypot(dx, dy)


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    """WCAG 2.1 relative luminance for sRGB floats in 0..1."""
    def chan(c: float) -> float:
        c = clamp(c, 0.0, 1.0)
        return c / 12.92 if c <= 0.03928 else math.pow((c + 0.055) / 1.055, 2.4)

    return 0.2126 * chan(rgb[0]) + 0.7152 * chan(rgb[1]) + 0.0722 * chan(rgb[2])


def contrast_ratio(rgb1: tuple[float, float, float], rgb2: tuple[float, float, float]) -> float:
    """WCAG 2.1 contrast ratio between two sRGB float triples in 0..1."""
    l1 = relative_luminance(rgb1)
    l2 = relative_luminance(rgb2)
    hi = max(l1, l2)
    lo = min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)
