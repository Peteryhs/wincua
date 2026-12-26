"""Offline Windows.Media.Ocr (WinRT) wrapper returning text and bounding boxes."""

from __future__ import annotations

import asyncio
import difflib
import re
from collections.abc import Callable

from PIL import Image

from . import background as _background
from .capture import grab
from .wake import client as _wake
from .wake.model import MAX_FOUND as _MAX_FOUND


_last_read: tuple[tuple, bytes, str, list[tuple[str, list[tuple]]]] | None = None


async def _recognize(image: Image.Image, language: str | None) -> tuple[str, list[tuple[str, list[tuple]]]]:
    """Return the text and, per line, its text and words as (text, x, y, width, height)."""
    global _last_read
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    gray = image.convert("L").tobytes()
    key = (image.size, language)
    last = _last_read
    if last is not None and last[0] == key and last[1] == gray:
        return last[2], last[3]  # the same pixels again, as when waiting for text to appear

    engine: OcrEngine | None = None
    if language:
        lang = Language(language)
        if not OcrEngine.is_language_supported(lang):
            raise ValueError(f"OCR language '{language}' is not installed on this system")
        engine = OcrEngine.try_create_from_language(lang)
    else:
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            fallback = Language("en-US")
            if OcrEngine.is_language_supported(fallback):
                engine = OcrEngine.try_create_from_language(fallback)
    if engine is None:
        raise RuntimeError(
            "No Windows OCR language pack is available; install one in Windows Settings"
        )

    writer = DataWriter()
    writer.write_bytes(gray)
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.GRAY8, image.width, image.height
    )
    result = await engine.recognize_async(bitmap)
    lines = []
    for line in result.lines:
        words = []
        for word in line.words:
            box = word.bounding_rect
            words.append((word.text, round(box.x), round(box.y), round(box.width), round(box.height)))
        lines.append((line.text, words))
    _last_read = (key, gray, result.text, lines)
    return result.text, lines


def _rect(x: int, y: int, width: int, height: int) -> dict[str, int]:
    return {"x": x, "y": y, "width": width, "height": height}


async def ocr_image(
    image: Image.Image,
    offset_x: int = 0,
    offset_y: int = 0,
    language: str | None = None,
    compact: bool = False,
    max_lines: int | None = None,
) -> dict:
    """Run Windows.Media.Ocr on a Pillow Image and return lines/words with rects.

    rect values are relative to the captured image; screen_rect values are
    screen-absolute (offset-added) — use screen_rect for click/annotate targets.
    compact=True keeps only each line's text and screen_rect, to keep LLM context small;
    max_lines caps the number of lines returned.
    """
    text, read_lines = await _recognize(image, language)
    lines_out: list[dict] = []
    for line_text, words in read_lines[: None if max_lines is None else max(0, int(max_lines))]:
        x = min((w[1] for w in words), default=0)
        y = min((w[2] for w in words), default=0)
        width = max((w[1] + w[3] for w in words), default=0) - x
        height = max((w[2] + w[4] for w in words), default=0) - y
        line_out: dict = {"text": line_text}
        if not compact:
            line_out["rect"] = _rect(x, y, width, height)
        line_out["screen_rect"] = _rect(x + offset_x, y + offset_y, width, height)
        if not compact:
            line_out["words"] = [
                {
                    "text": word,
                    "rect": _rect(wx, wy, ww, wh),
                    "screen_rect": _rect(wx + offset_x, wy + offset_y, ww, wh),
                }
                for word, wx, wy, ww, wh in words
            ]
        lines_out.append(line_out)

    out: dict = {} if compact else {"text": text}
    return {**out, "width": image.width, "height": image.height, "lines": lines_out, "compact": bool(compact)}


# Areas of the screen that hold wincua's own labels, which are not part of any app.
_own_labels: Callable[[], list[dict[str, int]]] = list


def ignore_labels(source: Callable[[], list[dict[str, int]]]) -> None:
    """Leave text inside these screen areas out of everything read from now on."""
    global _own_labels
    _own_labels = source


def _without_own_labels(data: dict) -> dict:
    labels = _own_labels()
    if not labels:
        return data

    def _is_ours(line: dict) -> bool:
        r = line["screen_rect"]
        cx, cy = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
        return any(b["x"] <= cx < b["x"] + b["width"] and b["y"] <= cy < b["y"] + b["height"] for b in labels)

    lines = [line for line in data["lines"] if not _is_ours(line)]
    if len(lines) == len(data["lines"]):
        return data
    kept = {**data, "lines": lines}
    if "text" in data:
        kept["text"] = " ".join(line["text"] for line in lines)
    return kept


async def ocr_target(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    language: str | None = None,
    coord_space: str = "screen",
    compact: bool = False,
    max_lines: int | None = None,
    source: str = "auto",
) -> dict:
    """Capture a window or screen region and run WinRT OCR on it."""
    if _background.is_enabled() and hwnd is not None and _wake.is_listening():
        _wake.present("watch", hwnd=int(hwnd))
    shot = await asyncio.to_thread(
        grab, hwnd=hwnd, region=region, coord_space=coord_space, source=source
    )
    rect = shot.rect
    if _wake.is_listening():
        app = _wake.friendly_app_name(hwnd)
        _wake.emit_action(f"Read text in {app}" if app else "Read text on screen")
        _wake.present("look", kind="ocr", rect=_wake.rect_to_list(rect))
    data = await ocr_image(
        shot.image, offset_x=rect.x, offset_y=rect.y, language=language,
        compact=compact, max_lines=max_lines,
    )
    if shot.source == "screen":
        data = _without_own_labels(data)
    if _wake.is_listening():
        found_rects: list[list[float]] = []
        for line in data.get("lines", []):
            words = line.get("words")
            if words:
                for w in words:
                    rl = _wake.rect_to_list(w.get("screen_rect"))
                    if rl and rl[2] > 0 and rl[3] > 0:
                        found_rects.append(rl)
                        if len(found_rects) >= _MAX_FOUND:
                            break
            else:
                rl = _wake.rect_to_list(line.get("screen_rect"))
                if rl and rl[2] > 0 and rl[3] > 0:
                    found_rects.append(rl)
            if len(found_rects) >= _MAX_FOUND:
                break
        if found_rects:
            _wake.present("found", kind="ocr", rects=found_rects)
    data["target_rect"] = rect.to_dict()
    data["source"] = shot.source
    if shot.note:
        data["note"] = shot.note
    return data


def _norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _union_rects(rects: list[dict[str, int]]) -> dict[str, int]:
    min_x = min(r["x"] for r in rects)
    min_y = min(r["y"] for r in rects)
    max_r = max(r["x"] + r["width"] for r in rects)
    max_b = max(r["y"] + r["height"] for r in rects)
    return {"x": min_x, "y": min_y, "width": max_r - min_x, "height": max_b - min_y}


def find_text_in_ocr(
    ocr_data: dict,
    target: str,
    index: int = 0,
    fuzzy: bool = True,
) -> dict:
    """Find text inside an ocr_image()/ocr_target() result with exact, substring, and fuzzy matching."""
    needle = target.strip()
    if not needle:
        raise ValueError("target text cannot be empty")
    needle_low = needle.lower()
    needle_norm = _norm_text(needle)
    needle_words = max(1, len(needle.split()))

    candidates: list[tuple[str, dict[str, int], dict[str, int]]] = []
    for line in ocr_data.get("lines", []):
        words = line.get("words", [])
        if not words:
            continue
        for w in words:
            candidates.append((w["text"], w["rect"], w["screen_rect"]))
        max_span = min(len(words), max(2, needle_words + 1))
        for span in range(2, max_span + 1):
            for i in range(len(words) - span + 1):
                chunk = words[i : i + span]
                candidates.append(
                    (
                        " ".join(w["text"] for w in chunk),
                        _union_rects([w["rect"] for w in chunk]),
                        _union_rects([w["screen_rect"] for w in chunk]),
                    )
                )
        if len(words) > max_span:
            candidates.append(
                (
                    line["text"],
                    line["rect"],
                    _union_rects([w["screen_rect"] for w in words]),
                )
            )

    scored: list[tuple[int, float, int, int, int, dict]] = []
    for text, rect, srect in candidates:
        t_low = text.lower()
        t_norm = _norm_text(text)
        tier: int | None = None
        score = 1.0
        kind = ""

        if t_low == needle_low:
            tier, kind = 0, "exact"
        elif fuzzy and needle_norm and t_norm == needle_norm:
            tier, kind = 1, "normalized"
        elif needle_low in t_low:
            tier, kind = 2, "substring"
        elif fuzzy and len(needle_norm) >= 3 and len(t_norm) >= 3:
            ratio_low = difflib.SequenceMatcher(None, needle_low, t_low).ratio()
            ratio_norm = difflib.SequenceMatcher(None, needle_norm, t_norm).ratio()
            best = max(ratio_low, ratio_norm)
            if best >= 0.78:
                tier, score, kind = 3, best, "fuzzy"

        if tier is None:
            continue

        cx = srect["x"] + srect["width"] // 2
        cy = srect["y"] + srect["height"] // 2
        scored.append(
            (
                tier,
                -score,
                abs(len(t_low) - len(needle_low)),
                srect["y"],
                srect["x"],
                {
                    "text": text,
                    "rect": rect,
                    "screen_rect": srect,
                    "center": {"x": cx, "y": cy},
                    "match_kind": kind,
                },
            )
        )

    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))

    # Deduplicate overlapping centers (keep highest-ranked candidate)
    deduped: list[dict] = []
    for *_, match in scored:
        mcx, mcy = match["center"]["x"], match["center"]["y"]
        if any(abs(d["center"]["x"] - mcx) <= 8 and abs(d["center"]["y"] - mcy) <= 8 for d in deduped):
            continue
        deduped.append(match)

    if not deduped or index < 0 or index >= len(deduped):
        raise ValueError(
            f"text_not_found: {target!r} (index={index}) not found in OCR output ({len(deduped)} matches)"
        )

    chosen = dict(deduped[index])
    chosen["match_count"] = len(deduped)
    return chosen
