"""Offline Windows.Media.Ocr (WinRT) wrapper returning text and bounding boxes."""

from __future__ import annotations

import asyncio
import difflib
import re

from PIL import Image

from .capture import grab_image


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
    compact=True omits the per-word arrays (lines only: text + rect + screen_rect)
    to keep LLM context small; max_lines caps the number of lines returned.
    """
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import (
        BitmapAlphaMode,
        BitmapPixelFormat,
        SoftwareBitmap,
    )
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    rgba = image.convert("RGBA")
    raw_bytes = rgba.tobytes()

    writer = DataWriter()
    writer.write_bytes(raw_bytes)
    rt_buffer = writer.detach_buffer()

    bitmap = SoftwareBitmap.create_copy_from_buffer(
        rt_buffer,
        BitmapPixelFormat.RGBA8,
        rgba.width,
        rgba.height,
        BitmapAlphaMode.STRAIGHT,
    )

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

    result = await engine.recognize_async(bitmap)

    lines_out: list[dict] = []
    for line in result.lines:
        words_out: list[dict] = []
        min_x = float("inf")
        min_y = float("inf")
        max_r = 0.0
        max_b = 0.0
        for word in line.words:
            br = word.bounding_rect
            wx = round(br.x)
            wy = round(br.y)
            ww = round(br.width)
            wh = round(br.height)
            min_x = min(min_x, wx)
            min_y = min(min_y, wy)
            max_r = max(max_r, wx + ww)
            max_b = max(max_b, wy + wh)
            if not compact:
                words_out.append(
                    {
                        "text": word.text,
                        "rect": {"x": wx, "y": wy, "width": ww, "height": wh},
                        "screen_rect": {
                            "x": wx + offset_x,
                            "y": wy + offset_y,
                            "width": ww,
                            "height": wh,
                        },
                    }
                )
        line_rect = (
            {"x": 0, "y": 0, "width": 0, "height": 0}
            if min_x == float("inf")
            else {
                "x": int(min_x),
                "y": int(min_y),
                "width": int(max_r - min_x),
                "height": int(max_b - min_y),
            }
        )
        line_out = {
            "text": line.text,
            "rect": line_rect,
            "screen_rect": {
                "x": line_rect["x"] + offset_x,
                "y": line_rect["y"] + offset_y,
                "width": line_rect["width"],
                "height": line_rect["height"],
            },
        }
        if not compact:
            line_out["words"] = words_out
        lines_out.append(line_out)

    if max_lines is not None:
        lines_out = lines_out[: max(0, int(max_lines))]

    return {
        "text": result.text,
        "width": rgba.width,
        "height": rgba.height,
        "lines": lines_out,
        "compact": bool(compact),
    }


async def ocr_target(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    language: str | None = None,
    coord_space: str = "screen",
    compact: bool = False,
    max_lines: int | None = None,
) -> dict:
    """Capture a window or screen region and run WinRT OCR on it."""
    img, rect = await asyncio.to_thread(
        grab_image, hwnd=hwnd, region=region, coord_space=coord_space
    )
    data = await ocr_image(
        img, offset_x=rect.x, offset_y=rect.y, language=language,
        compact=compact, max_lines=max_lines,
    )
    data["target_rect"] = rect.to_dict()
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
