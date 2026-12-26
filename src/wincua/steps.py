"""Fail-fast, Escape-aware action batching and semantic multi-step runner."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from . import actions as _actions
from . import background as _background
from . import capture as _capture
from . import ocr as _ocr
from . import uia as _uia
from . import win32 as _win32
from .overlay import OverlayController
from .wake import client as _wake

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


_INT_PARAMS = {"index", "clicks", "repeat", "hold_ms", "delay_ms", "dwell_ms", "delta_x", "delta_y"}


def _selector(step: dict[str, Any]) -> dict[str, Any]:
    """The part of a step that says which element it is about."""
    args = _step_args(step, "element_id", "query", "automation_id_prefix", "index")
    roles = _resolve_roles(step)
    return {**args, "role": roles} if roles else args


def _step_args(step: dict[str, Any], *names: str) -> dict[str, Any]:
    """Pick the given parameters from a step, leaving absent or null ones to their defaults.

    Steps are free-form JSON, so counts may arrive as strings.
    """
    return {
        name: int(step[name]) if name in _INT_PARAMS else step[name]
        for name in names
        if step.get(name) is not None
    }


def _brief(result: dict[str, Any]) -> dict[str, Any]:
    """Shrink a tool result for batch output: drop nulls and reduce the element to its id."""
    out = {k: v for k, v in result.items() if v is not None}
    element = out.pop("element", None)
    if element is not None:
        out["element_id"] = element["id"]
    return out


def _focus_before_ocr(hwnd: int) -> None:
    """OCR reads visible pixels, so the window has to be in front and repainted first."""
    _win32.focus_for_keyboard(hwnd)
    time.sleep(0.05)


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
            flt = step.get("filter")
            if flt and step.get("hwnd") is None:
                wins = _win32.list_windows(str(flt))
                if not wins:
                    raise ValueError(f"window_not_found: no window matching {flt!r}")
                hwnd = int(wins[0]["hwnd"])
            if hwnd is None:
                raise ValueError("focus_window step requires hwnd or filter")
            if _background.is_enabled():
                return _background.prepare_window(hwnd), hwnd
            return _win32.focus_for_keyboard(hwnd), hwnd

        res, new_hwnd = await asyncio.to_thread(_do)
        return res, new_hwnd

    if action == "wait_for_window":
        flt = str(step.get("filter", ""))
        if not flt:
            raise ValueError("wait_for_window step requires filter")
        timeout_s = max(0.05, int(step.get("timeout_ms", 5000)) / 1000.0)
        do_focus = bool(step.get("focus", True)) and not _background.is_enabled()
        deadline = time.monotonic() + timeout_s
        if _wake.is_listening():
            label = _wake.sanitize_text(flt, max_len=36)
            _wake.emit_action(f'Wait for "{label}"' if label else "Wait for window")
            _wake.present("wait", on=True)
        try:
            while True:
                _check_interrupt(overlay, cancel_event)
                wins = await asyncio.to_thread(_win32.list_windows, flt)
                if wins:
                    found = wins[0]
                    new_hwnd = int(found["hwnd"])
                    if do_focus:
                        focus_res = await asyncio.to_thread(_win32.focus_for_keyboard, new_hwnd)
                        return {"window": found, "focused": focus_res["focused"]}, new_hwnd
                    return {"window": found, "focused": found["is_foreground"]}, new_hwnd
                if time.monotonic() >= deadline:
                    raise ValueError(f"window_not_found: timed out waiting for window matching {flt!r}")
                await asyncio.to_thread(
                    lambda: cancel_event.wait(0.08) if cancel_event else time.sleep(0.08)
                )
        finally:
            _wake.present("wait", on=False)

    if action == "click":
        def _do() -> dict[str, Any]:
            return _brief(
                _actions.click(
                    hwnd=target_hwnd,
                    **_selector(step),
                    **_step_args(
                        step, "x", "y", "coord_space", "button", "clicks",
                        "drag_to_x", "drag_to_y", "focus", "method", "checked",
                    ),
                )
            )

        return await asyncio.to_thread(_do), current_hwnd

    if action == "click_text" or (action == "move" and step.get("text")):
        text = str(step.get("text") or "")
        if not text:
            raise ValueError("click_text step requires text")
        if _background.is_enabled():
            raise _background.unavailable(
                f"The {action} step", "Use a click step with query/role to find the element instead."
            )
        focus = bool(step.get("focus", True))
        if focus and target_hwnd is not None:
            await asyncio.to_thread(_focus_before_ocr, target_hwnd)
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
        # The match is already in screen pixels, whatever coord_space the region used.
        target = {**match["center"], "hwnd": target_hwnd, "focus": focus}
        if action == "move":
            await asyncio.to_thread(_actions.move, **target, **_step_args(step, "dwell_ms"))
            return {"action": "move", "screen_point": match["center"], "match": match}, current_hwnd
        await asyncio.to_thread(
            _actions.click, **target, target_text=match.get("text"), **_step_args(step, "button", "clicks")
        )
        return {"action": "click_text", "match": match}, current_hwnd

    if action == "move":
        def _do() -> dict[str, Any]:
            return _brief(
                _actions.move(
                    hwnd=target_hwnd,
                    **_selector(step),
                    **_step_args(step, "x", "y", "coord_space", "focus", "dwell_ms"),
                )
            )

        return await asyncio.to_thread(_do), current_hwnd

    if action == "type_text":
        def _do() -> dict[str, Any]:
            res = _actions.type_text(
                str(step.get("text", "")),
                hwnd=target_hwnd,
                **_selector(step),
                **_step_args(
                    step, "x", "y", "coord_space", "select_all", "press_enter",
                    "delay_ms", "method", "focus",
                ),
            )
            return {"action": "type_text", **_brief(res)}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "press_key":
        # Keys go to whatever is focused unless the step names a window or asks for focus.
        focus = bool(step.get("focus", step.get("hwnd") is not None))

        def _do() -> dict[str, Any]:
            res = _actions.press_key(
                str(step.get("key", "")),
                hwnd=target_hwnd if focus else None,
                **_step_args(step, "repeat", "hold_ms"),
            )
            return {"action": "press_key", **_brief(res)}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "scroll":
        def _do() -> dict[str, Any]:
            return _brief(
                _actions.scroll(
                    hwnd=target_hwnd,
                    **_selector(step),
                    **_step_args(step, "delta_y", "delta_x", "x", "y", "coord_space", "focus"),
                )
            )

        return await asyncio.to_thread(_do), current_hwnd

    if action == "scroll_until":
        max_scrolls = min(20, max(1, int(step.get("max_scrolls", 6))))
        delta_y = int(step.get("delta_y", -5))
        delta_x = int(step.get("delta_x", 0))
        do_click = bool(step.get("click", False))
        target_text = step.get("text")
        background = _background.is_enabled()
        focus = bool(step.get("focus", True)) and not background
        noop_streak = 0
        if delta_y == 0 and delta_x == 0:
            raise ValueError("At least one of delta_y or delta_x must be non-zero")
        if focus and target_hwnd is not None:
            await asyncio.to_thread(_focus_before_ocr, target_hwnd)

        sx: int | None = None
        sy: int | None = None
        if step.get("x") is not None and step.get("y") is not None:
            sx, sy = await asyncio.to_thread(_actions.to_screen, step["x"], step["y"], target_hwnd, coord_space)
        elif target_hwnd is not None:
            sx, sy = await asyncio.to_thread(lambda: _win32.get_window_rect(target_hwnd).center)

        for attempt in range(max_scrolls + 1):
            _check_interrupt(overlay, cancel_event)
            try:
                if target_text:
                    with _wake.quiet(attempt > 0):
                        ocr_data = await _ocr.ocr_target(hwnd=target_hwnd, region=step.get("region"), coord_space=coord_space)
                    match = _ocr.find_text_in_ocr(
                        ocr_data,
                        str(target_text),
                        index=int(step.get("index", 0)),
                        fuzzy=bool(step.get("fuzzy", True)),
                    )
                    if do_click:
                        await asyncio.to_thread(
                            _actions.click, **match["center"], hwnd=target_hwnd, focus=focus
                        )
                    return {"action": "scroll_until", "found": True, "scrolls": attempt, "match": match, "clicked": do_click}, current_hwnd
                if target_hwnd is None:
                    raise ValueError("scroll_until with UIA selector requires hwnd")
                found = await asyncio.to_thread(
                    _uia.find_element, target_hwnd, step.get("query"), roles=_resolve_roles(step),
                    automation_id_prefix=step.get("automation_id_prefix"), index=int(step.get("index", 0)),
                    unclipped=True, cancel_event=cancel_event,
                )
                if do_click:
                    await asyncio.to_thread(
                        _actions.click, element_id=found["id"], hwnd=target_hwnd, focus=focus
                    )
                return {"action": "scroll_until", "found": True, "scrolls": attempt, "element": found, "clicked": do_click}, current_hwnd
            except ValueError:
                pass

            if attempt >= max_scrolls:
                break
            if background:
                sres = await asyncio.to_thread(
                    _actions.scroll, delta_y=delta_y, delta_x=delta_x, hwnd=target_hwnd
                )
            else:
                sres = await asyncio.to_thread(_actions.scroll_at, sx, sy, target_hwnd, delta_y, delta_x)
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
        if _wake.is_listening():
            label = _wake.sanitize_text(text, max_len=36)
            _wake.emit_action(f'Wait for "{label}"' if label else "Wait for text")
            _wake.present("wait", on=True)
        try:
            while True:
                _check_interrupt(overlay, cancel_event)
                with _wake.quiet():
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
        finally:
            _wake.present("wait", on=False)

    if action == "annotate":
        def _do() -> dict[str, Any]:
            res = _actions.annotate(
                overlay,
                str(step.get("kind", "box")),
                hwnd=target_hwnd,
                **_selector(step),
                **_step_args(
                    step, "items", "id", "x", "y", "width", "height", "points", "text", "coord_space",
                    "color", "number", "side", "thickness", "font_size",
                ),
            )
            return {"action": "annotate", **res}

        return await asyncio.to_thread(_do), current_hwnd

    if action == "launch":
        target = str(step.get("path") or step.get("app") or "").strip()
        if not target:
            raise ValueError("launch step requires 'path' or 'app'")
        res = await asyncio.to_thread(_actions.launch, target, step.get("args"))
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
    tell_user: str | None = None,
) -> dict[str, Any]:
    """Execute a sequence of actions sequentially with fail-fast and Escape abort checks."""
    if not steps or len(steps) > _MAX_STEPS:
        raise ValueError(f"steps must contain between 1 and {_MAX_STEPS} items")
    if observe_after not in ("none", "tree", "ocr"):
        raise ValueError(f"Invalid observe_after '{observe_after}'; expected 'none', 'tree', or 'ocr'")

    if tell_user is not None:
        _wake.present("say", text=_wake.sanitize_text(tell_user))

    current_hwnd = hwnd
    results: list[dict[str, Any]] = []
    completed = 0
    failed_info: dict[str, Any] | None = None
    total = len(steps)

    try:
        for idx, step in enumerate(steps):
            _check_interrupt(overlay, cancel_event)
            action = str(step.get("action", ""))
            optional = bool(step.get("optional", False))
            with _wake.step_progress(idx + 1, total):
                if _wake.is_listening():
                    label = _wake.sanitize_text(action.replace("_", " ").capitalize(), max_len=36) or "Step"
                    _wake.emit_action(label, step=idx + 1, steps=total)
                try:
                    with _win32.cancel_scope(cancel_event):
                        step_res, current_hwnd = await _exec_step(
                            step, current_hwnd, overlay, cancel_event
                        )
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
                            "total_steps": total,
                            "failed_step_index": idx,
                            "failed_action": action,
                            "error": msg,
                            "hwnd": current_hwnd,
                            "results": results,
                        }
                        break
    finally:
        if _wake.is_listening():
            _wake.present("action", text=None, step=None, steps=None)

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
    front = _win32.front_window()
    if front is not None and front["hwnd"] != current_hwnd and not _background.is_enabled():
        payload["now_in_front"] = front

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
