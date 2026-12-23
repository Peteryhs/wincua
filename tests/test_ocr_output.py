"""Tests for OCR output shape: compact mode, max_lines, and screen-absolute line rects."""

from __future__ import annotations

import pytest
from PIL import Image, ImageDraw, ImageFont

from wincua.ocr import ocr_image


def _rendered_text_image() -> Image.Image:
    img = Image.new("RGB", (900, 260), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 48)
    except OSError:
        font = ImageFont.load_default()
    draw.text((40, 30), "Hello world from wincua", fill=(0, 0, 0), font=font)
    draw.text((40, 140), "Second line of text", fill=(0, 0, 0), font=font)
    return img


@pytest.mark.asyncio
async def test_ocr_lines_have_screen_rect() -> None:
    try:
        result = await ocr_image(_rendered_text_image(), offset_x=100, offset_y=200)
    except RuntimeError as exc:
        pytest.skip(f"OCR engine unavailable: {exc}")
    lines = result.get("lines", [])
    assert lines, "OCR returned no lines for rendered text"
    for line in lines:
        assert "rect" in line and "screen_rect" in line
        sr = line["screen_rect"]
        r = line["rect"]
        # screen_rect = rect + offset
        assert sr["x"] == r["x"] + 100
        assert sr["y"] == r["y"] + 200


@pytest.mark.asyncio
async def test_ocr_compact_omits_words() -> None:
    try:
        full = await ocr_image(_rendered_text_image())
        compact = await ocr_image(_rendered_text_image(), compact=True)
    except RuntimeError as exc:
        pytest.skip(f"OCR engine unavailable: {exc}")
    assert compact.get("compact") is True
    assert full.get("compact") is False
    assert full["lines"] and compact["lines"]
    # Compact lines keep text + rects but drop the nested words arrays
    for line in compact["lines"]:
        assert "words" not in line
        assert "text" in line and "screen_rect" in line
    for line in full["lines"]:
        assert "words" in line
    # Same lines either way
    assert [ln["text"] for ln in full["lines"]] == [ln["text"] for ln in compact["lines"]]


@pytest.mark.asyncio
async def test_ocr_max_lines_caps_output() -> None:
    try:
        result = await ocr_image(_rendered_text_image(), max_lines=1)
    except RuntimeError as exc:
        pytest.skip(f"OCR engine unavailable: {exc}")
    assert len(result.get("lines", [])) <= 1
