"""Fail-fast, Escape-aware action batching and semantic multi-step runner."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from . import annotations as _annotations
from . import capture as _capture
from . import ocr as _ocr
from . import uia as _uia
from . import win32 as _win32
from .overlay import OverlayController

_MAX_STEPS = 50


def _check_interrupt(overlay: OverlayController, cancel_event: threading.Event | None) -> None:
    overlay.check_aborted()
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("cancelled: batch execution cancelled")


def _resolve_roles(step: dict[str, Any]) -> list[str] | None:
    if step.get("roles"):
        return [str(r) for r in step["roles"]]
    if step.get("role"):
        return [str(step["role"])]
    return None


def _has_uia_selector(step: dict[str, Any]) -> bool:
    return any(
        step.get(k) is not None for k in ("query", "role", "roles", "automation_id_prefix")
    )


def _find_uia_element(
    hwnd: int,
    step: dict[str, Any],
    *,
    require_unclipped: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    tree = _uia.get_ui_tree(
        hwnd=hwnd,
        query=step.get("query"),
        roles=_resolve_roles(step),
        automation_id_prefix=step.get("automation_id_prefix"),
        compact=True,
        max_nodes=int(step.get("max_nodes", 80)),
        max_depth=int(step.get("max_depth", 28)),
        timeout_ms=int(step.get("timeout_ms", 4000)),
        cancel_event=cancel_event,
    )
    matches = tree["elements"]
    if require_unclipped:
        matches = [el for el in matches if not el.get("clipped")]
    idx = int(step.get("index", 0))
    if not matches or idx < 0 or idx >= len(matches):
        raise ValueError(
            f"element_not_found: no matching UIA element "
            f"(query={step.get('query')!r}, roles={_resolve_roles(step)!r}, index={idx}, found={len(matches)})"
        )
    return matches[idx]


def _resolve_xy(
    x: int | float,
    y: int | float,
    hwnd: int | None,
    coord_space: str,
) -> tuple[int, int]:
    if coord_space not in ("screen", "window"):
        raise ValueError(f"Invalid coord_space '{coord_space}'; expected 'screen' or 'window'")
    ix, iy = round(x), round(y)
    if coord_space == "window":
        if hwnd is None:
            raise ValueError("hwnd is required when coord_space='window'")
        wr = _win32.get_window_rect(hwnd)
        return wr.x + ix, wr.y + iy
    return ix, iy


def _scroll_with_diagnostics(
    sx: int | None,
    sy: int | None,
    target_hwnd: int | None,
    delta_y: int,
    delta_x: int,
) -> dict[str, Any]:
    if delta_y == 0 and delta_x == 0:
        raise ValueError("At least one of delta_y or delta_x must be non-zero")
    if sx is not None and sy is not None:
        px, py = sx, sy
    else:
        try:
            px, py = _win32.get_cursor_pos()
        except Exception:
            px, py = 0, 0

    element_under_cursor = _uia.element_from_point(px, py)
    diag_region = (
        None
        if target_hwnd is not None
        else {"x": max(0, px - 200), "y": max(0, py - 200), "width": 400, "height": 400}
    )
    before_img = None
    try:
        before_img, _ = _capture.grab_image(
            hwnd=target_hwnd, region=diag_region, coord_space="screen"
        )
    except Exception:
        pass

    _win32.send_mouse_scroll(sx, sy, delta_y=delta_y, delta_x=delta_x)
    changed: bool | None = None
    visual_diff: float | None = None
    if before_img is not None:
        time.sleep(0.08)
        try:
            after_img, _ = _capture.grab_image(
                hwnd=target_hwnd, region=diag_region, coord_space="screen"
            )
            visual_diff = round(_capture.thumbnail_diff(before_img, after_img), 6)
            changed = visual_diff > 0.001
        except Exception:
            pass
    return {
        "action": "scroll",
        "delta_y": delta_y,
        "delta_x": delta_x,
        "element_under_cursor": element_under_cursor,
        "changed": changed,
        "visual_diff": visual_diff,
    }


async def _exec_step(
    step: dict[str, Any],
    current_hwnd: int | None,
    overlay: OverlayController,
    cancel_event: threading.Event | None,
) -> tuple[dict[str, Any], int | None]:
    action = str(step.get("action", "")).strip().lower()
    target_hwnd = int(step["hwnd"]) if step.get("hwnd") is not None else current_hwnd
    coord_space = str(step.get("coord_space", "screen"))

    if action == "focus_window":
        def _do() -> tuple[dict[str, Any], int]:
            hwnd = target_hwnd
            if hwnd is None:
                flt = step.get("filter")
                if not flt:
                    raise ValueError("focus_window step requires hwnd or filter")
                wins = _win32.list_windows(str(flt))
                if not wins:
                    raise ValueError(f"window_not_found: no window matching {flt!r}")
                hwnd = int(wins[0]["hwnd"])
            return _win32.focus_window(hwnd), hwnd

        res, new_hwnd = await asyncio.to_thread(_do)
        return res, new_hwnd

    if action == "wait_for_window":
        flt = str(step.get("filter", ""))
        if not flt:
            raise ValueError("wait_for_window step requires filter")
        timeout_s = max(0.05, int(step.get("timeout_ms", 5000)) / 1000.0)
        do_focus = bool(step.get("focus", True))
        deadline = time.monotonic() + timeout_s
        while True:
            _check_interrupt(overlay, cancel_event)
            wins = await asyncio.to_thread(_win32.list_windows, flt)
            if wins:
                found = wins[0]
                new_hwnd = int(found["hwnd"])
                if do_focus:
                    focus_res = await asyncio.to_thread(_win32.focus_window, new_hwnd)
                    return {"window": found, "focused": focus_res["focused"]}, new_hwnd
                return {"window": found, "focused": found["is_foreground"]}, new_hwnd
            if time.monotonic() >= deadline:
                raise ValueError(f"window_not_found: timed out waiting for window matching {flt!r}")
            await asyncio.to_thread(
                lambda: cancel_event.wait(0.08) if cancel_event else time.sleep(0.08)
            )

    if action == "click":
        method = str(step.get("method", "send_input"))
        button = str(step.get("button", "left"))
        clicks = int(step.get("clicks", 1))
        focus = bool(step.get("focus", True))

        def _do() -> dict[str, Any]:
            eid = step.get("element_id")
            if eid is None and _has_uia_selector(step):
                if target_hwnd is None:
                    raise ValueError("click with UIA selector requires hwnd")
                found = _find_uia_element(target_hwnd, step, cancel_event=cancel_event)
                eid = found["id"]

            if method == "uia":
                if eid is None:
                    raise ValueError("click with method='uia' requires element_id or UIA selector")
                if focus and target_hwnd is not None:
                    _win32.focus_window(target_hwnd)
                return _uia.invoke_element(eid)

            if method != "send_input":
                raise ValueError(f"Unsupported click method '{method}'")

            drag_to_x = step.get("drag_to_x")
            drag_to_y = step.get("drag_to_y")
            if (drag_to_x is None) != (drag_to_y is None):
                raise ValueError("Provide both drag_to_x and drag_to_y, or neither")

            if eid is not None:
                info = _uia.resolve_element(eid, scroll_into_view=True)
                use_hwnd = target_hwnd if target_hwnd is not None else info["hwnd"]
                if focus and use_hwnd is not None:
                    _win32.focus_window(use_hwnd)
                    info = _uia.resolve_element(eid, scroll_into_view=True)
                sx, sy = info["center"]["x"], info["center"]["y"]
                if drag_to_x is not None and drag_to_y is not None:
                    tx, ty = _resolve_xy(drag_to_x, drag_to_y, use_hwnd, coord_space)
                    _win32.send_mouse_drag(sx, sy, tx, ty, button=button)
                    return {"action": "drag", "element_id": eid, "screen_point": {"x": sx, "y": sy}, "drag_end": {"x": tx, "y": ty}}
                _win32.send_mouse_click(sx, sy, button=button, clicks=clicks)
                return {"action": "click", "element_id": eid, "screen_point": {"x": sx, "y": sy}}

            if step.get("x") is None or step.get("y") is None:
                raise ValueError("click step requires element_id, UIA selector, or x/y")
            if focus and target_hwnd is not None:
                _win32.focus_window(target_hwnd)
            sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
            if drag_to_x is not None and drag_to_y is not None:
                tx, ty = _resolve_xy(drag_to_x, drag_to_y, target_hwnd, coord_space)
                _win32.send_mouse_drag(sx, sy, tx, ty, button=button)
                return {"action": "drag", "screen_point": {"x": sx, "y": sy}, "drag_end": {"x": tx, "y": ty}}
            _win32.send_mouse_click(sx, sy, button=button, clicks=clicks)
            return {"action": "click", "screen_point": {"x": sx, "y": sy}}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "click_text":
        text = str(step.get("text", ""))
        if not text:
            raise ValueError("click_text step requires text")
        ocr_data = await _ocr.ocr_target(
            hwnd=target_hwnd,
            region=step.get("region"),
            coord_space=coord_space,
            language=step.get("language"),
        )
        match = _ocr.find_text_in_ocr(
            ocr_data,
            text,
            index=int(step.get("index", 0)),
            fuzzy=bool(step.get("fuzzy", True)),
        )
        button = str(step.get("button", "left"))
        clicks = int(step.get("clicks", 1))
        focus = bool(step.get("focus", True))

        def _do() -> dict[str, Any]:
            if focus and target_hwnd is not None:
                _win32.focus_window(target_hwnd)
            sx, sy = match["center"]["x"], match["center"]["y"]
            _win32.send_mouse_click(sx, sy, button=button, clicks=clicks)
            return {"action": "click_text", "match": match}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "move":
        dwell_ms = int(step.get("dwell_ms", 150))
        focus = bool(step.get("focus", True))
        if step.get("text"):
            ocr_data = await _ocr.ocr_target(
                hwnd=target_hwnd,
                region=step.get("region"),
                coord_space=coord_space,
            )
            match = _ocr.find_text_in_ocr(
                ocr_data,
                str(step["text"]),
                index=int(step.get("index", 0)),
                fuzzy=bool(step.get("fuzzy", True)),
            )
            sx, sy = match["center"]["x"], match["center"]["y"]
            await asyncio.to_thread(
                lambda: (_win32.focus_window(target_hwnd) if focus and target_hwnd else None, _win32.send_mouse_move(sx, sy, dwell_ms=dwell_ms))
            )
            return {"action": "move", "screen_point": {"x": sx, "y": sy}, "match": match}, current_hwnd

        def _do() -> dict[str, Any]:
            eid = step.get("element_id")
            if eid is None and _has_uia_selector(step):
                if target_hwnd is None:
                    raise ValueError("move with UIA selector requires hwnd")
                eid = _find_uia_element(target_hwnd, step, cancel_event=cancel_event)["id"]
            if eid is not None:
                info = _uia.resolve_element(eid, scroll_into_view=True)
                if focus and info["hwnd"]:
                    _win32.focus_window(info["hwnd"])
                sx, sy = info["center"]["x"], info["center"]["y"]
            else:
                if step.get("x") is None or step.get("y") is None:
                    raise ValueError("move step requires text, element_id, UIA selector, or x/y")
                if focus and target_hwnd is not None:
                    _win32.focus_window(target_hwnd)
                sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
            _win32.send_mouse_move(sx, sy, dwell_ms=dwell_ms)
            return {"action": "move", "screen_point": {"x": sx, "y": sy}}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "type_text":
        text = str(step.get("text", ""))
        method = str(step.get("method", "send_input"))
        select_all = bool(step.get("select_all", False))
        press_enter = bool(step.get("press_enter", False))
        focus = bool(step.get("focus", True))

        delay_ms = int(step.get("delay_ms", 8))

        def _do() -> dict[str, Any]:
            eid = step.get("element_id")
            if eid is None and _has_uia_selector(step):
                if target_hwnd is None:
                    raise ValueError("type_text with UIA selector requires hwnd")
                eid = _find_uia_element(target_hwnd, step, cancel_event=cancel_event)["id"]

            if method == "uia_set_value":
                if eid is None:
                    raise ValueError("type_text uia_set_value requires element_id or UIA selector")
                res = _uia.set_element_value(eid, text)
                if press_enter:
                    _win32.focus_window(res["hwnd"])
                    time.sleep(0.03)
                    _win32.send_key_chord("enter")
                return res

            if method not in ("send_input", "paste"):
                raise ValueError(
                    f"Unsupported type_text method '{method}'; expected 'send_input', 'paste', or 'uia_set_value'"
                )

            if eid is not None:
                info = _uia.resolve_element(eid, scroll_into_view=True)
                use_hwnd = target_hwnd if target_hwnd is not None else info["hwnd"]
                if focus and use_hwnd:
                    _win32.focus_window(use_hwnd)
                    info = _uia.resolve_element(eid, scroll_into_view=True)
                _win32.send_mouse_click(info["center"]["x"], info["center"]["y"], button="left", clicks=1)
                time.sleep(0.03)
            elif step.get("x") is not None and step.get("y") is not None:
                if focus and target_hwnd is not None:
                    _win32.focus_window(target_hwnd)
                sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
                _win32.send_mouse_click(sx, sy, button="left", clicks=1)
                time.sleep(0.03)
            elif focus and target_hwnd is not None:
                _win32.focus_window(target_hwnd)
                time.sleep(0.03)

            if select_all:
                _win32.send_key_chord("ctrl+a")
                time.sleep(0.03)
            if method == "paste":
                _win32.paste_text(text)
            else:
                _win32.send_unicode_text(text, delay_ms=delay_ms)
            if press_enter:
                time.sleep(0.04)
                _win32.send_key_chord("enter")
            return {"action": "type_text", "method": method, "length": len(text), "select_all": select_all, "pressed_enter": press_enter}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "press_key":
        key = str(step.get("key", ""))
        repeat = int(step.get("repeat", 1))
        hold_ms = int(step.get("hold_ms", 15))
        focus = bool(step.get("focus", step.get("hwnd") is not None))

        def _do() -> dict[str, Any]:
            if focus and target_hwnd is not None:
                _win32.focus_window(target_hwnd)
                time.sleep(0.02)
            _win32.send_key_chord(key, repeat=repeat, hold_ms=hold_ms)
            return {"action": "press_key", "key": key, "repeat": repeat}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "scroll":
        delta_y = int(step.get("delta_y", 0))
        delta_x = int(step.get("delta_x", 0))
        focus = bool(step.get("focus", True))

        def _do() -> dict[str, Any]:
            sx: int | None = None
            sy: int | None = None
            if step.get("element_id") is not None:
                info = _uia.resolve_element(step["element_id"], scroll_into_view=False)
                sx, sy = info["center"]["x"], info["center"]["y"]
            elif step.get("x") is not None and step.get("y") is not None:
                sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
            elif target_hwnd is not None:
                if focus:
                    _win32.focus_window(target_hwnd)
                sx, sy = _win32.get_window_rect(target_hwnd).center
            if focus and target_hwnd is not None:
                _win32.focus_window(target_hwnd)
            return _scroll_with_diagnostics(sx, sy, target_hwnd, delta_y, delta_x)

        return await asyncio.to_thread(_do), current_hwnd

    if action == "scroll_until":
        max_scrolls = min(20, max(1, int(step.get("max_scrolls", 6))))
        delta_y = int(step.get("delta_y", -5))
        delta_x = int(step.get("delta_x", 0))
        do_click = bool(step.get("click", False))
        target_text = step.get("text")
        noop_streak = 0

        sx: int | None = None
        sy: int | None = None
        if step.get("x") is not None and step.get("y") is not None:
            sx, sy = await asyncio.to_thread(_resolve_xy, step["x"], step["y"], target_hwnd, coord_space)
        elif target_hwnd is not None:
            sx, sy = await asyncio.to_thread(lambda: _win32.get_window_rect(target_hwnd).center)

        for attempt in range(max_scrolls + 1):
            _check_interrupt(overlay, cancel_event)
            try:
                if target_text:
                    ocr_data = await _ocr.ocr_target(hwnd=target_hwnd, region=step.get("region"), coord_space=coord_space)
                    match = _ocr.find_text_in_ocr(
                        ocr_data,
                        str(target_text),
                        index=int(step.get("index", 0)),
                        fuzzy=bool(step.get("fuzzy", True)),
                    )
                    if do_click:
                        await asyncio.to_thread(
                            _win32.send_mouse_click, match["center"]["x"], match["center"]["y"]
                        )
                    return {"action": "scroll_until", "found": True, "scrolls": attempt, "match": match, "clicked": do_click}, current_hwnd
                if target_hwnd is None:
                    raise ValueError("scroll_until with UIA selector requires hwnd")
                found = await asyncio.to_thread(
                    _find_uia_element, target_hwnd, step, require_unclipped=True, cancel_event=cancel_event
                )
                if do_click:
                    info = await asyncio.to_thread(_uia.resolve_element, found["id"], True)
                    await asyncio.to_thread(
                        _win32.send_mouse_click, info["center"]["x"], info["center"]["y"]
                    )
                return {"action": "scroll_until", "found": True, "scrolls": attempt, "element": found, "clicked": do_click}, current_hwnd
            except ValueError:
                pass

            if attempt >= max_scrolls:
                break
            sres = await asyncio.to_thread(_scroll_with_diagnostics, sx, sy, target_hwnd, delta_y, delta_x)
            if sres["changed"] is False:
                noop_streak += 1
                if noop_streak >= 2:
                    raise ValueError("scroll_until stopped: 2 consecutive scrolls produced no visual change")
            else:
                noop_streak = 0

        raise ValueError(f"scroll_until: target not found after {max_scrolls} scrolls")

    if action == "wait_settled":
        res = await asyncio.to_thread(
            _capture.wait_settled,
            hwnd=target_hwnd,
            region=step.get("region"),
            coord_space=coord_space,
            quiet_ms=int(step.get("quiet_ms", 250)),
            timeout_ms=int(step.get("timeout_ms", 5000)),
            poll_ms=int(step.get("poll_ms", 60)),
            cancel_event=cancel_event,
        )
        return res, current_hwnd

    if action == "wait_for_text":
        text = str(step.get("text", ""))
        if not text:
            raise ValueError("wait_for_text step requires text")
        timeout_s = max(0.05, int(step.get("timeout_ms", 5000)) / 1000.0)
        poll_s = max(0.05, int(step.get("poll_ms", 200)) / 1000.0)
        deadline = time.monotonic() + timeout_s
        while True:
            _check_interrupt(overlay, cancel_event)
            ocr_data = await _ocr.ocr_target(hwnd=target_hwnd, region=step.get("region"), coord_space=coord_space)
            try:
                match = _ocr.find_text_in_ocr(
                    ocr_data,
                    text,
                    index=int(step.get("index", 0)),
                    fuzzy=bool(step.get("fuzzy", True)),
                )
                return {"found": True, "match": match}, current_hwnd
            except ValueError:
                if time.monotonic() >= deadline:
                    raise ValueError(f"text_not_found: timed out waiting for {text!r}")
                await asyncio.to_thread(
                    lambda: cancel_event.wait(poll_s) if cancel_event else time.sleep(poll_s)
                )

    if action == "annotate":
        kind = str(step.get("kind", "")).strip().lower()
        if kind == "clear":
            annot_id = step.get("id")
            cleared = (
                overlay.clear_annotations(annot_id=int(annot_id))
                if annot_id is not None
                else overlay.clear_annotations()
            )
            return {"action": "annotate", "cleared": cleared}, current_hwnd
        if kind == "undo":
            return {"action": "annotate", "cleared": overlay.clear_annotations(last_only=True)}, current_hwnd
        if kind not in _annotations.KINDS:
            raise ValueError(
                f"annotate step requires kind one of {list(_annotations.KINDS)} plus 'clear'/'undo'"
            )

        def _do() -> dict[str, Any]:
            rect: dict[str, int] | None = None
            pts: list[dict[str, int]] | None = None
            pad = max(0, int(step.get("padding", 6)))
            bg_raw = step.get("background_color")
            bg = bg_raw if bg_raw else (True if step.get("background", False) else False)

            eid = step.get("element_id")
            if eid is None and _has_uia_selector(step):
                if target_hwnd is None:
                    raise ValueError("annotate with UIA selector requires hwnd")
                eid = _find_uia_element(target_hwnd, step, cancel_event=cancel_event)["id"]

            if eid is not None:
                if kind == "pen":
                    raise ValueError("annotate pen does not accept element_id/UIA selector; pass points")
                info = _uia.resolve_element(eid, scroll_into_view=True)
                er = info["rect"]
                if kind == "text":
                    if step.get("x") is not None and step.get("y") is not None:
                        sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
                        rect = {"x": sx, "y": sy, "width": 0, "height": 0}
                    else:
                        # Raw element rect; make_annotation resolves via anchor (default 'below').
                        rect = {"x": er["x"], "y": er["y"], "width": er["width"], "height": er["height"]}
                else:
                    rect = {
                        "x": er["x"] - pad,
                        "y": er["y"] - pad,
                        "width": er["width"] + 2 * pad,
                        "height": er["height"] + 2 * pad,
                    }
            elif kind == "pen" or (kind == "highlight" and step.get("points") is not None):
                raw_pts = step.get("points")
                if not raw_pts:
                    raise ValueError(f"annotate {kind} step requires points")
                pts = []
                for p in raw_pts:
                    sx, sy = _resolve_xy(p["x"], p["y"], target_hwnd, coord_space)
                    pts.append({"x": sx, "y": sy})
            elif kind == "text":
                if step.get("x") is None or step.get("y") is None:
                    raise ValueError("annotate text step requires x/y or element_id/UIA selector")
                sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
                if step.get("width") is not None and step.get("height") is not None:
                    rect = {"x": sx, "y": sy, "width": round(step["width"]), "height": round(step["height"])}
                else:
                    rect = {"x": sx, "y": sy, "width": 0, "height": 0}
            else:
                if (
                    step.get("x") is None
                    or step.get("y") is None
                    or step.get("width") is None
                    or step.get("height") is None
                ):
                    raise ValueError(
                        f"annotate {kind} step requires element_id/UIA selector or x/y/width/height"
                    )
                sx, sy = _resolve_xy(step["x"], step["y"], target_hwnd, coord_space)
                rect = {"x": sx, "y": sy, "width": round(step["width"]), "height": round(step["height"])}

            annot = _annotations.make_annotation(
                kind,
                rect=rect,
                points=pts,
                text=step.get("text"),
                color=step.get("color"),
                thickness=step.get("thickness"),
                font_size=step.get("font_size"),
                fill=bool(step.get("fill", False)),
                arrow=bool(step.get("arrow", False)),
                anchor=step.get("anchor"),
                background=bg,
                padding=pad,
            )
            stored = overlay.add_annotation(annot)
            result: dict[str, Any] = {"action": "annotate", "annotation": stored, "count": overlay.annotation_count}
            if kind == "text":
                result["label_bbox"] = stored.get("rect")
            return result

        return await asyncio.to_thread(_do), current_hwnd

    if action == "launch":
        target = str(step.get("path") or step.get("app") or "").strip()
        if not target:
            raise ValueError("launch step requires 'path' or 'app'")
        res = await asyncio.to_thread(_win32.launch_app, target, step.get("args"))
        return {"action": "launch", **res}, current_hwnd

    if action == "sleep":
        ms = min(5000, max(0, int(step.get("ms", 100))))
        await asyncio.to_thread(
            lambda: cancel_event.wait(ms / 1000.0) if cancel_event else time.sleep(ms / 1000.0)
        )
        return {"action": "sleep", "ms": ms}, current_hwnd

    raise ValueError(f"Unknown step action: {action!r}")


async def run_steps(
    steps: list[dict[str, Any]],
    overlay: OverlayController,
    hwnd: int | None = None,
    stop_on_error: bool = True,
    observe_after: str = "none",
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a sequence of actions sequentially with fail-fast and Escape abort checks."""
    if not steps or len(steps) > _MAX_STEPS:
        raise ValueError(f"steps must contain between 1 and {_MAX_STEPS} items")
    if observe_after not in ("none", "tree", "ocr"):
        raise ValueError(f"Invalid observe_after '{observe_after}'; expected 'none', 'tree', or 'ocr'")

    current_hwnd = hwnd
    results: list[dict[str, Any]] = []
    completed = 0
    failed_info: dict[str, Any] | None = None

    for idx, step in enumerate(steps):
        _check_interrupt(overlay, cancel_event)
        action = str(step.get("action", ""))
        optional = bool(step.get("optional", False))
        try:
            step_res, current_hwnd = await _exec_step(step, current_hwnd, overlay, cancel_event)
            results.append({"index": idx, "action": action, "ok": True, "result": step_res})
            completed += 1
        except Exception as exc:
            msg = str(exc)
            if "user_aborted" in msg:
                raise
            results.append({"index": idx, "action": action, "ok": False, "optional": optional, "error": msg})
            if optional:
                completed += 1
                continue
            if stop_on_error:
                failed_info = {
                    "ok": False,
                    "completed_steps": completed,
                    "total_steps": len(steps),
                    "failed_step_index": idx,
                    "failed_action": action,
                    "error": msg,
                    "hwnd": current_hwnd,
                    "results": results,
                }
                break

    _check_interrupt(overlay, cancel_event)
    payload: dict[str, Any] = (
        failed_info
        if failed_info is not None
        else {
            "ok": all(r["ok"] or r.get("optional") for r in results),
            "completed_steps": completed,
            "total_steps": len(steps),
            "hwnd": current_hwnd,
            "results": results,
        }
    )

    if observe_after == "tree" and current_hwnd is not None:
        try:
            payload["observation"] = await asyncio.to_thread(
                _uia.get_ui_tree, current_hwnd, compact=True, max_nodes=120, cancel_event=cancel_event
            )
        except Exception as exc:
            payload["observation_error"] = str(exc)
    elif observe_after == "ocr":
        try:
            payload["observation"] = await _ocr.ocr_target(
                hwnd=current_hwnd, compact=True, max_lines=60
            )
        except Exception as exc:
            payload["observation_error"] = str(exc)

    return payload
