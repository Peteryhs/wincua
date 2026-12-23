"""Screen annotation model and Pillow rendering for the wincua overlay.

Annotations are plain dicts in screen-absolute physical pixels (same coordinate
space as every other wincua tool). This module is pure Pillow + stdlib so it can
be unit-tested without a desktop and imported by overlay.py without cycles.
"""

from __future__ import annotations

import math
from typing import Any

from PIL import Image, ImageDraw, ImageFont

KINDS = ("box", "circle", "highlight", "pen", "text")

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "red": (255, 69, 58),
    "orange": (255, 149, 0),
    "yellow": (255, 214, 10),
    "green": (52, 199, 89),
    "blue": (30, 144, 255),
    "cyan": (50, 173, 230),
    "magenta": (255, 55, 95),
    "pink": (255, 105, 180),
    "purple": (175, 82, 222),
    "white": (255, 255, 255),
    "black": (0, 0, 0),
    "gray": (142, 142, 147),
    "grey": (142, 142, 147),
}

# Default (r, g, b, a) per kind; highlight is translucent like a real marker.
_DEFAULT_COLORS: dict[str, tuple[int, int, int, int]] = {
    "box": (30, 144, 255, 255),
    "circle": (255, 69, 58, 255),
    "highlight": (255, 214, 10, 110),
    "pen": (255, 69, 58, 255),
    "text": (255, 255, 255, 255),
}

_SS = 3  # supersample factor for shape anti-aliasing
_PILL_BG = (15, 23, 42, 224)  # default label pill background

# Arrow final segments shorter than this are extended so the head stays visible.
MIN_ARROW_SEGMENT = 40

# Text label anchors. Grid anchors (tl..br) place the pill's matching point on the
# target's matching point (a point target is a degenerate zero-size rect).
# above/below/left/right place the pill adjacent to the target with `padding` gap.
ANCHORS = ("tl", "tc", "tr", "ml", "mc", "mr", "bl", "bc", "br", "above", "below", "left", "right")

_FONT_CACHE: dict[int, Any] = {}


def parse_color(value: Any, default: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Parse a color name or '#RRGGBB'/'#RRGGBBAA' into an (r, g, b, a) tuple.

    Named colors and 6-digit hex keep the default's alpha (so a named "yellow"
    highlight stays translucent); 8-digit hex sets alpha explicitly.
    """
    if value is None:
        return default
    v = str(value).strip().lower()
    if not v:
        return default
    if v in _NAMED_COLORS:
        r, g, b = _NAMED_COLORS[v]
        return (r, g, b, default[3])
    if v.startswith("#"):
        h = v[1:]
        try:
            if len(h) == 6:
                return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), default[3])
            if len(h) == 8:
                return (
                    int(h[0:2], 16),
                    int(h[2:4], 16),
                    int(h[4:6], 16),
                    int(h[6:8], 16),
                )
        except ValueError:
            pass
    names = ", ".join(sorted(_NAMED_COLORS))
    raise ValueError(f"Invalid color {value!r}; use a name ({names}) or '#RRGGBB'/'#RRGGBBAA'")


def _load_font(size: int) -> Any:
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    font = None
    for path in (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\seguisb.ttf"):
        try:
            font = ImageFont.truetype(path, size)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[size] = font
    return font


def _label_layout(text: str, font_size: int) -> dict[str, int]:
    """Measure a text label (scale-independent so placement is predictable).

    Returns pill width/height plus the padding and text-bbox offsets the renderer
    needs. Padding derives from font_size only, so the same label measures the same
    on every monitor.
    """
    font = _load_font(font_size)
    pad_x = max(4, round(font_size * 0.5))
    pad_y = max(3, round(font_size * 0.28))
    spacing = max(2, round(font_size * 0.18))
    scratch = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scratch)
    bbox = sd.multiline_textbbox((0, 0), text, font=font, spacing=spacing)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    return {
        "width": tw + pad_x * 2,
        "height": th + pad_y * 2,
        "pad_x": pad_x,
        "pad_y": pad_y,
        "spacing": spacing,
        "bbox_x": bbox[0],
        "bbox_y": bbox[1],
        "text_w": tw,
        "text_h": th,
    }


def measure_label(text: str, font_size: int = 22) -> tuple[int, int]:
    """Public helper: predicted (width, height) of a text label's box in pixels."""
    layout = _label_layout(text, font_size)
    return (layout["width"], layout["height"])


def resolve_label_position(
    rect: dict[str, int], anchor: str, pill_w: int, pill_h: int, gap: int
) -> tuple[int, int]:
    """Resolve a text label's box top-left (screen px) from a target rect + anchor.

    A point target is a rect with width=height=0; grid anchors then place the
    pill's matching point exactly on (x, y).
    """
    x, y = rect["x"], rect["y"]
    w, h = rect.get("width", 0), rect.get("height", 0)
    cx, cy = x + w / 2.0, y + h / 2.0
    right, bottom = x + w, y + h
    positions = {
        "tl": (x, y),
        "tc": (cx - pill_w / 2.0, y),
        "tr": (right - pill_w, y),
        "ml": (x, cy - pill_h / 2.0),
        "mc": (cx - pill_w / 2.0, cy - pill_h / 2.0),
        "mr": (right - pill_w, cy - pill_h / 2.0),
        "bl": (x, bottom - pill_h),
        "bc": (cx - pill_w / 2.0, bottom - pill_h),
        "br": (right - pill_w, bottom - pill_h),
        "above": (cx - pill_w / 2.0, y - pill_h - gap),
        "below": (cx - pill_w / 2.0, bottom + gap),
        "left": (x - pill_w - gap, cy - pill_h / 2.0),
        "right": (right + gap, cy - pill_h / 2.0),
    }
    if anchor not in positions:
        raise ValueError(f"Invalid anchor {anchor!r}; expected one of {list(ANCHORS)}")
    px, py = positions[anchor]
    return (round(px), round(py))


def make_annotation(
    kind: str,
    *,
    rect: dict[str, Any] | None = None,
    points: list[dict[str, Any]] | None = None,
    text: str | None = None,
    color: Any = None,
    thickness: int | None = None,
    font_size: int | None = None,
    fill: bool = False,
    arrow: bool = False,
    anchor: str | None = None,
    background: bool | str | None = None,
    padding: int = 6,
) -> dict[str, Any]:
    """Validate and normalize an annotation dict, applying per-kind defaults.

    rect: target region {"x", "y", "width", "height"} in screen pixels. For
    box/circle/highlight it is the outlined/filled region. For text it is the
    ANCHOR TARGET (a region, or a point when width=height=0); the label's final
    box is resolved from it via `anchor` and stored back into rect, so the
    returned annotation's rect is the label's screen bbox.
    anchor: text placement — grid anchors tl..br, or above/below/left/right
    (adjacent to a region target with `padding` px gap). Default: "below" for
    region targets, "tl" for point targets.
    background: text label background — False/None draws bare text with a
    contrast outline; True draws the default dark pill; a color name or
    '#RRGGBB(AA)' draws a custom-colored pill.
    padding: gap (px) between label and target for above/below/left/right anchors.
    """
    kind = str(kind).strip().lower()
    if kind not in KINDS:
        raise ValueError(f"Invalid annotation kind {kind!r}; expected one of {list(KINDS)}")

    norm_points: list[dict[str, int]] | None = None
    if points is not None:
        norm_points = [
            {"x": round(float(p["x"])), "y": round(float(p["y"]))} for p in points
        ]
        if len(norm_points) < 2:
            raise ValueError("points requires at least 2 {x, y} entries")

    # Arrow heads need a minimum final segment or they render as an unreadable blob.
    if kind == "pen" and arrow and norm_points and len(norm_points) >= 2:
        p0, p1 = norm_points[-2], norm_points[-1]
        x0, y0, x1, y1 = p0["x"], p0["y"], p1["x"], p1["y"]
        dx, dy = x1 - x0, y1 - y0
        seg = math.hypot(dx, dy)
        if seg == 0:
            raise ValueError("arrow requires a non-zero final segment")
        if seg < MIN_ARROW_SEGMENT:
            ux, uy = dx / seg, dy / seg
            norm_points = list(norm_points)
            norm_points[-1] = {
                "x": round(x0 + ux * MIN_ARROW_SEGMENT),
                "y": round(y0 + uy * MIN_ARROW_SEGMENT),
            }

    norm_rect: dict[str, int] | None = None
    if rect is not None:
        rx, ry = round(float(rect["x"])), round(float(rect["y"]))
        rw = round(float(rect.get("width", 0) or 0))
        rh = round(float(rect.get("height", 0) or 0))
        needs_area = kind in ("box", "circle") or (kind == "highlight" and norm_points is None)
        if needs_area and (rw <= 0 or rh <= 0):
            raise ValueError(f"{kind} requires a rect with positive width/height")
        norm_rect = {"x": rx, "y": ry, "width": max(0, rw), "height": max(0, rh)}

    if kind in ("box", "circle") and norm_rect is None:
        raise ValueError(f"{kind} requires rect (x/y/width/height or element_id)")
    if kind == "highlight" and norm_rect is None and norm_points is None:
        raise ValueError("highlight requires rect (region fill) or points (marker stroke)")
    if kind == "pen" and norm_points is None:
        raise ValueError("pen requires points (at least 2 {x, y} entries)")
    if kind == "text":
        if not text or not str(text).strip():
            raise ValueError("text annotation requires non-empty text")
        if norm_rect is None:
            raise ValueError("text annotation requires an x/y position (or element_id)")
    if kind not in ("pen", "highlight"):
        norm_points = None  # points are only meaningful for pen/highlight strokes

    rgba = parse_color(color, _DEFAULT_COLORS[kind])
    if thickness is None:
        thickness = 18 if (kind == "highlight" and norm_points is not None) else 4
    thickness = max(1, min(64, int(thickness)))
    if font_size is None:
        font_size = 22
    font_size = max(8, min(200, int(font_size)))

    annot: dict[str, Any] = {
        "kind": kind,
        "color": [rgba[0], rgba[1], rgba[2], rgba[3]],
        "thickness": thickness,
        "fill": bool(fill),
        "arrow": bool(arrow),
    }
    if norm_rect is not None:
        annot["rect"] = norm_rect
    if norm_points is not None:
        annot["points"] = norm_points

    if kind == "text":
        annot["text"] = str(text)
        annot["font_size"] = font_size
        if background is None or background is False:
            annot["background"] = False
        elif background is True:
            annot["background"] = True
        else:
            annot["background"] = list(parse_color(background, _PILL_BG))
        is_region = norm_rect["width"] > 0 or norm_rect["height"] > 0
        resolved_anchor = str(anchor or ("below" if is_region else "tl")).strip().lower()
        if resolved_anchor not in ANCHORS:
            raise ValueError(f"Invalid anchor {anchor!r}; expected one of {list(ANCHORS)}")
        layout = _label_layout(str(text), font_size)
        gap = max(4, int(padding))
        px, py = resolve_label_position(norm_rect, resolved_anchor, layout["width"], layout["height"], gap)
        # rect becomes the label's resolved screen bbox (top-left + pill size).
        annot["rect"] = {"x": px, "y": py, "width": layout["width"], "height": layout["height"]}
        annot["anchor"] = resolved_anchor
    return annot


def _rgba(annot: dict[str, Any]) -> tuple[int, int, int, int]:
    c = annot.get("color") or [255, 255, 255, 255]
    a = int(c[3]) if len(c) > 3 else 255
    return (int(c[0]), int(c[1]), int(c[2]), a)


def _draw_stroke(
    draw: ImageDraw.ImageDraw,
    points: list[dict[str, int]],
    tx: Any,
    color: tuple[int, int, int, int],
    width: int,
    arrow: bool,
) -> None:
    pts = [tx(p["x"], p["y"]) for p in points]
    if len(pts) < 2:
        return
    draw.line(pts, fill=color, width=width, joint="curve")
    rad = width / 2.0
    for cx, cy in (pts[0], pts[-1]):  # round caps
        draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=color)
    if arrow:
        (x0, y0), (x1, y1) = pts[-2], pts[-1]
        seg = math.hypot(x1 - x0, y1 - y0)
        ang = math.atan2(y1 - y0, x1 - x0)
        # Head sized to the segment so short arrows still read as arrows.
        alen = min(width * 2.2 + 6 * _SS, max(seg * 0.5, 6 * _SS))
        for delta in (math.radians(150), math.radians(-150)):
            ax = x1 + alen * math.cos(ang + delta)
            ay = y1 + alen * math.sin(ang + delta)
            draw.line((x1, y1, ax, ay), fill=color, width=width)


def _render_shape_layer(
    annot: dict[str, Any],
    origin_x: int,
    origin_y: int,
    mon_w: int,
    mon_h: int,
    scale: float,
) -> tuple[Image.Image, int, int] | None:
    """Render one shape annotation into its own supersampled layer (monitor-local)."""
    kind = annot.get("kind")
    r, g, b, al = _rgba(annot)
    thickness = max(1, int(annot.get("thickness") or 4))
    pad = thickness * 2 + 12

    if annot.get("points"):
        xs = [p["x"] for p in annot["points"]]
        ys = [p["y"] for p in annot["points"]]
        gx0, gy0, gx1, gy1 = min(xs), min(ys), max(xs), max(ys)
    elif annot.get("rect"):
        rc = annot["rect"]
        gx0, gy0 = rc["x"], rc["y"]
        gx1, gy1 = rc["x"] + rc["width"], rc["y"] + rc["height"]
    else:
        return None

    # Clamp the layer to the monitor so off-screen annotations cost nothing.
    lx0 = max(0, math.floor(gx0 - origin_x - pad))
    ly0 = max(0, math.floor(gy0 - origin_y - pad))
    lx1 = min(mon_w, math.ceil(gx1 - origin_x + pad))
    ly1 = min(mon_h, math.ceil(gy1 - origin_y + pad))
    if lx1 <= lx0 or ly1 <= ly0:
        return None
    bw, bh = lx1 - lx0, ly1 - ly0

    hi = Image.new("RGBA", (bw * _SS, bh * _SS), (0, 0, 0, 0))
    draw = ImageDraw.Draw(hi, "RGBA")

    def _tx(sx: float, sy: float) -> tuple[float, float]:
        return ((sx - origin_x - lx0) * _SS, (sy - origin_y - ly0) * _SS)

    w = max(1, round(thickness * _SS))
    if kind in ("box", "circle", "highlight") and annot.get("rect") and not annot.get("points"):
        x0, y0 = _tx(gx0, gy0)
        x1, y1 = _tx(gx1, gy1)
        if kind == "circle":
            if annot.get("fill"):
                draw.ellipse((x0, y0, x1, y1), fill=(r, g, b, min(al, 60)))
            draw.ellipse((x0, y0, x1, y1), outline=(r, g, b, al), width=w)
        else:
            radius = round((8 if kind == "box" else 6) * scale * _SS)
            radius = max(0, min(radius, round((x1 - x0) / 2), round((y1 - y0) / 2)))
            if kind == "highlight":
                draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=(r, g, b, al))
            else:
                if annot.get("fill"):
                    draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=(r, g, b, min(al, 60)))
                draw.rounded_rectangle((x0, y0, x1, y1), radius=radius, outline=(r, g, b, al), width=w)
    elif kind in ("pen", "highlight") and annot.get("points"):
        _draw_stroke(draw, annot["points"], _tx, (r, g, b, al), w, arrow=bool(annot.get("arrow")) and kind == "pen")
    else:
        return None

    small = hi.resize((bw, bh), Image.Resampling.LANCZOS)
    return small, lx0, ly0


def _render_text_layer(
    annot: dict[str, Any],
    origin_x: int,
    origin_y: int,
) -> tuple[Image.Image, int, int] | None:
    """Render a text label into its own layer at its resolved box position.

    background=False draws bare text with a contrast outline (readable on any
    background without a pill); True draws the default dark pill; an [r,g,b,a]
    list draws a custom-colored pill.
    """
    text = str(annot.get("text") or "")
    rect = annot.get("rect")
    if not text or not rect:
        return None
    font_size = max(8, int(annot.get("font_size") or 22))
    layout = _label_layout(text, font_size)
    pw, ph = layout["width"], layout["height"]
    font = _load_font(font_size)
    r, g, b, al = _rgba(annot)
    background = annot.get("background", False)

    layer = Image.new("RGBA", (max(1, pw), max(1, ph)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer, "RGBA")

    stroke_w = 0
    stroke_fill = None
    if background:
        if background is True:
            pill = _PILL_BG
        elif isinstance(background, (list, tuple)) and len(background) >= 3:
            pill = (int(background[0]), int(background[1]), int(background[2]),
                    int(background[3]) if len(background) > 3 else 224)
        else:
            pill = _PILL_BG
        radius = max(4, round(ph * 0.3))
        draw.rounded_rectangle((0, 0, pw - 1, ph - 1), radius=radius, fill=pill)
    else:
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        stroke_w = max(1, round(font_size / 14))
        stroke_fill = (0, 0, 0, 220) if lum > 140 else (255, 255, 255, 220)

    draw.multiline_text(
        (layout["pad_x"] - layout["bbox_x"], layout["pad_y"] - layout["bbox_y"]),
        text,
        font=font,
        fill=(r, g, b, al),
        spacing=layout["spacing"],
        stroke_width=stroke_w,
        stroke_fill=stroke_fill,
    )
    return layer, rect["x"] - origin_x, rect["y"] - origin_y


def _composite_clipped(base: Image.Image, layer: Image.Image, lx: int, ly: int) -> None:
    """Alpha-composite a layer onto base, cropping to the overlapping region."""
    bw, bh = base.size
    lw, lh = layer.size
    x0, y0 = max(0, lx), max(0, ly)
    x1, y1 = min(bw, lx + lw), min(bh, ly + lh)
    if x1 <= x0 or y1 <= y0:
        return
    if (x0, y0, x1, y1) != (lx, ly, lx + lw, ly + lh):
        layer = layer.crop((x0 - lx, y0 - ly, x1 - lx, y1 - ly))
    base.alpha_composite(layer, (x0, y0))


def render_annotations_rgba(
    width: int,
    height: int,
    origin_x: int,
    origin_y: int,
    annotations: list[dict[str, Any]],
) -> Image.Image:
    """Render annotations (screen-absolute coords) onto a transparent monitor-local RGBA image.

    Each annotation is rendered into its own layer and source-over composited, so
    translucent shapes blend correctly where they overlap. Shapes are drawn at 3x
    and downscaled for anti-aliasing; text uses font anti-aliasing at 1x.
    """
    width, height = int(width), int(height)
    base = Image.new("RGBA", (max(1, width), max(1, height)), (0, 0, 0, 0))
    if not annotations or width <= 0 or height <= 0:
        return base
    scale = max(1.0, min(2.0, min(width, height) / 1080.0))
    for annot in annotations:
        if annot.get("kind") == "text":
            rendered = _render_text_layer(annot, origin_x, origin_y)
        else:
            rendered = _render_shape_layer(annot, origin_x, origin_y, width, height, scale)
        if rendered is None:
            continue
        layer, lx, ly = rendered
        _composite_clipped(base, layer, int(lx), int(ly))
    return base
