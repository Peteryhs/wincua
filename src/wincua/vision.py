"""Describe what a window looks like in words, for agents that never receive the picture."""

from __future__ import annotations

import colorsys
import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from statistics import median

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

from .colors import _NAMED, _connected, _point_inside

Box = tuple[int, int, int, int]  # left, top, width, height
RGB = tuple[int, int, int]

_EDGE = 10  # neighbouring pixels further apart than this belong to different things
_WORK_WIDTH = 1600
_SAMPLES = 16
_MARK_SIZE = 12


@dataclass
class Thing:
    """One shape or drawing, in pixels of the picture."""

    shape: str
    color: str
    shade: RGB
    box: Box
    at: tuple[int, int]
    area: int
    text: str = ""
    mark: str = ""  # same letter, same drawing
    mark_ink: RGB | None = None
    tint: str = ""  # colour of the drawing, where a board has the same one in several
    mark_box: Box | None = None
    icon: str = ""
    row: int = 0
    col: int = 0


def color_name(rgb: RGB) -> str:
    h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
    if v < 0.15:
        return "black"
    if s < 0.12 or (s < 0.35 and v < 0.4):
        return "white" if v > 0.93 else "light gray" if v > 0.75 else "gray" if v > 0.35 else "dark gray"
    hue = h * 360
    name = next(
        n for n, ((low, high), _, _) in _NAMED.items()
        if (low <= hue < high if low < high else hue >= low or hue < high)
    )
    if name == "orange" and v < 0.65:
        return "brown"
    if v < 0.5:
        return f"dark {name}"
    return f"light {name}" if s < 0.4 and v > 0.75 else name


# --- Shapes: how far in from the left and right a shape starts and ends, from top (0) to bottom (1) ---


def _centred(half: Callable[[float], float]) -> list[tuple[float, float]]:
    rows = ((i + 0.5) / _SAMPLES for i in range(_SAMPLES))
    return [(0.5 - h, 0.5 + h) for h in map(half, rows)]


_ROWS = [(i + 0.5) / _SAMPLES for i in range(_SAMPLES)]
_SHAPES: dict[str, list[tuple[float, float]]] = {
    "rectangle": _centred(lambda t: 0.5),
    "circle": _centred(lambda t: math.sqrt(1 - (2 * t - 1) ** 2) / 2),
    "hexagon": _centred(lambda t: min(0.5, 2 * min(t, 1 - t))),
    "hexagon ": _centred(lambda t: 0.25 + 0.5 * min(t, 1 - t)),  # lying on a flat side
    "diamond": _centred(lambda t: min(t, 1 - t)),
    "triangle pointing up": _centred(lambda t: t / 2),
    "triangle pointing down": _centred(lambda t: (1 - t) / 2),
    "triangle pointing right": [(0.0, 1 - abs(2 * t - 1)) for t in _ROWS],
    "triangle pointing left": [(abs(2 * t - 1), 1.0) for t in _ROWS],
}


def _shape_of(runs: list[tuple[int, int, int]], box: Box) -> str:
    x0, y0, width, height = box
    spans: dict[int, tuple[int, int]] = {}
    for y, start, end in runs:
        low, high = spans.get(y, (start, end))
        spans[y] = (min(low, start), max(high, end))
    outline = []
    for t in _ROWS:
        low, high = spans.get(y0 + min(height - 1, int(t * height)), (x0, x0))
        outline.append(((low - x0) / width, (high - x0) / width))

    def _off(template: list[tuple[float, float]]) -> float:
        return sum(abs(a - c) + abs(b - d) for (a, b), (c, d) in zip(outline, template)) / (2 * _SAMPLES)

    templates = dict(_SHAPES)
    if width > 1.3 * height:
        end = height / width
        templates["pill"] = [(end * (0.5 - math.sqrt(1 - (2 * t - 1) ** 2) / 2),) * 2 for t in _ROWS]
        templates["pill"] = [(a, 1 - a) for a, _ in templates["pill"]]
    name = min(templates, key=lambda n: _off(templates[n]))
    if _off(templates[name]) > 0.06:
        return "irregular shape"
    even = 0.88 <= width / height <= 1.14
    if name == "rectangle":
        return "square" if even else "rectangle"
    if name == "circle":
        return "circle" if even else "oval"
    return name.strip()


# --- Finding things ---


def _edges(image: Image.Image) -> Image.Image:
    """White wherever a pixel differs from the one to its left or above it."""
    strongest = Image.new("L", image.size)
    for dx, dy in ((1, 0), (0, 1)):
        for band in ImageChops.difference(image, ImageChops.offset(image, dx, dy)).split():
            strongest = ImageChops.lighter(strongest, band)
    return strongest.point([255 if v > _EDGE else 0 for v in range(256)])


def _bounds(runs: list[tuple[int, int, int]]) -> Box:
    x0, x1 = min(r[1] for r in runs), max(r[2] for r in runs)
    return x0, runs[0][0], x1 - x0, runs[-1][0] - runs[0][0] + 1


def _middle(box: Box) -> tuple[float, float]:
    return box[0] + box[2] / 2, box[1] + box[3] / 2


def _holds(box: Box, point: tuple[float, float]) -> bool:
    return box[0] <= point[0] < box[0] + box[2] and box[1] <= point[1] < box[1] + box[3]


def _overlap(a: Box, b: Box) -> int:
    width = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    height = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return max(0, width) * max(0, height)


def _covers(word: Box, box: Box) -> bool:
    return _overlap(box, word) > 0.8 * box[2] * box[3]


def _real_words(
    words: list[tuple[str, Box]], shapes: list[tuple[Box, list[tuple[int, int, int]], int]], tile: float
) -> list[tuple[str, Box]]:
    """Leave out words that OCR made up from a row of tiles, which would hide those tiles."""
    if not words:
        return []
    usual = median(box[3] for _, box in words)
    tiles = []
    for box, _, area in shapes:
        if min(box[2:]) < tile or area < 0.65 * box[2] * box[3]:
            continue  # too small, or as thin as the strokes of a letter
        if min(box[2:]) > 2.5 * usual or any(_inside(other[0], box) for other in shapes):
            tiles.append(box)
    return [(text, word) for text, word in words if not any(_covers(word, box) for box in tiles)]


def _union(boxes: list[Box]) -> Box:
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    return x0, y0, max(b[0] + b[2] for b in boxes) - x0, max(b[1] + b[3] for b in boxes) - y0


def _without_drawings(things: list[Thing], limit: float) -> list[Thing]:
    """Leave out what is drawn in the middle of a tile: it is part of the tile."""
    parts: set[int] = set()
    for holder in things:
        if max(holder.box[2:]) > limit:
            continue
        inner = [i for i, t in enumerate(things) if t is not holder and _inside(t.box, holder.box)]
        if not inner:
            continue
        (x, y), (hx, hy) = _middle(_union([things[i].box for i in inner])), _middle(holder.box)
        if abs(x - hx) < 0.15 * holder.box[2] and abs(y - hy) < 0.15 * holder.box[3]:
            parts.update(inner)
    return [t for i, t in enumerate(things) if i not in parts]


def _ink(image: Image.Image, box: Box) -> RGB:
    """The colour a small drawing is made of: what stands out most from its surroundings."""
    x, y, width, height = box
    crop = image.crop((max(0, x - 3), max(0, y - 3), min(image.width, x + width + 3), min(image.height, y + height + 3)))
    # The surroundings are what runs along the rim; a solid drawing can fill most of the rest.
    rim = Image.new("L", crop.size, 255)
    rim.paste(0, (2, 2, max(3, crop.width - 2), max(3, crop.height - 2)))
    ground = ImageStat.Stat(crop, rim).median
    counts = {color: n for n, color in crop.quantize(6).convert("RGB").getcolors()}
    return max(counts, key=lambda c: math.dist(c, ground) * math.sqrt(counts[c]))


def _name_marks(image: Image.Image, marks: list[tuple[Thing, Box]]) -> None:
    """Give drawings that look alike the same letter."""
    known: list[tuple[str, float, bytes]] = []
    for thing, (x, y, width, height) in marks:
        crop = image.crop((x, y, x + width, y + height)).convert("L")
        low, high = crop.getextrema()
        crop = crop.point([round(255 * min(1, max(0, v - low) / max(1, high - low))) for v in range(256)])
        look, ratio = crop.resize((_MARK_SIZE, _MARK_SIZE), Image.Resampling.BOX).tobytes(), width / height
        for letter, other_ratio, other in known:
            off = sum(abs(a - b) for a, b in zip(look, other)) / len(look)
            if off < 26 and 0.75 < ratio / other_ratio < 1.33:
                thing.mark = letter
                break
        else:
            n = len(known)
            thing.mark = chr(65 + n % 26) + (str(n // 26) if n >= 26 else "")
            known.append((thing.mark, ratio, look))


def only_circles(text: str) -> bool:
    return not set(text) - set("oO0QcC°•●.")


def find_things(
    picture: Image.Image, words: list[tuple[str, Box]] = [], min_size: int = 12
) -> list[Thing]:
    """Everything with an outline of its own, except plain text and large backgrounds."""
    factor = max(1, math.ceil(picture.width / _WORK_WIDTH))
    image = picture.reduce(factor) if factor > 1 else picture
    # OCR reads a row of circles as "ooo", which would hide them as if they were text.
    small = [(text, tuple(round(v / factor) for v in box)) for text, box in words if not only_circles(text)]
    least = max(5, min_size // factor)
    edges = _edges(image)

    shapes: list[tuple[Box, list[tuple[int, int, int]], int]] = []
    for runs in _connected(ImageChops.invert(edges)):
        if runs[-1][0] - runs[0][0] + 1 < least:
            continue
        box = _bounds(runs)
        if box[2] < least or box[2] * box[3] > 0.25 * image.width * image.height:
            continue
        shapes.append((box, runs, sum(end - start for _, start, end in runs)))

    small = _real_words(small, shapes, 40 / factor)
    # What is left inside a word is a piece of a letter.
    shapes = [s for s in shapes if not any(_covers(word, s[0]) for _, word in small)]

    # A border and what it surrounds are one thing.
    shapes.sort(key=lambda s: -s[2])
    kept: list[tuple[Box, list[tuple[int, int, int]], int]] = []
    for box, runs, area in shapes:
        if not any(_overlap(box, k[0]) > 0.6 * max(box[2] * box[3], k[0][2] * k[0][3]) for k in kept):
            kept.append((box, runs, area))
    inside = [sum(o is not s and _holds(s[0], _middle(o[0])) for o in kept) for s in kept]

    things: list[Thing] = []
    for (box, runs, area), held in zip(kept, inside):
        if held > 3:
            continue  # a panel
        mask = Image.new("L", (box[2], box[3]))
        for y, start, end in runs:
            mask.paste(255, (start - box[0], y - box[1], end - box[0], y - box[1] + 1))
        crop = image.crop((box[0], box[1], box[0] + box[2], box[1] + box[3]))
        shade = tuple(int(v) for v in ImageStat.Stat(crop, mask).median)
        things.append(Thing(_shape_of(runs, box), color_name(shade), shade, box, _point_inside(runs), area))

    things = _without_drawings(things, limit=260 / factor)
    # One or two characters on a tile are read again later, all in the same way, so that equal tiles read equal.
    small = [
        (text, box) for text, box in small
        if len(text) > 2 or not any(_holds(t.box, _middle(box)) and max(t.box[2:]) <= 260 / factor for t in things)
    ]
    drawn: dict[int, tuple[Thing, list[Box]]] = {}
    for runs in _connected(edges.filter(ImageFilter.MaxFilter(9))):
        x, y, width, height = _bounds(runs)
        box = (x + 4, y + 4, max(1, width - 8), max(1, height - 8))
        if min(box[2:]) < least * 0.6 or max(box[2:]) < least or max(box[2:]) > 260 / factor:
            continue
        if any(_overlap(box, word) > 0.3 * box[2] * box[3] for _, word in small):
            continue
        holder = min((t for t in things if _inside(box, t.box)), key=lambda t: t.area, default=None)
        if holder is None:
            holder = next((t for t in things if _overlap(box, t.box) > 0.4 * box[2] * box[3]), None)
            if holder is not None and (
                max(holder.box[2:]) > 80 / factor
                or not (holder.shape.startswith("triangle") or holder.shape in ("irregular shape", "drawing"))
            ):
                continue  # only the outline of a plain shape
        if holder is None:
            ink, (cx, cy) = _ink(image, box), _middle(box)
            holder = Thing("drawing", color_name(ink), ink, box, (int(cx), int(cy)), box[2] * box[3])
            things.append(holder)
        drawn.setdefault(id(holder), (holder, []))[1].append(box)
    marks = [(holder, _union(boxes)) for holder, boxes in drawn.values()]
    for holder, box in marks:
        holder.mark_ink = _ink(image, box)
        holder.mark_box = tuple(v * factor for v in box)
    _name_marks(image, marks)

    for text, box in small:
        holder = min((t for t in things if _holds(t.box, _middle(box))), key=lambda t: t.area, default=None)
        if holder is not None:
            holder.text = f"{holder.text} {text}".strip()

    for t in things:
        t.box = tuple(v * factor for v in t.box)
        t.at = (t.at[0] * factor + factor // 2, t.at[1] * factor + factor // 2)
        t.area *= factor * factor
    return sorted(things, key=lambda t: (t.box[1], t.box[0]))


def _inside(inner: Box, outer: Box) -> bool:
    return (
        inner[0] > outer[0] and inner[1] > outer[1]
        and inner[0] + inner[2] < outer[0] + outer[2] and inner[1] + inner[3] < outer[1] + outer[3]
        and inner[2] * inner[3] < 0.7 * outer[2] * outer[3]
    )


# --- Boards ---


def _is_grid(cells: list[Thing]) -> bool:
    """Whether cells with a row sit at even distances. Pieces of a photo and lists do not."""
    rows: dict[int, list[Thing]] = {}
    for t in cells:
        rows.setdefault(t.row, []).append(t)
    if len(cells) < 2 * len(rows):
        return False
    gaps = []
    for row in rows.values():
        middles = sorted(_middle(t.box)[0] for t in row)
        gaps += [b - a for a, b in zip(middles, middles[1:])]
    pitch = min(gaps)
    if pitch < 0.8 * median(t.box[2] for t in cells) or max(gaps) > 12 * pitch:
        return False
    first = min(_middle(t.box)[0] for t in cells)
    steps = [(_middle(t.box)[0] - first) / (pitch / 2) for t in cells]
    return sum(abs(s - round(s)) < 0.25 for s in steps) >= 0.9 * len(cells)


def _tint(board: list[Thing]) -> None:
    """Note the colour of each drawing if the board has drawings in clearly different colours."""
    inks: list[RGB] = []
    for t in board:
        if t.mark_ink and all(math.dist(t.mark_ink, k) > 60 for k in inks):
            inks.append(t.mark_ink)
    if len(inks) > 1:
        for t in board:
            if t.mark_ink:
                t.tint = color_name(min(inks, key=lambda k: math.dist(t.mark_ink, k)))


def find_boards(things: list[Thing]) -> list[list[Thing]]:
    """Groups of four or more things of the same size, with row and col filled in."""
    boards = []
    left = [t for t in things if t.shape != "drawing"]
    while left:
        first = left[0]
        alike = [
            t for t in left
            if all(0.8 < a / b < 1.25 for a, b in zip(t.box[2:], first.box[2:]))
        ]
        left = [t for t in left if t not in alike]
        if len(alike) < 4:
            continue
        height = median(t.box[3] for t in alike)
        alike.sort(key=lambda t: _middle(t.box)[1])
        row, last = 0, None
        for t in alike:
            y = _middle(t.box)[1]
            if last is None or y - last > 0.35 * height:
                row += 1
            t.row, last = row, y
        if not _is_grid(alike):
            for t in alike:
                t.row = 0
            continue
        alike.sort(key=lambda t: (t.row, t.box[0]))
        for r in range(1, row + 1):
            for col, t in enumerate((t for t in alike if t.row == r), 1):
                t.col = col
        _tint(alike)
        boards.append(alike)
    return boards


def kinds(board: list[Thing]) -> list[str]:
    """What each cell is, in words that differ wherever the cells do."""
    shades: dict[str, list[RGB]] = {}
    for t in board:
        known = shades.setdefault(t.color, [])
        if all(math.dist(t.shade, k) > 24 for k in known):
            known.append(t.shade)
    mixed = len({t.shape for t in board}) > 1
    names = []
    for t in board:
        name = t.color
        if len(shades[t.color]) > 1:
            shade = min(shades[t.color], key=lambda k: math.dist(t.shade, k))
            name += " #{:02x}{:02x}{:02x}".format(*shade)
        names.append(f"{name} {t.shape}" if mixed else name)
    return names


def content(t: Thing) -> str:
    """What is written or drawn on a thing."""
    inner = t.text or t.icon or (f"symbol {t.mark}" if t.mark else "")
    return f"{t.tint} {inner}" if t.tint and inner else inner


def draw_board(board: list[Thing], labels: list[str]) -> list[str]:
    """Lines of text with each cell's label where the cell is."""
    middles = [_middle(t.box)[0] for t in board]
    pitches = [
        b - a for (a, ta), (b, tb) in zip(zip(middles, board), zip(middles[1:], board[1:])) if ta.row == tb.row
    ]
    half = (min(pitches) if pitches else median(t.box[2] for t in board)) / 2
    room = math.ceil((max(map(len, labels)) + 2) / 2)
    lines = [""] * board[-1].row
    for t, x, label in zip(board, middles, labels):
        lines[t.row - 1] = lines[t.row - 1].ljust(round((x - min(middles)) / half) * room) + label
    return lines


# --- Reading what is drawn on a thing ---

_ICON_FONTS = ("C:/Windows/Fonts/SegoeIcons.ttf", "C:/Windows/Fonts/segmdl2.ttf")
_ICONS = {
    "play": 0xE768, "pause": 0xE769, "close": 0xE711, "menu": 0xE700, "search": 0xE721, "plus": 0xE710,
    "check mark": 0xE73E, "arrow down": 0xE70D, "arrow up": 0xE70E, "arrow left": 0xE76B, "arrow right": 0xE76C,
    "settings": 0xE713, "home": 0xE80F, "star": 0xE735, "heart": 0xEB52, "trash": 0xE74D, "edit": 0xE70F,
    "more": 0xE712, "refresh": 0xE72C, "back": 0xE72B, "forward": 0xE72A, "download": 0xE896, "lock": 0xE72E,
    "person": 0xE77B, "mail": 0xE715, "microphone": 0xE720, "speaker": 0xE767,
}
_ICON_SIZE = 20
_ICON_MATCH, _ICON_LEAD = 0.75, 0.12


def _on_black(gray: Image.Image) -> Image.Image:
    """The drawing in white on black, whichever way round it was."""
    gray = ImageOps.autocontrast(gray)
    rim = gray.crop((0, 0, gray.width, 1)).tobytes() + gray.crop((0, gray.height - 1, *gray.size)).tobytes()
    return ImageOps.invert(gray) if median(rim) > 127 else gray


def _icon_look(gray: Image.Image) -> list[float] | None:
    box = gray.point([0] * 90 + [255] * 166).getbbox()
    if box is None:
        return None
    gray = gray.crop(box)
    side = max(gray.size)
    page = Image.new("L", (side, side))
    page.paste(gray, ((side - gray.width) // 2, (side - gray.height) // 2))
    values = page.resize((_ICON_SIZE, _ICON_SIZE), Image.Resampling.BOX).filter(ImageFilter.GaussianBlur(0.8)).tobytes()
    mean = sum(values) / len(values)
    size = math.sqrt(sum((v - mean) ** 2 for v in values)) or 1
    return [(v - mean) / size for v in values]


@lru_cache(maxsize=1)
def _known_icons() -> list[tuple[str, list[float]]]:
    """Windows' own icons in several line widths, plus plain shapes so that those are not taken for icons."""
    known = []

    def _add(name: str, drawing: Image.Image) -> None:
        look = _icon_look(drawing)
        if look is not None:
            known.append((name, look))

    for path in _ICON_FONTS:
        try:
            font = ImageFont.truetype(path, 96)
        except OSError:
            continue
        for name, code in _ICONS.items():
            drawing = Image.new("L", (160, 160))
            ImageDraw.Draw(drawing).text((80, 80), chr(code), fill=255, font=font, anchor="mm")
            for wider in (1, 5, 9, 13):
                _add(name, drawing.filter(ImageFilter.MaxFilter(wider)))
    for name, points in {
        "": [(20, 20), (140, 20), (140, 140), (20, 140)],
        "play": [(30, 20), (134, 80), (30, 140)],
        " ": [(80, 20), (150, 140), (10, 140)],
    }.items():
        drawing = Image.new("L", (160, 160))
        ImageDraw.Draw(drawing).polygon(points, fill=255)
        _add(name.strip(), drawing)
    for fill in (255, 0):
        drawing = Image.new("L", (160, 160))
        ImageDraw.Draw(drawing).ellipse((20, 20, 140, 140), fill=fill, outline=255, width=24)
        _add("", drawing)
    return known


def icon_name(crop: Image.Image) -> str:
    """The common icon this looks like, or "" when unsure."""
    look = _icon_look(_on_black(crop.convert("L")))
    if look is None:
        return ""
    best: dict[str, float] = {}
    for name, known in _known_icons():
        best[name] = max(best.get(name, -1.0), sum(a * b for a, b in zip(look, known)))
    (name, score), (_, second) = sorted(best.items(), key=lambda b: -b[1])[:2] if len(best) > 1 else [("", 0), ("", 0)]
    return name if score >= _ICON_MATCH and score - second >= _ICON_LEAD else ""


def character_page(crop: Image.Image) -> Image.Image | None:
    """A page for OCR with the drawing after a printed word. On its own a single character is never read."""
    height = 32
    gray = ImageOps.invert(_on_black(crop.convert("L")))
    box = ImageOps.invert(gray).point([0] * 90 + [255] * 166).getbbox()
    if box is None:
        return None
    gray = gray.crop(box)
    if gray.width > 3 * gray.height:
        return None
    glyph = gray.resize((max(1, round(gray.width * height / gray.height)), height), Image.Resampling.LANCZOS)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/seguisb.ttf", 45)
    except OSError:
        return None
    page = Image.new("L", (glyph.width + 12 * height, 3 * height), 255)
    draw = ImageDraw.Draw(page)
    draw.text((height, 2 * height), "Number", fill=0, font=font, anchor="ls")
    page.paste(glyph, (round(height * 1.6 + draw.textlength("Number", font=font)), height))
    return page.convert("RGB")
