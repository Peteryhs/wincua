"""Tests for finding unnamed controls by colour."""

from __future__ import annotations

import math

import pytest
from PIL import Image, ImageDraw

from wincua import capture, colors, win32

RED, BLUE, ORANGE, DARK = (224, 49, 49), (34, 100, 220), (250, 140, 20), (20, 22, 30)


def _hexagon(cx: int, cy: int, radius: int) -> list[tuple[float, float]]:
    angles = [math.radians(60 * i + 30) for i in range(6)]
    return [(cx + radius * math.cos(a), cy + radius * math.sin(a)) for a in angles]


def _board() -> tuple[Image.Image, list[tuple[int, int]]]:
    """A honeycomb whose cells touch, with only a thin outline between them."""
    img = Image.new("RGB", (640, 420), DARK)
    draw = ImageDraw.Draw(img)
    red = []
    for row in range(4):
        for col in range(6):
            cx, cy = 80 + col * 78 + (row % 2) * 39, 70 + row * 68
            fill = (RED, BLUE, ORANGE)[(row + col) % 3]
            draw.polygon(_hexagon(cx, cy, 45), fill=fill, outline=DARK, width=2)
            if fill == RED:
                red.append((cx, cy))
    return img, red


def test_finds_every_red_hexagon_and_nothing_else() -> None:
    img, expected = _board()
    found = sorted(f["at"] for f in colors.find_regions(img, "red"))
    assert len(found) == len(expected)
    for (x, y), (cx, cy) in zip(found, sorted(expected), strict=True):
        assert abs(x - cx) <= 3 and abs(y - cy) <= 3
        assert img.getpixel((x, y)) == RED


def test_neighbouring_cells_of_the_same_colour_stay_apart() -> None:
    img = Image.new("RGB", (300, 120), DARK)
    draw = ImageDraw.Draw(img)
    for cx in (70, 148):
        draw.polygon(_hexagon(cx, 60, 45), fill=RED, outline=DARK, width=2)
    assert len(colors.find_regions(img, "red")) == 2


def test_click_point_is_on_the_colour_even_when_the_middle_is_not() -> None:
    img = Image.new("RGB", (200, 200), DARK)
    ImageDraw.Draw(img).rectangle((20, 20, 180, 180), outline=RED, width=12)
    (ring,) = colors.find_regions(img, "red")
    assert img.getpixel(ring["at"]) == RED
    assert ring["box"] == (20, 20, 161, 161)


def test_small_specks_are_ignored() -> None:
    img = Image.new("RGB", (200, 100), DARK)
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 10, 15, 15), fill=RED)
    draw.rectangle((60, 20, 110, 70), fill=RED)
    assert len(colors.find_regions(img, "red")) == 1
    assert len(colors.find_regions(img, "red", min_size=4)) == 2


@pytest.mark.parametrize(
    ("name", "rgb"),
    [
        ("red", (239, 68, 68)), ("red", (225, 29, 72)), ("orange", (249, 115, 22)),
        ("yellow", (250, 204, 21)), ("green", (34, 197, 94)), ("cyan", (6, 182, 212)),
        ("blue", (59, 130, 246)), ("purple", (139, 92, 246)), ("pink", (236, 72, 153)),
        ("white", (255, 255, 255)), ("grey", (128, 128, 128)), ("black", (0, 0, 0)),
    ],
)
def test_common_shades_have_exactly_one_name(name: str, rgb: tuple[int, int, int]) -> None:
    img = Image.new("RGB", (40, 40), rgb)
    wanted = colors._ALIASES.get(name, name)
    assert [n for n in colors._NAMED if colors.find_regions(img, n)] == [wanted]
    assert colors.find_regions(img, name)[0]["color"] == "#{:02x}{:02x}{:02x}".format(*rgb)


def test_hex_colour_uses_tolerance() -> None:
    img = Image.new("RGB", (40, 40), RED)
    assert colors.find_regions(img, "#e03131", tolerance=0)
    assert colors.find_regions(img, "d02525", tolerance=20)
    assert not colors.find_regions(img, "#d02525", tolerance=5)


def test_unknown_colour_lists_the_names() -> None:
    with pytest.raises(ValueError, match="Unknown color 'reddish'.*red, orange"):
        colors.find_regions(Image.new("RGB", (40, 40)), "reddish")


def test_positions_are_on_screen_and_results_are_capped(monkeypatch) -> None:
    img, expected = _board()
    shot = capture.Shot(img, win32.Rect(-1000, 300, img.width, img.height), "screen", "screen")
    monkeypatch.setattr(colors, "grab", lambda **k: shot)
    res = colors.find_color("red", max_results=3)
    assert len(res["matches"]) == 3
    assert res["total"] == len(expected)
    for match in res["matches"]:
        x, y = match["at"]
        assert img.getpixel((x + 1000, y - 300)) == RED
