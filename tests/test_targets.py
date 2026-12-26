"""Finding elements by name, stable ids, action results, and annotations tied to a window.

The live tests use small private windows that never take focus.
"""

from __future__ import annotations

import ctypes
import time

import pytest
from test_background import (  # noqa: F401
    BS_AUTOCHECKBOX,
    WS_CHILD_VISIBLE,
    WS_POPUP_VISIBLE,
    _create,
    _form,
    _u32,
    background_on,
    make_window,
)

from wincua import actions, ocr, uia, win32
from wincua.overlay import OverlayController


def _wait_until(check, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def _twins() -> int:
    top = _create("STATIC", "wincua-twins", WS_POPUP_VISIBLE, 240, 240, 320, 200)
    _create("BUTTON", "Save", WS_CHILD_VISIBLE, 10, 10, 120, 30, top)
    _create("BUTTON", "Save", WS_CHILD_VISIBLE, 150, 10, 120, 30, top)
    _create("BUTTON", "Save as", WS_CHILD_VISIBLE, 10, 60, 120, 30, top)
    _create("BUTTON", "Mute", WS_CHILD_VISIBLE | BS_AUTOCHECKBOX, 10, 110, 120, 30, top)
    return top


@pytest.fixture
def overlay():
    ctrl = OverlayController(enabled=False, esc_abort=False)
    yield ctrl
    ctrl.close()


# --- Finding elements ---


def test_ids_survive_reading_again_and_go_stale_with_the_element(make_window) -> None:  # noqa: F811
    hwnd = make_window(_twins)
    first = {e["id"]: e["name"] for e in uia.get_ui_tree(hwnd, compact=True)["elements"]}
    again = {e["id"]: e["name"] for e in uia.get_ui_tree(hwnd, compact=True)["elements"]}
    assert first == again and len(first) >= 4
    button = next(eid for eid, name in first.items() if name == "Save as")
    assert uia.resolve_element(button)["name"] == "Save as"

    child = _u32.FindWindowExW(hwnd, None, "BUTTON", "Save as")
    _u32.PostMessageW(child, 0x0010, 0, 0)  # WM_CLOSE
    assert _wait_until(lambda: not _u32.IsWindow(child))
    with pytest.raises(ValueError, match="stale_element_id"):
        uia.resolve_element(button)


def test_exact_name_wins_and_equal_matches_are_not_guessed(make_window) -> None:  # noqa: F811
    hwnd = make_window(_twins)
    assert uia.find_element(hwnd, "save as")["name"] == "Save as"
    with pytest.raises(ValueError, match="ambiguous_element: 2 elements") as err:
        uia.find_element(hwnd, "Save")
    left, right = uia.find_element(hwnd, "Save", index=0), uia.find_element(hwnd, "Save", index=1)
    assert left["at"][0] < right["at"][0]
    # The ids in the message can be used straight away.
    assert left["id"] in str(err.value) and right["id"] in str(err.value)
    assert uia.resolve_element(right["id"])["center"]["x"] == right["at"][0]


def test_not_found_names_the_closest(make_window) -> None:  # noqa: F811
    hwnd = make_window(_twins)
    with pytest.raises(ValueError, match="element_not_found.*Closest:.*'Save as'"):
        uia.find_element(hwnd, "Sav as")
    with pytest.raises(ValueError, match="only 1 matched"):
        uia.find_element(hwnd, "Mute", index=3)


def test_text_only_visible_as_pixels_is_found(monkeypatch) -> None:
    def _none(*args, **kwargs):
        raise ValueError("element_not_found: nothing")

    async def _read(**kwargs):
        def word(text, x):
            rect = {"x": x, "y": 40, "width": 60, "height": 20}
            return {"text": text, "rect": rect, "words": [{"text": text, "rect": rect, "screen_rect": rect}]}

        return {"lines": [word("Play", 100), word("Quit", 300), word("Quit", 500)]}

    monkeypatch.setattr(uia, "find_element", _none)
    monkeypatch.setattr(ocr, "ocr_target", _read)
    assert actions.find_target(5, "Play") == (None, {"x": 100, "y": 40, "width": 60, "height": 20})
    with pytest.raises(ValueError, match="ambiguous_text"):
        actions.find_target(5, "Quit")
    assert actions.find_target(5, "Quit", index=1)[1]["x"] == 500
    with pytest.raises(ValueError, match="element_not_found"):
        actions.find_target(5, "Pla")  # never a guess
    with pytest.raises(ValueError, match="element_not_found"):
        actions.find_target(5, "Play", role="Button")
    with pytest.raises(ValueError, match="hwnd is required"):
        actions.find_target(None, "Play")


# --- Acting ---


def test_checked_sets_instead_of_toggling(make_window, background_on) -> None:  # noqa: F811
    hwnd = make_window(_twins)
    assert actions.click(query="Mute", hwnd=hwnd, checked=True)["is_checked"] is True
    again = actions.click(query="Mute", hwnd=hwnd, checked=True)
    assert again["clicked"] is False and again["is_checked"] is True
    assert actions.click(query="Mute", hwnd=hwnd, checked=False)["is_checked"] is False
    with pytest.raises(ValueError, match="not_checkable"):
        actions.click(query="Save as", hwnd=hwnd, checked=True)


def test_action_result_tells_when_another_window_took_over(monkeypatch) -> None:
    fronts = iter([1, 1, 1, 9])
    last = [1]

    def _front():
        last[0] = next(fronts, last[0])
        return {"hwnd": last[0], "title": f"window {last[0]}"}

    monkeypatch.setattr(win32, "front_window", _front)
    res = actions.with_effect(lambda: {"hwnd": 1, "drag_end": None})
    assert res == {"hwnd": 1, "now_in_front": {"hwnd": 9, "title": "window 9"}}

    # Something else being in front all along is not news.
    monkeypatch.setattr(win32, "front_window", lambda: {"hwnd": 9, "title": "other"})
    monkeypatch.setattr(win32.user32, "IsWindow", lambda hwnd: 1)
    assert "now_in_front" not in actions.with_effect(lambda: {"hwnd": 1})


# --- Annotating ---


def test_annotate_by_name_update_and_all_or_nothing(make_window, overlay) -> None:  # noqa: F811
    hwnd = make_window(_twins)
    mark = actions.annotate(overlay, query="Save as", hwnd=hwnd, text="Here")
    rect = uia.resolve_element(uia.find_element(hwnd, "Save as")["id"])["rect"]
    assert mark["rect"]["x"] <= rect["x"] and mark["rect"]["width"] >= rect["width"]

    changed = actions.annotate(overlay, "update", id=mark["id"], text="Use this one instead")
    assert changed["id"] == mark["id"] and changed["rect"] == mark["rect"]
    assert changed["label_rect"]["width"] > mark["label_rect"]["width"]
    moved = actions.annotate(overlay, "update", id=mark["id"], query="Mute", hwnd=hwnd)
    assert moved["rect"]["y"] > mark["rect"]["y"] and moved["text"] == "Use this one instead"
    assert len(actions.annotate(overlay, "list")["annotations"]) == 1

    with pytest.raises(ValueError, match="element_not_found"):
        actions.annotate(overlay, items=[{"query": "Save as"}, {"query": "Nope"}], hwnd=hwnd)
    assert overlay.annotation_count == 1
    drawn = actions.annotate(
        overlay, items=[{"query": "Save as", "number": 1}, {"query": "Mute", "number": 2, "kind": "circle"}], hwnd=hwnd
    )
    assert [a["kind"] for a in drawn["annotations"]] == ["box", "circle"]

    with pytest.raises(ValueError, match="Unknown annotation id"):
        actions.annotate(overlay, "update", id=99, text="x")
    with pytest.raises(ValueError, match="Unknown annotate option"):
        actions.annotate(overlay, background=True, x=1, y=1)
    with pytest.raises(ValueError, match="Say what to mark"):
        actions.annotate(overlay)


def test_labels_keep_off_the_other_items_in_the_same_call(overlay) -> None:
    fields = [{"x": 300, "y": 200 + i * 56, "width": 260, "height": 40, "text": f"Step {i}"} for i in range(4)]
    marks = actions.annotate(overlay, items=fields)["annotations"]
    for mark in marks:
        label = mark["label_rect"]
        for field in fields:
            apart = (
                label["x"] >= field["x"] + field["width"] or label["x"] + label["width"] <= field["x"]
                or label["y"] >= field["y"] + field["height"] or label["y"] + label["height"] <= field["y"]
            )
            assert apart, (mark["text"], label, field)


def test_marks_follow_their_window_and_leave_with_it(make_window, overlay) -> None:  # noqa: F811
    hwnd = make_window(_twins)
    before = actions.annotate(overlay, query="Save as", hwnd=hwnd, text="Here")

    def current():
        return actions.annotate(overlay, "list")["annotations"]

    _u32.SetWindowPos(hwnd, None, 340, 290, 0, 0, 0x0001 | 0x0004 | 0x0010)
    assert _wait_until(lambda: current()[0]["rect"]["x"] == before["rect"]["x"] + 100)
    after = current()[0]
    assert after["rect"]["y"] == before["rect"]["y"] + 50
    assert after["label_rect"]["x"] == before["label_rect"]["x"] + 100

    cover = make_window(lambda: _create("STATIC", "", WS_POPUP_VISIBLE | 0x4, 320, 270, 400, 300))
    assert _wait_until(lambda: current()[0].get("visible") is False)
    assert overlay.label_rects() == []
    _u32.ShowWindow(cover, 0)
    assert _wait_until(lambda: "visible" not in current()[0])
    assert overlay.label_rects() == [after["label_rect"]]

    ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    assert _wait_until(lambda: overlay.annotation_count == 0)
    assert _wait_until(lambda: not overlay.annotations_visible)


def test_own_labels_are_left_out_of_ocr(monkeypatch) -> None:
    def line(text, x):
        return {"text": text, "screen_rect": {"x": x, "y": 10, "width": 40, "height": 12}}

    data = {"text": "Save Click here", "lines": [line("Save", 0), line("Click here", 200)]}
    monkeypatch.setattr(ocr, "_own_labels", lambda: [{"x": 190, "y": 0, "width": 80, "height": 40}])
    kept = ocr._without_own_labels(data)
    assert [ln["text"] for ln in kept["lines"]] == ["Save"] and kept["text"] == "Save"
