"""Tests for fuzzy OCR text lookup and run_steps batch execution (no live desktop input)."""

from __future__ import annotations

import pytest

from wincua.ocr import find_text_in_ocr
from wincua.overlay import OverlayController
from wincua.steps import run_steps
from wincua.win32 import list_windows


def _make_ocr_data() -> dict:
    return {
        "text": "Add Instance\n26.41\n0.20.o\npdate",
        "lines": [
            {
                "text": "Add Instance",
                "rect": {"x": 10, "y": 10, "width": 160, "height": 24},
                "words": [
                    {
                        "text": "Add",
                        "rect": {"x": 10, "y": 10, "width": 50, "height": 24},
                        "screen_rect": {"x": 110, "y": 210, "width": 50, "height": 24},
                    },
                    {
                        "text": "Instance",
                        "rect": {"x": 68, "y": 10, "width": 102, "height": 24},
                        "screen_rect": {"x": 168, "y": 210, "width": 102, "height": 24},
                    },
                ],
            },
            {
                "text": "26.41",
                "rect": {"x": 10, "y": 50, "width": 70, "height": 20},
                "words": [
                    {
                        "text": "26.41",
                        "rect": {"x": 10, "y": 50, "width": 70, "height": 20},
                        "screen_rect": {"x": 110, "y": 250, "width": 70, "height": 20},
                    }
                ],
            },
            {
                "text": "0.20.o",
                "rect": {"x": 10, "y": 80, "width": 80, "height": 20},
                "words": [
                    {
                        "text": "0.20.o",
                        "rect": {"x": 10, "y": 80, "width": 80, "height": 20},
                        "screen_rect": {"x": 110, "y": 280, "width": 80, "height": 20},
                    }
                ],
            },
            {
                "text": "pdate",
                "rect": {"x": 10, "y": 110, "width": 70, "height": 20},
                "words": [
                    {
                        "text": "pdate",
                        "rect": {"x": 10, "y": 110, "width": 70, "height": 20},
                        "screen_rect": {"x": 110, "y": 310, "width": 70, "height": 20},
                    }
                ],
            },
        ],
    }


def test_find_text_in_ocr_exact_multiword_and_fuzzy() -> None:
    data = _make_ocr_data()

    multi = find_text_in_ocr(data, "Add Instance")
    assert multi["match_kind"] == "exact"
    assert multi["screen_rect"] == {"x": 110, "y": 210, "width": 160, "height": 24}
    assert multi["center"] == {"x": 190, "y": 222}

    v1 = find_text_in_ocr(data, "26.4.1", fuzzy=True)
    assert v1["text"] == "26.41"
    assert v1["match_kind"] in ("normalized", "fuzzy")

    v2 = find_text_in_ocr(data, "0.20.0", fuzzy=True)
    assert v2["text"] == "0.20.o"
    assert v2["match_kind"] == "fuzzy"

    upd = find_text_in_ocr(data, "Update", fuzzy=True)
    assert upd["text"] == "pdate"
    assert upd["match_kind"] == "fuzzy"

    with pytest.raises(ValueError, match="text_not_found"):
        find_text_in_ocr(data, "CompletelyAbsentLabel")


@pytest.mark.asyncio
async def test_run_steps_non_invasive_batch_and_observe() -> None:
    wins = [w for w in list_windows() if not w["is_minimized"] and w["rect"]["width"] > 100]
    assert wins
    target_title = wins[0]["title"][:12]
    ctrl = OverlayController(enabled=False, esc_abort=False)
    try:
        res = await run_steps(
            steps=[
                {"action": "wait_for_window", "filter": target_title, "focus": False, "timeout_ms": 1500},
                {"action": "sleep", "ms": 20},
                {"action": "wait_settled", "quiet_ms": 60, "timeout_ms": 400},
                {
                    "action": "click_text",
                    "text": "__definitely_not_on_screen_999__",
                    "fuzzy": False,
                    "optional": True,
                },
            ],
            overlay=ctrl,
            observe_after="tree",
        )
        assert res["ok"] is True
        assert res["completed_steps"] == 4
        assert res["results"][3]["ok"] is False and res["results"][3]["optional"] is True
        assert "observation" in res and isinstance(res["observation"]["elements"], list)
    finally:
        ctrl.close()


@pytest.mark.asyncio
async def test_run_steps_fail_fast_and_abort() -> None:
    ctrl = OverlayController(enabled=False, esc_abort=False, abort_reset_s=2.0)
    try:
        fail_res = await run_steps(
            steps=[
                {"action": "sleep", "ms": 10},
                {"action": "unknown_action_xyz"},
                {"action": "sleep", "ms": 10},
            ],
            overlay=ctrl,
            stop_on_error=True,
        )
        assert fail_res["ok"] is False
        assert fail_res["failed_step_index"] == 1
        assert fail_res["completed_steps"] == 1

        ctrl.trigger_abort()
        with pytest.raises(RuntimeError, match="user_aborted"):
            await run_steps(steps=[{"action": "sleep", "ms": 10}], overlay=ctrl)
    finally:
        ctrl.close()


@pytest.mark.asyncio
async def test_run_steps_drag_validation_and_edit_focus_order() -> None:
    from wincua.uia import _ROLE_PATTERN_ORDER

    assert _ROLE_PATTERN_ORDER["Edit"] == ("focus",)
    assert _ROLE_PATTERN_ORDER["Document"] == ("focus",)

    ctrl = OverlayController(enabled=False, esc_abort=False)
    try:
        res = await run_steps(
            steps=[{"action": "click", "x": 100, "y": 100, "drag_to_x": 200}],
            overlay=ctrl,
        )
        assert res["ok"] is False
        assert "drag_to_x and drag_to_y" in res["error"]
    finally:
        ctrl.close()
