"""Marks the agent draws on the user's screen: what they are, where their labels go, and how they look.

An annotation is a plain dict in screen-absolute physical pixels. This module only uses Pillow and the
standard library, so it can be tested without a desktop. overlay.py puts the result on screen.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

from .wake.text import read_dark_theme, render_text_sprite, theme_colors, wrap_text

KINDS = ("box", "circle", "highlight", "arrow", "pen", "text")
SIDES = ("below", "above", "right", "left")

Color = tuple[int, int, int, int]
Box = tuple[int, int, int, int]  # x, y, width, height

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "green": (11, 136, 83),  # the default, and Wake's own colour
    "orange": (255, 115, 42),
    "red": (240, 62, 62),
    "yellow": (250, 196, 28),
    "blue": (46, 134, 245),
    "cyan": (34, 178, 212),
    "magenta": (226, 60, 150),
    "pink": (244, 114, 182),
    "purple": (150, 92, 230),
    "white": (255, 255, 255),
    "black": (20, 20, 22),
    "gray": (142, 142, 147),
    "grey": (142, 142, 147),
}
_HIGHLIGHT_ALPHA = 64

# Sizes in units of 1/96 inch, multiplied by the monitor's scaling.
_LINE_U = 2.5
_PEN_U = 4.0
_MARKER_U = 14.0
_FONT_U = 14.0
_PADDING_U = {"box": 4.0, "circle": 8.0, "highlight": 2.0}
_LABEL_GAP_U = 8.0
_ARROW_GAP_U = 62.0
_LABEL_WIDTH_U = 300.0
_LABEL_PAD_X_U = 13.0
_LABEL_PAD_Y_U = 8.0
_DOT_U = 7.0
_BADGE_U = 20.0
_MARK_GAP_U = 8.0
_SCREEN_MARGIN_U = 12.0
_BAR_MARGIN_U = 72.0  # keeps labels off Wake's status bar
_SHADOW_U = 14.0
_SS = 3


def parse_color(value: Any, alpha: int = 255) -> Color:
    """Parse a colour name, '#RRGGBB', or '#RRGGBBAA'. alpha applies unless the value has its own."""
    text = str(value or "green").strip().lower()
    if text in _NAMED_COLORS:
        return (*_NAMED_COLORS[text], alpha)
    digits = text.removeprefix("#")
    if text.startswith("#") and len(digits) in (6, 8):
        try:
            channels = tuple(bytes.fromhex(digits))
        except ValueError:
            channels = ()
        if len(channels) == 4:
            return channels
        if len(channels) == 3:
            return (*channels, alpha)
    names = ", ".join(sorted(_NAMED_COLORS))
    raise ValueError(f"Invalid color {value!r}; use a name ({names}) or '#RRGGBB'/'#RRGGBBAA'")


def _box(rect: Any) -> Box:
    if isinstance(rect, dict):
        return tuple(round(float(rect.get(k) or 0)) for k in ("x", "y", "width", "height"))
    if hasattr(rect, "width"):
        return (rect.x, rect.y, rect.width, rect.height)
    return tuple(rect)


def _as_rect(box: Box) -> dict[str, int]:
    return dict(zip(("x", "y", "width", "height"), box))


def _grow(box: Box, by: float) -> Box:
    by = round(by)
    return (box[0] - by, box[1] - by, box[2] + 2 * by, box[3] + 2 * by)


def _overlap(a: Box, b: Box) -> int:
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return max(0, w) * max(0, h)


# -- labels ------------------------------------------------------------------


@lru_cache(maxsize=128)
def _text_line(text: str, size_u: float, scale: float, color: tuple[float, float, float]) -> Image.Image:
    return render_text_sprite(text, size_u=size_u, scale=scale, weight=500, color=color, max_width_u=2000.0)


@lru_cache(maxsize=64)
def _label_layout(text: str, number: int | None, font_px: int, scale: float) -> tuple[tuple[str, ...], int, int, int]:
    """Return (lines, line height, width, height) of a label in pixels."""
    size_u = font_px / scale
    lines = tuple(wrap_text(text, _LABEL_WIDTH_U * max(1.0, size_u / _FONT_U), size_u=size_u, scale=scale, weight=500))
    sprites = [_text_line(line, size_u, scale, (0.0, 0.0, 0.0)) for line in lines]
    pad = 2 * max(2, round(2.0 * scale))  # the sprites' own margin
    line_h = max((sp.height for sp in sprites), default=0) - pad
    mark = (_BADGE_U if number is not None else _DOT_U) * scale
    width = 2 * _LABEL_PAD_X_U * scale + mark + _MARK_GAP_U * scale + max((sp.width for sp in sprites), default=0) - pad
    height = max(line_h * len(lines), mark) + 2 * _LABEL_PAD_Y_U * scale
    return lines, line_h, round(width), round(height)


def _place_label(
    target: Box, size: tuple[int, int], gap: float, side: str | None, bounds: Box | None, avoid: Sequence[Box],
    clutter: Callable[[list[Box]], list[float]] | None, scale: float,
) -> tuple[Box, str]:
    """Put a label next to target: on the asked side, or where it covers the least. Returns it and the side."""
    x, y, w, h = target
    lw, lh = size
    cx, cy = x + w / 2, y + h / 2
    spots = {
        "below": (cx - lw / 2, y + h + gap),
        "above": (cx - lw / 2, y - lh - gap),
        "right": (x + w + gap, cy - lh / 2),
        "left": (x - lw - gap, cy - lh / 2),
    }
    if bounds is not None:
        margin = _SCREEN_MARGIN_U * scale
        x0, y0 = bounds[0] + margin, bounds[1] + margin
        x1 = max(x0, bounds[0] + bounds[2] - margin - lw)
        y1 = max(y0, bounds[1] + bounds[3] - _BAR_MARGIN_U * scale - lh)
        spots = {name: (min(max(px, x0), x1), min(max(py, y0), y1)) for name, (px, py) in spots.items()}
    boxes = {name: (round(px), round(py), lw, lh) for name, (px, py) in spots.items()}
    # Pushed back on screen, a label can end up over its own target, which is worst of all.
    if side is not None and not _overlap(boxes[side], target):
        return boxes[side], side
    covers = dict(zip(boxes, clutter(list(boxes.values())))) if clutter is not None else {}

    def cost(name: str) -> float:
        box = boxes[name]
        # Text rarely fills more than a sixth of its area, hence the 3.
        content = 3 * round(covers.get(name, 0.0), 2) * lw * lh
        return 4 * _overlap(box, target) + sum(_overlap(box, other) for other in avoid) + content

    best = min(boxes, key=cost)
    return boxes[best], best


def _curve(a: tuple[float, float], b: tuple[float, float], bow: float) -> list[tuple[float, float]]:
    mx, my = (a[0] + b[0]) / 2 - (b[1] - a[1]) * bow, (a[1] + b[1]) / 2 + (b[0] - a[0]) * bow
    out = []
    for i in range(25):
        t = i / 24
        p, q, r = (1 - t) ** 2, 2 * t * (1 - t), t * t
        out.append((round(p * a[0] + q * mx + r * b[0], 1), round(p * a[1] + q * my + r * b[1], 1)))
    return out


def _smooth(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """A Catmull-Rom curve through the points, so a few of them already read as a hand-drawn line."""
    if len(points) < 3:
        return points
    ends = [points[0], *points, points[-1]]
    out = [points[0]]
    for p0, p1, p2, p3 in zip(ends, ends[1:], ends[2:], ends[3:]):
        n = max(2, min(24, round(math.dist(p1, p2) / 6)))
        for i in range(1, n + 1):
            t = i / n
            out.append(tuple(
                0.5 * (2 * b + (c - a) * t + (2 * a - 5 * b + 4 * c - d) * t * t + (3 * b - a - 3 * c + d) * t**3)
                for a, b, c, d in zip(p0, p1, p2, p3)
            ))
    return out


def _edge_point(box: Box, toward: tuple[float, float], gap: float) -> tuple[float, float]:
    """Where a line from toward to the middle of box meets the box, stopping gap short of it."""
    cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
    dx, dy = toward[0] - cx, toward[1] - cy
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return cx, cy
    reach = min(box[2] / 2 / abs(dx) if dx else math.inf, box[3] / 2 / abs(dy) if dy else math.inf) + gap / dist
    return cx + dx * reach, cy + dy * reach


# -- making ------------------------------------------------------------------


def make_annotation(
    kind: str,
    *,
    rect: Any = None,
    points: Iterable[Any] | None = None,
    text: str | None = None,
    color: Any = None,
    number: int | None = None,
    side: str | None = None,
    thickness: float | None = None,
    font_size: float | None = None,
    scale: float = 1.0,
    bounds: Any = None,
    avoid: Sequence[Box] = (),
    clutter: Callable[[list[Box]], list[float]] | None = None,
    dark: bool | None = None,
) -> dict[str, Any]:
    """Validate the request and work out the final geometry, including where the label goes.

    rect is what to mark, points a path for pen, highlight, or arrow. bounds is the monitor, avoid the
    areas other annotations take up, and clutter tells how much the app shows in each of some areas (0
    to 1); all three only affect where a label ends up.
    """
    kind = str(kind).strip().lower()
    if kind not in KINDS:
        raise ValueError(f"Invalid annotation kind {kind!r}; expected one of {list(KINDS)}")
    if side is not None and side not in SIDES:
        raise ValueError(f"Invalid side {side!r}; expected one of {list(SIDES)}")
    text = str(text).strip() if text is not None else ""
    if kind == "text" and not text:
        raise ValueError("kind 'text' needs text")
    path = [tuple(float(v) for v in ((p["x"], p["y"]) if isinstance(p, dict) else p)) for p in points or ()]
    if path and (kind not in ("pen", "highlight", "arrow") or len(path) < 2 or len(set(path)) < 2):
        raise ValueError("points draws a pen, highlight, or arrow through at least 2 different {x, y} points")
    if not path and (kind == "pen" or rect is None):
        raise ValueError(f"{kind} needs {'points' if kind == 'pen' else 'something to mark'}")
    target = None if path else _box(rect)
    if target and kind in ("box", "circle", "highlight") and (target[2] <= 0 or target[3] <= 0):
        raise ValueError(f"{kind} needs an area; pass width and height, or mark an element")

    limits = _box(bounds) if bounds is not None else None
    default_line = {"pen": _PEN_U, "arrow": _PEN_U, "highlight": _MARKER_U}.get(kind, _LINE_U) * scale
    font_px = max(8, min(200, round(font_size if font_size is not None else _FONT_U * scale)))
    annot: dict[str, Any] = {
        "kind": kind,
        "color": list(parse_color(color, _HIGHLIGHT_ALPHA if kind == "highlight" else 255)),
        "thickness": max(1, min(64, round(thickness if thickness is not None else default_line))),
        "scale": scale,
        "dark": read_dark_theme() if dark is None else dark,
    }
    if number is not None:
        annot["number"] = int(number)
    size = None
    if text:
        annot["text"], annot["font_size"] = text, font_px
        _, _, width, height = _label_layout(text, annot.get("number"), font_px, scale)
        size = (width, height)

    if target is not None and kind in _PADDING_U:
        target = _grow(target, _PADDING_U[kind] * scale)
        annot["rect"] = _as_rect(target)
    if path:
        annot["points"] = path

    if kind == "arrow" and not path:
        gap = _ARROW_GAP_U * scale
        label, placed = _place_label(target, size or (1, 1), gap, side, limits, avoid, clutter if size else None, scale)
        start = _edge_point(label, (target[0] + target[2] / 2, target[1] + target[3] / 2), 4.0 * scale if size else 0.0)
        annot["points"] = _curve(start, _edge_point(target, start, 5.0 * scale), 0.12)
        if size:
            annot["label_rect"], annot["_side"] = _as_rect(label), placed
    elif size and kind == "text" and target[2] <= 0 and target[3] <= 0 and side is None:
        x, y = target[:2]
        if limits is not None:
            x = min(max(x, limits[0]), max(limits[0], limits[0] + limits[2] - size[0]))
            y = min(max(y, limits[1]), max(limits[1], limits[1] + limits[3] - size[1]))
        annot["label_rect"] = _as_rect((x, y, *size))
    elif size:
        near = target or (*(round(v) for v in path[0]), 0, 0)
        label, placed = _place_label(near, size, _LABEL_GAP_U * scale, side, limits, avoid, clutter, scale)
        annot["label_rect"], annot["_side"] = _as_rect(label), placed
    return annot


def occupied(annot: dict[str, Any]) -> list[Box]:
    """Areas a new label should stay out of."""
    return [_box(annot[k]) for k in ("rect", "label_rect") if k in annot]


def bounds_of(annot: dict[str, Any]) -> Box:
    """Everything the annotation paints, including shadows."""
    xs, ys = [], []
    for x, y, w, h in occupied(annot):
        xs += [x, x + w]
        ys += [y, y + h]
    for x, y in annot.get("points", ()):
        xs.append(x)
        ys.append(y)
    if "number" in annot and "label_rect" not in annot:
        x, y = _box(annot["rect"])[:2] if annot.get("rect") else annot["points"][0]
        reach = (_BADGE_U / 2 + 1.5) * annot["scale"]
        xs += [x - reach, x + reach]
        ys += [y - reach, y + reach]
    pad = 3 * annot["thickness"] + _SHADOW_U * annot["scale"]
    x0, y0 = math.floor(min(xs) - pad), math.floor(min(ys) - pad)
    return (x0, y0, math.ceil(max(xs) + pad) - x0, math.ceil(max(ys) + pad) - y0)


def shifted(annot: dict[str, Any], dx: int, dy: int) -> dict[str, Any]:
    """The same annotation after its window moved."""
    out = dict(annot)
    for key in ("rect", "label_rect"):
        if key in out:
            out[key] = {**out[key], "x": out[key]["x"] + dx, "y": out[key]["y"] + dy}
    if "points" in out:
        out["points"] = [(x + dx, y + dy) for x, y in out["points"]]
    target = out.get("_target")
    if target:
        target = dict(target)
        if target.get("rect"):
            target["rect"] = {**target["rect"], "x": target["rect"]["x"] + dx, "y": target["rect"]["y"] + dy}
        if target.get("points"):
            target["points"] = [(x + dx, y + dy) for x, y in target["points"]]
        out["_target"] = target
    return out


def summary(annot: dict[str, Any]) -> dict[str, Any]:
    """What the agent gets to see."""
    out = {k: annot[k] for k in ("id", "kind", "text", "number", "rect", "label_rect") if k in annot}
    if annot.get("_hidden"):
        out["visible"] = False
        out["note"] = "Its window is covered or minimized; the mark shows again when the window does."
    return out


# -- drawing -----------------------------------------------------------------


def _paste(base: Image.Image, layer: Image.Image, x: int, y: int) -> None:
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(base.width, x + layer.width), min(base.height, y + layer.height)
    if x1 > x0 and y1 > y0:
        base.alpha_composite(layer.crop((x0 - x, y0 - y, x1 - x, y1 - y)), (x0, y0))


def _stamp(base: Image.Image, mask: Image.Image, x: int, y: int, color: Color) -> None:
    if color[3] < 255:
        mask = mask.point([v * color[3] // 255 for v in range(256)])
    layer = Image.new("RGBA", mask.size, (*color[:3], 0))
    layer.putalpha(mask)
    _paste(base, layer, x, y)


def _shadow(base: Image.Image, mask: Image.Image, x: int, y: int, scale: float, alpha: int) -> None:
    """A soft shadow under mask, blurred at a quarter of the size because nobody can tell."""
    pad = round(_SHADOW_U * scale) // 4 * 4
    wide = Image.new("L", (mask.width + 2 * pad, mask.height + 2 * pad), 0)
    wide.paste(mask, (pad, pad))
    small = wide.reduce(4).filter(ImageFilter.GaussianBlur(1.1 * scale))
    soft = small.resize(wide.size, Image.Resampling.BILINEAR)
    _stamp(base, soft, x - pad, y - pad + round(1.5 * scale), (0, 0, 0, alpha))


def _rounded(width: int, height: int, radius: int) -> Image.Image:
    """Filled rounded rectangle. Only the corners are supersampled, so size hardly matters."""
    mask = Image.new("L", (max(1, width), max(1, height)), 255)
    r = min(radius, width // 2, height // 2)
    if r > 0:
        corner = Image.new("L", (r * 4, r * 4), 0)
        ImageDraw.Draw(corner).ellipse((0, 0, r * 8 - 1, r * 8 - 1), fill=255)
        corner = corner.resize((r, r), Image.Resampling.BOX)
        flipped = corner.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        mask.paste(corner, (0, 0))
        mask.paste(flipped, (width - r, 0))
        mask.paste(corner.transpose(Image.Transpose.FLIP_TOP_BOTTOM), (0, height - r))
        mask.paste(flipped.transpose(Image.Transpose.FLIP_TOP_BOTTOM), (width - r, height - r))
    return mask


def _ellipse(width: int, height: int) -> Image.Image:
    mask = Image.new("L", (width * _SS, height * _SS), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, width * _SS - 1, height * _SS - 1), fill=255)
    return mask.resize((width, height), Image.Resampling.BOX)


def _draw_outline(base: Image.Image, annot: dict[str, Any], x: int, y: int) -> None:
    _, _, w, h = _box(annot["rect"])
    line, scale = annot["thickness"], annot["scale"]
    inner = (w - 2 * line, h - 2 * line)
    if annot["kind"] == "circle":
        mask = _ellipse(w, h)
        hole = _ellipse(*inner) if min(inner) > 0 else None
    else:
        radius = min(round(8.0 * scale), min(w, h) // 3)
        mask = _rounded(w, h, radius)
        hole = _rounded(*inner, max(1, radius - line)) if min(inner) > 0 else None
    if hole is not None:
        mask.paste(0, (line, line), hole)
    _shadow(base, mask, x, y, scale, 48)
    _stamp(base, mask, x, y, tuple(annot["color"]))


def _stroke_mask(
    path: list[tuple[float, float]], widths: list[float], head: list[tuple[float, float]] | None,
    grow: float, size: tuple[int, int],
) -> Image.Image:
    ss = 4
    mask = Image.new("L", (size[0] * ss, size[1] * ss), 0)
    draw = ImageDraw.Draw(mask)
    pts = [(x * ss, y * ss) for x, y in path]
    radii = [(w / 2 + grow) * ss for w in widths]
    left, right = [], []
    for i, ((x, y), r) in enumerate(zip(pts, radii)):
        (ax, ay), (bx, by) = pts[max(0, i - 1)], pts[min(len(pts) - 1, i + 1)]
        dist = math.hypot(bx - ax, by - ay) or 1.0
        nx, ny = -(by - ay) / dist * r, (bx - ax) / dist * r
        left.append((round(x + nx), round(y + ny)))
        right.append((round(x - nx), round(y - ny)))
        joint = r - 0.5  # rounds corners and ends without showing along the edge
        draw.ellipse((x - joint, y - joint, x + joint, y + joint), fill=255)
    for quad in zip(left, left[1:], right[1:], right):
        draw.polygon(quad, fill=255)
    if head:
        tips = [(x * ss, y * ss) for x, y in head]
        draw.polygon(tips, fill=255)
        r = (widths[-1] * 0.28 + grow) * ss
        for a, b in zip(tips, tips[1:] + tips[:1]):
            draw.line((a, b), fill=255, width=max(1, round(2 * r)))
            draw.ellipse((a[0] - r, a[1] - r, a[0] + r, a[1] + r), fill=255)
    return mask.resize(size, Image.Resampling.BOX)


def _draw_stroke(base: Image.Image, annot: dict[str, Any], ox: int, oy: int) -> None:
    line, scale = annot["thickness"], annot["scale"]
    x0, y0, w, h = bounds_of({k: v for k, v in annot.items() if k not in ("rect", "label_rect")})
    path = [(x - x0, y - y0) for x, y in annot["points"]]
    if annot["kind"] == "pen":
        path = _smooth(path)
    color = tuple(annot["color"])
    head = None
    widths = [float(line)] * len(path)
    if annot["kind"] == "arrow":
        tip = path[-1]
        length = max(3.4 * line, 11.0 * scale)
        while len(path) > 2 and math.dist(path[-2], tip) < length * 0.8:
            path.pop(-2)
        back = path[-2]
        dist = max(1.0, math.dist(back, tip))
        ux, uy = (tip[0] - back[0]) / dist, (tip[1] - back[1]) / dist
        bx, by = tip[0] - ux * length, tip[1] - uy * length
        half = length * 0.52
        head = [tip, (bx - uy * half, by + ux * half), (bx + uy * half, by - ux * half)]
        path[-1] = (tip[0] - ux * length * 0.8, tip[1] - uy * length * 0.8)
        widths = [line * (0.5 + 0.5 * i / max(1, len(path) - 1)) for i in range(len(path))]
    mask = _stroke_mask(path, widths, head, 0.0, (w, h))
    if annot["kind"] != "highlight":
        rim = _stroke_mask(path, widths, head, 1.25 * scale, (w, h))
        _shadow(base, rim, x0 - ox, y0 - oy, scale, 80)
        _stamp(base, rim, x0 - ox, y0 - oy, (255, 255, 255, 240))
    _stamp(base, mask, x0 - ox, y0 - oy, color)


def _draw_badge(base: Image.Image, cx: float, cy: float, annot: dict[str, Any], rim: bool) -> None:
    scale = annot["scale"]
    size = round(_BADGE_U * scale)
    x, y = round(cx - size / 2), round(cy - size / 2)
    r, g, b = annot["color"][:3]
    if rim:
        edge = round(1.5 * scale)
        disc = _ellipse(size + 2 * edge, size + 2 * edge)
        _shadow(base, disc, x - edge, y - edge, scale, 90)
        _stamp(base, disc, x - edge, y - edge, (255, 255, 255, 255))
    _stamp(base, _ellipse(size, size), x, y, (r, g, b, 255))
    ink = (0.08, 0.05, 0.03) if 0.299 * r + 0.587 * g + 0.114 * b > 130 else (1.0, 1.0, 1.0)
    text = str(annot["number"])
    digits = render_text_sprite(text, size_u=12.0 if len(text) < 3 else 9.0, scale=scale, weight=700, color=ink)
    left, top, right, bottom = digits.getbbox()
    _paste(base, digits, round(cx - (left + right) / 2), round(cy - (top + bottom) / 2))


def _draw_label(base: Image.Image, annot: dict[str, Any], x: int, y: int) -> None:
    scale, font_px = annot["scale"], annot["font_size"]
    theme = theme_colors(annot["dark"])
    lines, line_h, w, h = _label_layout(annot["text"], annot.get("number"), font_px, scale)
    radius = min(h // 2, round(18.0 * scale))
    mask = _rounded(w, h, radius)
    _shadow(base, mask, x, y, scale, 110)
    _stamp(base, mask, x, y, (*(round(c * 255) for c in theme.panel), 255))
    edge = max(1, round(scale))
    rim = mask.copy()
    rim.paste(0, (edge, edge), _rounded(w - 2 * edge, h - 2 * edge, max(1, radius - edge)))
    r, g, b, a = (round(c * 255) for c in theme.border)
    _stamp(base, rim, x, y, (r, g, b, a))

    pad_x, pad_y = _LABEL_PAD_X_U * scale, (h - line_h * len(lines)) / 2
    mark = (_BADGE_U if "number" in annot else _DOT_U) * scale
    first_line = y + pad_y + line_h / 2
    if "number" in annot:
        _draw_badge(base, x + pad_x + mark / 2 - 3.0 * scale, first_line, annot, rim=False)
    else:
        size = round(mark)
        _stamp(base, _ellipse(size, size), round(x + pad_x), round(first_line - size / 2), (*annot["color"][:3], 255))
    margin = max(2, round(2.0 * scale))
    text_x = round(x + pad_x + mark + _MARK_GAP_U * scale) - margin
    for i, line in enumerate(lines):
        _paste(base, _text_line(line, font_px / scale, scale, theme.primary), text_x, round(y + pad_y + i * line_h) - margin)


def render_annotations_rgba(
    width: int, height: int, origin_x: int, origin_y: int, annotations: list[dict[str, Any]]
) -> Image.Image:
    """Draw the part of the annotations inside a screen area on a transparent image. Labels go on top."""
    base = Image.new("RGBA", (max(1, int(width)), max(1, int(height))), (0, 0, 0, 0))
    area = (origin_x, origin_y, width, height)
    seen = [a for a in annotations if _overlap(bounds_of(a), area) > 0]
    for annot in seen:
        if annot.get("points"):
            _draw_stroke(base, annot, origin_x, origin_y)
        elif annot.get("rect"):
            x, y, w, h = _box(annot["rect"])
            if annot["kind"] == "highlight":
                radius = min(round(4.0 * annot["scale"]), h // 3)
                _stamp(base, _rounded(w, h, radius), x - origin_x, y - origin_y, tuple(annot["color"]))
            else:
                _draw_outline(base, annot, x - origin_x, y - origin_y)
    for annot in seen:
        if annot.get("label_rect"):
            x, y, _, _ = _box(annot["label_rect"])
            _draw_label(base, annot, x - origin_x, y - origin_y)
        elif "number" in annot:
            x, y = _box(annot["rect"])[:2] if annot.get("rect") else annot["points"][0]
            _draw_badge(base, x - origin_x, y - origin_y, annot, rim=True)
    return base
