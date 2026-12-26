"""Find areas of one colour on screen, for controls that have no name and no text."""

from __future__ import annotations

import re

from PIL import Image, ImageChops, ImageFilter, ImageStat

from . import background as _background
from .capture import grab
from .wake import client as _wake
from .wake.model import MAX_FOUND as _MAX_FOUND

# Hue in degrees, then saturation and brightness from 0 to 1. A hue range may pass through 0.
_NAMED: dict[str, tuple[tuple[int, int], tuple[float, float], tuple[float, float]]] = {
    "red": ((345, 12), (0.45, 1), (0.3, 1)),
    "orange": ((12, 42), (0.45, 1), (0.3, 1)),
    "yellow": ((42, 68), (0.45, 1), (0.3, 1)),
    "green": ((68, 165), (0.3, 1), (0.25, 1)),
    "cyan": ((165, 195), (0.3, 1), (0.3, 1)),
    "blue": ((195, 255), (0.35, 1), (0.3, 1)),
    "purple": ((255, 290), (0.3, 1), (0.3, 1)),
    "pink": ((290, 345), (0.25, 1), (0.4, 1)),
    "white": ((0, 360), (0, 0.1), (0.9, 1)),
    "gray": ((0, 360), (0, 0.12), (0.15, 0.9)),
    "black": ((0, 360), (0, 1), (0, 0.15)),
}
_ALIASES = {"grey": "gray", "violet": "purple", "magenta": "pink", "teal": "cyan"}

Run = tuple[int, int, int]  # row, first column, column after the last


def _between(low: float, high: float, top: float) -> list[int]:
    values = [v * top / 255 for v in range(256)]
    if low <= high:
        return [255 if low <= v <= high else 0 for v in values]
    return [255 if v >= low or v <= high else 0 for v in values]


def _mask(image: Image.Image, color: str, tolerance: int) -> Image.Image:
    """White where the picture has the colour, black elsewhere."""
    name = color.strip().lower()
    name = _ALIASES.get(name, name)
    if name in _NAMED:
        hue, saturation, brightness = _NAMED[name]
        h, s, v = image.convert("HSV").split()
        parts = [
            h.point(_between(*hue, 360)),
            s.point(_between(*saturation, 1)),
            v.point(_between(*brightness, 1)),
        ]
    elif re.fullmatch(r"#?[0-9a-f]{6}", name):
        wanted = bytes.fromhex(name.lstrip("#"))
        parts = [
            band.point([255 if abs(v - want) <= tolerance else 0 for v in range(256)])
            for band, want in zip(image.split(), wanted, strict=True)
        ]
    else:
        raise ValueError(f"Unknown color '{color}'; use #rrggbb or one of: {', '.join(_NAMED)}")
    return ImageChops.darker(ImageChops.darker(parts[0], parts[1]), parts[2])


def _connected(mask: Image.Image) -> list[list[Run]]:
    """Group the white pixels that touch, as horizontal runs."""
    width, height = mask.size
    data = mask.tobytes()
    runs: list[Run] = []
    parent: list[int] = []

    def _root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    above: range = range(0)
    for y in range(height):
        first = len(runs)
        for m in re.finditer(rb"\xff+", data[y * width : (y + 1) * width]):
            runs.append((y, m.start(), m.end()))
            parent.append(len(parent))
        row = range(first, len(runs))
        i, j = above.start, row.start
        while i < above.stop and j < row.stop:
            if runs[i][1] < runs[j][2] and runs[j][1] < runs[i][2]:
                parent[_root(j)] = _root(i)
            if runs[i][2] < runs[j][2]:
                i += 1
            else:
                j += 1
        above = row

    groups: dict[int, list[Run]] = {}
    for i, run in enumerate(runs):
        groups.setdefault(_root(i), []).append(run)
    return list(groups.values())


def _point_inside(runs: list[Run]) -> tuple[int, int]:
    """The middle of the area, or the closest good spot if the middle is a hole or outside it."""
    area = sum(end - start for _, start, end in runs)
    cx = round(sum((start + end - 1) / 2 * (end - start) for _, start, end in runs) / area)
    cy = round(sum(y * (end - start) for y, start, end in runs) / area)
    if any(y == cy and start <= cx < end for y, start, end in runs):
        return cx, cy
    longest = max(end - start for _, start, end in runs)
    y, start, end = min(
        (run for run in runs if (run[2] - run[1]) * 2 >= longest),
        key=lambda run: abs((run[1] + run[2]) / 2 - cx) + abs(run[0] - cy),
    )
    return (start + end - 1) // 2, y


def find_regions(
    image: Image.Image, color: str, tolerance: int = 40, min_size: int = 12
) -> list[dict]:
    """Areas of the colour at least min_size wide and high, largest first, relative to the picture."""
    # Trimming a pixel off every edge drops specks and separates areas joined by a hairline.
    mask = _mask(image, color, tolerance).filter(ImageFilter.MinFilter(3))
    found = []
    for runs in _connected(mask):
        x0, x1 = max(0, min(r[1] for r in runs) - 1), min(image.width, max(r[2] for r in runs) + 1)
        y0, y1 = max(0, runs[0][0] - 1), min(image.height, runs[-1][0] + 2)
        if x1 - x0 < min_size or y1 - y0 < min_size:
            continue
        box = (x0, y0, x1, y1)
        shade = ImageStat.Stat(image.crop(box), mask.crop(box)).median
        found.append(
            {
                "at": _point_inside(runs),
                "box": (x0, y0, x1 - x0, y1 - y0),
                "color": "#{:02x}{:02x}{:02x}".format(*map(int, shade)),
                "area": sum(end - start for _, start, end in runs),
            }
        )
    return sorted(found, key=lambda f: -f["area"])


def find_color(
    color: str,
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    tolerance: int = 40,
    min_size: int = 12,
    max_results: int = 60,
    source: str = "auto",
) -> dict:
    """Capture a window or screen region and list the areas of one colour in it."""
    if _background.is_enabled() and hwnd is not None and _wake.is_listening():
        _wake.present("watch", hwnd=int(hwnd))
    shot = grab(hwnd=hwnd, region=region, coord_space=coord_space, source=source)
    rect = shot.rect
    if _wake.is_listening():
        app = _wake.friendly_app_name(hwnd)
        _wake.emit_action(f"Look for {color} in {app}" if app else f"Look for {color} on screen")
        _wake.present("look", kind="tree", rect=_wake.rect_to_list(rect))

    regions = find_regions(shot.image, color, tolerance=tolerance, min_size=min_size)
    matches = []
    for found in regions[: max(0, int(max_results))]:
        (x, y), (left, top, width, height) = found["at"], found["box"]
        matches.append(
            {
                "at": [x + rect.x, y + rect.y],
                "screen_rect": {"x": left + rect.x, "y": top + rect.y, "width": width, "height": height},
                "color": found["color"],
            }
        )
    if matches and _wake.is_listening():
        rects = [_wake.rect_to_list(m["screen_rect"]) for m in matches[:_MAX_FOUND]]
        _wake.present("found", kind="tree", rects=rects)

    out: dict = {
        "matches": matches,
        "total": len(regions),
        "target_rect": rect.to_dict(),
        "source": shot.source,
    }
    if shot.note:
        out["note"] = shot.note
    return out
