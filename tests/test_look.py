"""Tests for describing a window in words and clicking what was described."""

from __future__ import annotations

import asyncio
import itertools

import pytest
from PIL import Image, ImageDraw, ImageFont
from test_colors import BLUE, DARK, ORANGE, RED, _hexagon

from wincua import actions, background, capture, look, vision, win32

HWND = 77


@pytest.fixture
def screen(monkeypatch):
    """A pretend window: set screen.image, and move it with screen.x."""

    class Screen:
        image = Image.new("RGB", (640, 420), DARK)
        x, y = 200, 100

        def rect(self, hwnd=None):
            return win32.Rect(self.x, self.y, *self.image.size)

        def grab(self, hwnd=None, region=None, **_):
            if region is None:
                return capture.Shot(self.image, self.rect(), "screen", "screen")
            r = win32.Rect(region["x"], region["y"], region["width"], region["height"])
            left, top = r.x - self.x, r.y - self.y
            return capture.Shot(self.image.crop((left, top, left + r.width, top + r.height)), r, "screen", "screen")

    fake = Screen()
    monkeypatch.setattr(look, "grab", fake.grab)
    monkeypatch.setattr(look, "get_window_rect", fake.rect)
    monkeypatch.setattr(look, "_named_controls", lambda hwnd: [])
    monkeypatch.setattr(look.user32, "IsWindow", lambda hwnd: 1)
    monkeypatch.setattr(look, "_seen", {})
    monkeypatch.setattr(look, "_readings", [])
    monkeypatch.setattr(look, "_ids", itertools.count(1))
    return fake


def _see(**kwargs):
    try:
        return asyncio.run(look.look(HWND, **kwargs))
    except RuntimeError as exc:
        pytest.skip(f"OCR engine unavailable: {exc}")


def _hexes(red: set[int]) -> Image.Image:
    img = Image.new("RGB", (640, 420), DARK)
    draw = ImageDraw.Draw(img)
    for i in range(24):
        row, col = divmod(i, 6)
        fill = RED if i in red else (BLUE, ORANGE)[i % 2]
        draw.polygon(_hexagon(80 + col * 78 + (row % 2) * 39, 70 + row * 68, 45), fill=fill, outline=DARK, width=2)
    return img


def test_board_is_mapped_and_grouped(screen) -> None:
    screen.image = _hexes({0, 7, 20})
    (board,) = _see()["boards"]
    assert board["is"] == "24 hexagons in 4 rows" and len(board["map"]) == 4
    assert len(board["cells"]["red"]) == 3
    assert board["map"][1].startswith("  ") and not board["map"][0].startswith(" ")  # the row is shifted
    for element_id in board["cells"]["red"]:
        c = look.resolve(element_id)["center"]
        assert screen.image.getpixel((c["x"] - screen.x, c["y"] - screen.y)) == RED


def test_looking_again_keeps_ids_and_tells_what_changed(screen) -> None:
    screen.image = _hexes({0, 7})
    first = _see()["boards"][0]["cells"]
    again = _see()
    assert again["boards"][0]["cells"] == first and again["changed"] == ["nothing"]
    screen.image = _hexes({7})
    after = _see()
    gone = first["red"][0]
    assert after["changed"] == [f"{gone}: was red hexagon, now blue hexagon"]


def test_ids_follow_the_window_and_refuse_when_the_thing_changed(screen) -> None:
    screen.image = _hexes({0})
    (red,) = _see()["boards"][0]["cells"]["red"]
    before = look.resolve(red)["center"]
    screen.x += 50
    assert look.resolve(red)["center"] == {"x": before["x"] + 50, "y": before["y"]}
    screen.image = _hexes(set())
    with pytest.raises(ValueError, match="stale_element_id.*looks different"):
        look.resolve(red)
    with pytest.raises(ValueError, match="stale_element_id"):
        look.resolve("v999999")


def test_numbers_on_tiles_are_read(screen) -> None:
    img = Image.new("RGB", (640, 420), (29, 36, 51))
    draw, font = ImageDraw.Draw(img), ImageFont.truetype("C:/Windows/Fonts/seguisb.ttf", 40)
    numbers = [7, 2, 5, 4, 1, 3]
    for i, n in enumerate(numbers):
        x, y = 120 + (i % 3) * 180, 120 + (i // 3) * 160
        draw.ellipse((x - 50, y - 50, x + 50, y + 50), fill=(122, 79, 224))
        draw.text((x, y), str(n), fill="white", font=font, anchor="mm")
    screen.image = img
    (board,) = _see()["boards"]
    assert set(board["cells"]) == {f"purple with {n}" for n in numbers}


def test_equal_tiles_read_equal_even_if_ocr_reads_only_one_of_them(screen, monkeypatch) -> None:
    img = Image.new("RGB", (640, 420), (243, 241, 234))
    draw = ImageDraw.Draw(img)
    for i in range(6):
        x, y = 120 + (i % 3) * 180, 120 + (i // 3) * 160
        draw.rounded_rectangle((x - 60, y - 60, x + 60, y + 60), 12, fill="white", outline=(154, 160, 173), width=2)
        for left in (x - 24, x + 6):
            draw.rectangle((left, y - 24, left + 18, y + 24), fill=(35, 64, 122))
    words = [("11", (96, 96, 49, 49))]
    things = vision.find_things(img, words)
    assert len(things) == 6 and {t.mark for t in things} == {"A"} and {t.text for t in things} == {""}


def test_a_word_made_up_from_a_row_of_tiles_does_not_hide_them() -> None:
    img = Image.new("RGB", (640, 420), (243, 241, 234))
    draw = ImageDraw.Draw(img)
    for i in range(6):
        x, y = 120 + (i % 3) * 180, 120 + (i // 3) * 160
        draw.rectangle((x - 60, y - 60, x + 60, y + 60), fill="white", outline=(154, 160, 173), width=2)
        draw.polygon([(x, y - 24), (x + 24, y + 24), (x - 24, y + 24)], fill=(35, 64, 122))
    things = vision.find_things(img, [("gale", (50, 50, 500, 140))])
    assert len(things) == 6 and {t.text for t in things} == {""}


def test_look_waits_until_the_screen_holds_still(screen, monkeypatch) -> None:
    frames = iter([_hexes({0}), _hexes({0, 1}), _hexes({0, 1, 2})])

    def _grab(**kwargs):
        screen.image = next(frames, screen.image)
        return screen.grab(**kwargs)

    monkeypatch.setattr(look, "grab", _grab)
    seen = _see()
    assert len(seen["boards"][0]["cells"]["red"]) == 3 and "still_changing" not in seen
    flicker = itertools.cycle([_hexes({0}), _hexes({1})])
    monkeypatch.setattr(look, "grab", lambda **k: setattr(screen, "image", next(flicker)) or screen.grab(**k))
    assert "still_changing" in _see()


def test_naming_the_exact_shade_is_not_a_change(screen) -> None:
    def board(odd):
        img = Image.new("RGB", (640, 420), "white")
        for i in range(12):
            x, y = 90 + (i % 4) * 140, 80 + (i // 4) * 120
            ImageDraw.Draw(img).ellipse((x - 40, y - 40, x + 40, y + 40), fill=(95, 168, 245) if i == odd else (47, 127, 224))
        return img

    screen.image = board(None)
    first = _see()
    screen.image = board(9)
    (change,) = _see()["changed"]
    assert change == "v10: changed shade from #2f7fe0 to #5fa8f5, still blue circle"
    assert first["text"] == []  # OCR takes rows of circles for letters


def test_same_symbol_in_two_colours_is_two_kinds(screen) -> None:
    img = Image.new("RGB", (640, 420), (243, 241, 234))
    draw = ImageDraw.Draw(img)
    for i in range(6):
        x, y = 120 + (i % 3) * 180, 120 + (i // 3) * 160
        draw.rectangle((x - 60, y - 60, x + 60, y + 60), fill="white", outline=(154, 160, 173), width=2)
        draw.polygon([(x, y - 24), (x + 24, y + 24), (x - 24, y + 24)], fill=RED if i % 2 else BLUE)
    screen.image = img
    (board,) = _see()["boards"]
    assert sorted(len(ids) for ids in board["cells"].values()) == [3, 3]
    assert any("with red " in k for k in board["cells"]) and any("with blue " in k for k in board["cells"])


def test_a_solid_drawing_is_not_given_the_colour_around_it() -> None:
    img = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(img)
    draw.ellipse((40, 40, 90, 90), fill=BLUE)
    draw.rectangle((120, 40, 170, 90), fill=RED)
    assert vision.color_name(vision._ink(img, (40, 40, 51, 51))) == "blue"
    assert vision.color_name(vision._ink(img, (120, 40, 51, 51))) == "red"


def test_a_symbol_keeps_its_name_on_another_background(screen) -> None:
    def tiles(fill):
        img = Image.new("RGB", (640, 420), (243, 241, 234))
        draw, font = ImageDraw.Draw(img), ImageFont.truetype("C:/Windows/Fonts/seguisb.ttf", 60)
        for i, ch in enumerate("7K4RK7"):
            x, y = 120 + (i % 3) * 180, 120 + (i // 3) * 160
            draw.rectangle((x - 60, y - 60, x + 60, y + 60), fill=fill, outline=(120, 125, 135), width=2)
            draw.text((x, y), ch, fill=(35, 64, 122), font=font, anchor="mm")
        return img

    screen.image = tiles("white")
    before = [k.rsplit(" ", 1)[1] for k in _see()["boards"][0]["cells"]]
    screen.image = tiles((207, 211, 218))
    assert [k.rsplit(" ", 1)[1] for k in _see()["boards"][0]["cells"]] == before == ["7", "K", "4", "R"]


def test_scattered_shapes_are_not_a_board() -> None:
    img = Image.new("RGB", (640, 420), "white")
    draw = ImageDraw.Draw(img)
    for x, y in ((40, 30), (131, 75), (305, 121), (77, 170), (411, 204), (222, 262), (530, 300), (350, 350)):
        draw.ellipse((x, y, x + 40, y + 40), fill=BLUE)
    things = vision.find_things(img)
    assert len(things) == 8 and vision.find_boards(things) == []


def test_the_odd_one_out_is_its_own_group() -> None:
    img = Image.new("RGB", (640, 420), "white")
    draw = ImageDraw.Draw(img)
    for i in range(12):
        x, y = 90 + (i % 4) * 140, 80 + (i // 4) * 120
        shape = draw.rectangle if i == 5 else draw.ellipse
        shape((x - 40, y - 40, x + 40, y + 40), fill=(95, 168, 245) if i == 9 else (47, 127, 224))
    (board,) = vision.find_boards(vision.find_things(img))
    kinds = vision.kinds(board)
    assert len(board) == 12 and len(set(kinds)) == 3
    assert [i for i, k in enumerate(kinds) if kinds.count(k) == 1] == [5, 9]


def test_icons_are_named_and_plain_shapes_are_not() -> None:
    def picture(paint):
        img = Image.new("RGB", (60, 60), (32, 35, 43))
        paint(ImageDraw.Draw(img))
        return vision.icon_name(img)

    def magnifier(d):
        d.ellipse((12, 12, 40, 40), outline="white", width=5)
        d.line((37, 37, 50, 50), fill="white", width=5)

    assert picture(magnifier) == "search"
    assert picture(lambda d: d.polygon([(15, 10), (50, 30), (15, 50)], fill="white")) == "play"
    assert picture(lambda d: d.ellipse((10, 10, 50, 50), fill="white")) == ""
    assert picture(lambda d: d.rectangle((10, 10, 50, 50), fill="white")) == ""
    assert picture(lambda d: None) == ""


def test_things_with_a_name_are_left_to_the_tree(screen, monkeypatch) -> None:
    img = Image.new("RGB", (640, 420), "white")
    ImageDraw.Draw(img).rectangle((100, 100, 220, 140), fill=BLUE)
    ImageDraw.Draw(img).rectangle((300, 100, 420, 140), fill=RED)
    screen.image = img
    assert [t["is"] for t in _see()["things"]] == ["blue rectangle", "red rectangle"]
    monkeypatch.setattr(look, "_named_controls", lambda hwnd: [("Send", (300, 200, 121, 41))])
    assert [t["is"] for t in _see()["things"]] == ["red rectangle"]


def test_clicking_a_seen_thing(screen, monkeypatch) -> None:
    screen.image = _hexes({9})
    (red,) = _see()["boards"][0]["cells"]["red"]
    clicked = []
    monkeypatch.setattr(win32, "focus_window", lambda hwnd: {"focused": True, "uipi_warning": None})
    monkeypatch.setattr(win32, "send_mouse_click", lambda x, y, **k: clicked.append((x, y)))
    assert actions.click(element_id=red)["screen_changed"] is False
    ((x, y),) = clicked
    assert screen.image.getpixel((x - screen.x, y - screen.y)) == RED
    with pytest.raises(ValueError, match="only visible"):
        actions.click(element_id=red, method="uia")
    monkeypatch.setattr(background, "is_enabled", lambda: True)
    for act in (actions.click, lambda element_id: actions.type_text("x", element_id=element_id),
                lambda element_id: actions.scroll(1, element_id=element_id)):
        with pytest.raises((ValueError, RuntimeError), match="background_unavailable"):
            act(element_id=red)
    assert len(clicked) == 1
