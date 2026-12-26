"""The look tool: a window described in words, with an id for everything that can be clicked."""

from __future__ import annotations

import asyncio
import itertools
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops, ImageStat

from . import background as _background
from . import ocr as _ocr
from . import uia as _uia
from . import vision as _vision
from .capture import Shot, changed_box, grab
from .vision import Box, Thing
from .wake import client as _wake
from .wake.model import MAX_FOUND as _MAX_FOUND
from .win32 import get_window_rect, raise_if_cancelled, user32

_SAME = 0.97  # how alike two drawings must be, 1 being identical
_MAX_READ = 60  # drawings to read one by one; each takes a few milliseconds
_QUIET_S, _QUIET_MAX_S = 0.25, 1.5  # how long the picture must hold still, and how long to wait for that
_CHANGED = 28  # average difference, 0-255, from which a thing counts as changed


@dataclass
class _Seen:
    hwnd: int
    thing: Thing
    box: Box  # relative to the window, so that moving the window does no harm
    at: tuple[int, int]
    picture: Image.Image
    says: str


_lock = threading.Lock()
_seen: dict[str, _Seen] = {}
_ids = itertools.count(1)
_readings: list[tuple[float, list[float], tuple[str, str]]] = []  # drawings read before


def is_visual_id(element_id: str | None) -> bool:
    return bool(element_id) and str(element_id)[0] == "v" and str(element_id)[1:].isdigit()


def _small(image: Image.Image, box: Box) -> Image.Image:
    x, y, width, height = box
    return image.crop((x, y, x + width, y + height)).convert("RGB").resize((8, 8), Image.Resampling.BOX)


def _hex(shade: _vision.RGB) -> str:
    return "#{:02x}{:02x}{:02x}".format(*shade)


def _difference(a: Image.Image, b: Image.Image) -> float:
    return max(ImageStat.Stat(ImageChops.difference(a, b)).mean)


def _still(**target: Any) -> tuple[Shot, bool]:
    """Capture once nothing moves any more. The flag is set if that never happened."""
    start = quiet_since = time.monotonic()
    shot = grab(**target)
    gray = shot.image.convert("L")
    while True:
        time.sleep(0.06)
        raise_if_cancelled()
        shot = grab(**target)
        before, gray, now = gray, shot.image.convert("L"), time.monotonic()
        if changed_box(before, gray) is not None:
            quiet_since = now
        elif now - quiet_since >= _QUIET_S:
            return shot, False
        if now - start >= _QUIET_MAX_S:
            return shot, True


def picture_of(hwnd: int) -> Image.Image:
    return grab(hwnd=hwnd).image.convert("L")


def changed_since(hwnd: int, before: Image.Image, wait_s: float = 0.4) -> bool:
    """Whether the window looks different from before, giving it a moment to react."""
    deadline = time.monotonic() + wait_s
    while user32.IsWindow(hwnd):
        if changed_box(before, picture_of(hwnd)) is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def resolve(element_id: str) -> dict[str, Any]:
    """Where a thing is now, in the form uia.resolve_element uses. Fails if it no longer looks the same."""
    seen = _seen.get(element_id)
    if seen is None or not user32.IsWindow(seen.hwnd):
        raise ValueError(f"stale_element_id: '{element_id}' is unknown or gone; call look again")
    window = get_window_rect(seen.hwnd)
    x, y, width, height = seen.box
    rect = {"x": window.x + x, "y": window.y + y, "width": width, "height": height}
    shot = grab(hwnd=seen.hwnd, region=rect)
    if _difference(_small(shot.image, (0, 0, *shot.image.size)), seen.picture) > _CHANGED:
        raise ValueError(f"stale_element_id: '{element_id}' ({seen.says}) looks different now; call look again")
    return {
        "id": element_id,
        "hwnd": seen.hwnd,
        "role": seen.thing.shape,
        "name": _vision.content(seen.thing),
        "rect": rect,
        "center": {"x": window.x + seen.at[0], "y": window.y + seen.at[1]},
    }


def _remember(hwnd: int, looked_at: Box, things: list[tuple[Thing, str]], image: Image.Image) -> tuple[list[str], list[str]]:
    """Give each thing an id, keeping the one it had. Returns the ids and what changed since last time."""
    ids: list[str] = []
    changes: dict[str, list[str]] = {}
    dx, dy = looked_at[:2]
    with _lock:
        for gone in [k for k, s in _seen.items() if not user32.IsWindow(s.hwnd)]:
            del _seen[gone]
        before = {
            k: s for k, s in _seen.items()
            if s.hwnd == hwnd and _vision._holds(looked_at, _vision._middle(s.box))
        }
        had_any = bool(before)
        for thing, says in things:
            box = (thing.box[0] + dx, thing.box[1] + dy, *thing.box[2:])
            size = box[2] * box[3]
            old = next(
                (k for k, s in before.items()
                 if _vision._overlap(box, s.box) > 0.7 * max(size, s.box[2] * s.box[3])), None,
            )
            new = _Seen(hwnd, thing, box, (thing.at[0] + dx, thing.at[1] + dy), _small(image, thing.box), says)
            if old is None:
                old = f"v{next(_ids)}"
                if had_any:
                    changes.setdefault(f"new, {says}", []).append(old)
            else:
                was = before.pop(old)
                # The exact shade is only named next to a similar one, so naming it is no change.
                if re.sub(" #[0-9a-f]{6}", "", was.says) != re.sub(" #[0-9a-f]{6}", "", says):
                    changes.setdefault(f"was {was.says}, now {says}", []).append(old)
                elif _difference(was.picture, new.picture) > _CHANGED:
                    plain, shades = re.sub(" #[0-9a-f]{6}", "", says), [_hex(t.shade) for t in (was.thing, thing)]
                    what = f"changed shade from {shades[0]} to {shades[1]}" if shades[0] != shades[1] else "looks different"
                    changes.setdefault(f"{what}, still {plain}", []).append(old)
            _seen[old] = new
            ids.append(old)
        for key, was in before.items():
            changes.setdefault("gone" if len(before) > 8 else f"gone, was {was.says}", []).append(key)
            del _seen[key]
    if had_any and not changes:
        return ids, ["nothing"]
    return ids, [f"{', '.join(keys) if len(keys) <= 40 else f'{len(keys)} things'}: {what}" for what, keys in changes.items()]


async def _read_drawings(image: Image.Image, things: list[Thing]) -> None:
    """Fill in the character or icon name of what is drawn on each thing."""
    known = list(_readings)
    for thing in [t for t in things if t.mark_box and not t.text][:_MAX_READ]:
        x, y, width, height = thing.mark_box
        crop = image.crop((max(0, x - 2), max(0, y - 2), x + width + 2, y + height + 2))
        # The same drawing must always read the same, also on another background or in a later look.
        ratio, drawing = width / height, _vision._icon_look(_vision._on_black(crop.convert("L")))
        if drawing is None:
            continue
        same = next(
            (r for q, d, r in known if 0.9 < q / ratio < 1.1 and sum(a * b for a, b in zip(d, drawing)) > _SAME), None
        )
        if same is None:
            icon, text = await asyncio.to_thread(_vision.icon_name, crop), ""
            page = _vision.character_page(crop)
            if page is not None:
                words = (await _ocr._recognize(page, None))[0].split()
                if len(words) == 2 and words[0] == "Number" and len(words[1]) <= 3 and words[1].isalnum():
                    text = words[1]
            same = text, icon
            known.append((ratio, drawing, same))
            if text or icon:
                _readings.append(known[-1])
                del _readings[:-120]
        text, icon = same
        # An X may be a letter or a close button, so say both.
        thing.text, thing.icon = ("", f"{icon} icon or {text}") if text and icon else (text, icon and f"{icon} icon")


def _named_controls(hwnd: int) -> list[tuple[str, Box]]:
    """Controls that can already be clicked by name."""
    try:
        with _wake.quiet():
            tree = _uia.get_ui_tree(hwnd, compact=False, max_nodes=400, timeout_ms=1500)
    except (ValueError, RuntimeError):
        return []
    return [
        (e["name"], tuple(e["screen_rect"][k] for k in ("x", "y", "width", "height")))
        for e in tree["elements"] if e["name"] and e["role"] not in ("Document", "Window", "Pane")
    ]


def _text_lines(lines: list[dict[str, Any]], things: list[Thing], boards: list[list[Thing]]) -> list[dict[str, Any]]:
    """The text on screen, without what OCR made of tiles and circles."""
    cells = [t.box for b in boards for t in b]
    boxes = [t.box for t in things]

    def _on(box: Box, others: list[Box]) -> bool:
        return any(_vision._holds(o, _vision._middle(box)) or _vision._covers(box, o) for o in others)

    kept = []
    for line in lines:
        words = []
        for word in line["words"]:
            text, box = word["text"], tuple(word["rect"].values())
            made_up = any(_vision._covers(box, cell) for cell in cells) or (len(text) <= 3 and _on(box, cells))
            if not made_up and not (_vision.only_circles(text) and _on(box, boxes)):
                words.append(word)
        if words:
            area = _ocr._union_rects([w["screen_rect"] for w in words])
            text = line["text"] if len(words) == len(line["words"]) else " ".join(w["text"] for w in words)
            kept.append({"text": text, "at": [area["x"] + area["width"] // 2, area["y"] + area["height"] // 2]})
    return kept


def _describe(thing: Thing, kind: str = "") -> str:
    says = kind or thing.color
    if thing.shape == "drawing" or (not kind and thing.shape == "irregular shape" and thing.icon):
        says += " drawing"
    elif not says.endswith(thing.shape):
        says += f" {thing.shape}"
    inner = _vision.content(thing)
    return f"{says} with {inner}" if inner else says


async def look(
    hwnd: int,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    min_size: int = 12,
    max_items: int = 60,
) -> dict[str, Any]:
    """Capture a window and describe its text, boards, and other visible things."""
    if _background.is_enabled() and _wake.is_listening():
        _wake.present("watch", hwnd=int(hwnd))
    shot, moving = await asyncio.to_thread(_still, hwnd=hwnd, region=region, coord_space=coord_space)
    image, rect = shot.image, shot.rect
    if _wake.is_listening():
        app = _wake.friendly_app_name(hwnd)
        _wake.emit_action(f"Look at {app}" if app else "Look at the window")
        _wake.present("look", kind="tree", rect=_wake.rect_to_list(rect))

    read = await _ocr.ocr_image(image, offset_x=rect.x, offset_y=rect.y)
    if shot.source == "screen":
        read = _ocr._without_own_labels(read)
    words = [(w["text"], tuple(w["rect"].values())) for line in read["lines"] for w in line["words"]]
    things = await asyncio.to_thread(_vision.find_things, image, words, min_size)
    boards = _vision.find_boards(things)
    controls = await asyncio.to_thread(_named_controls, hwnd)

    on_board = {id(t) for board in boards for t in board}
    singles = []
    for thing in things:
        at = (thing.at[0] + rect.x, thing.at[1] + rect.y)
        named = any(_vision._holds(box, at) and box[2] * box[3] < 12 * thing.area for _, box in controls)
        if id(thing) not in on_board and not named:
            singles.append(thing)
    boards = [
        b for b in boards
        if sum(any(_vision._holds(box, (t.at[0] + rect.x, t.at[1] + rect.y)) and box[2] * box[3] < 4 * t.area
                   for _, box in controls) for t in b) < len(b) / 2
    ]
    singles.sort(key=lambda t: -t.area)
    left_out = max(0, len(singles) - max(0, int(max_items)))
    singles = sorted(singles[: max(0, int(max_items))], key=lambda t: (t.box[1], t.box[0]))
    await _read_drawings(image, [t for b in boards for t in b] + singles)

    window = get_window_rect(hwnd)
    said: list[tuple[Thing, str]] = []
    board_kinds = [_vision.kinds(b) for b in boards]
    for board, names in zip(boards, board_kinds):
        said += [(t, _describe(t, name)) for t, name in zip(board, names)]
    said += [(t, _describe(t)) for t in singles]
    looked_at = (rect.x - window.x, rect.y - window.y, rect.width, rect.height)
    ids, changes = _remember(int(hwnd), looked_at, said, image)
    id_of = {id(t): i for (t, _), i in zip(said, ids)}

    out: dict[str, Any] = {
        "hwnd": int(hwnd),
        "text": _text_lines(read["lines"], things, boards)[:80],
        "boards": [],
        "things": [
            {"id": id_of[id(t)], "is": says, "at": [t.at[0] + rect.x, t.at[1] + rect.y], "size": list(t.box[2:])}
            for t, says in said[len(said) - len(singles):]
        ],
    }
    for board, names in zip(boards, board_kinds):
        groups: dict[str, list[str]] = {}
        for t, name in zip(board, names):
            inner = _vision.content(t)
            groups.setdefault(f"{name} with {inner}" if inner else name, []).append(id_of[id(t)])
        shapes = {t.shape for t in board}
        out["boards"].append({
            "is": f"{len(board)} {shapes.pop() if len(shapes) == 1 else 'shape'}s in {board[-1].row} rows",
            "map": _vision.draw_board(
                board,
                [f"{id_of[id(t)]}={_vision.content(t) or name}".replace("symbol ", "symbol")
                 for t, name in zip(board, names)],
            ),
            "cells": groups,
        })
    if left_out:
        out["left_out"] = f"{left_out} smaller things; pass region to look closer"
    if changes:
        out["changed"] = changes[:40]
    if moving:
        out["still_changing"] = "The window kept moving, so this may be out of date; look again."
    if shot.note:
        out["note"] = shot.note
    if said and _wake.is_listening():
        found = [[t.box[0] + rect.x, t.box[1] + rect.y, *t.box[2:]] for t, _ in said[:_MAX_FOUND]]
        _wake.present("found", kind="tree", rects=found)
    return out
