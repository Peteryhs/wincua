"""Click, move, scroll, type, and annotate, shared by the MCP tools and run_steps."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from . import annotations as _annotations
from . import background as _background
from . import capture as _capture
from . import look as _look
from . import ocr as _ocr
from . import uia as _uia
from . import win32 as _win32
from .overlay import OverlayController
from .wake import client as _wake
from .wake.motion import travel_ms as _travel_ms

Number = int | float


def _find_text(hwnd: int, text: str, index: int | None) -> dict[str, int] | None:
    """Screen rect of text that exactly matches, read from the window's pixels."""
    with _wake.quiet():
        data = asyncio.run(_ocr.ocr_target(hwnd=hwnd))
    hits: list[dict[str, Any]] = []
    try:
        for i in range(max(2, (index or 0) + 1)):
            hit = _ocr.find_text_in_ocr(data, text, index=i, fuzzy=False)
            if hit["match_kind"] != "exact":
                break
            hits.append(hit)
    except ValueError:
        pass
    if index is None and len(hits) > 1:
        spots = " and ".join(str(list(h["center"].values())) for h in hits)
        raise ValueError(f"ambiguous_text: {text!r} is on screen more than once, at {spots}; pass index or x/y")
    return hits[index or 0]["screen_rect"] if len(hits) > (index or 0) else None


def find_target(
    hwnd: int | None,
    query: str | None,
    role: str | list[str] | None = None,
    automation_id_prefix: str | None = None,
    index: int | None = None,
) -> tuple[str | None, dict[str, int] | None]:
    """Turn a selector into an element id, or into a screen rect if only OCR can see it."""
    roles = [role] if isinstance(role, str) else role
    if not (query or roles or automation_id_prefix):
        return None, None
    if hwnd is None:
        raise ValueError("hwnd is required with query or role, to know which window to look in")
    try:
        found = _uia.find_element(
            hwnd, query, roles=roles, automation_id_prefix=automation_id_prefix, index=index,
            cancel_event=_win32.current_cancel_event(),
        )
        return found["id"], None
    except ValueError as exc:
        only_text = query and not roles and not automation_id_prefix and not _background.is_enabled()
        if not only_text or not str(exc).startswith("element_not_found"):
            raise
        try:
            rect = _find_text(hwnd, str(query), index)
        except RuntimeError:
            rect = None
        except ValueError as text_exc:
            if str(text_exc).startswith("ambiguous_text"):
                raise
            rect = None
        if rect is None:
            raise
        return None, rect


def _resolve_element(element_id: str, scroll_into_view: bool) -> dict[str, Any]:
    if _look.is_visual_id(element_id):
        return _look.resolve(element_id)
    return _uia.resolve_element(element_id, scroll_into_view=scroll_into_view)


def _middle(rect: dict[str, int]) -> tuple[int, int]:
    return rect["x"] + rect["width"] // 2, rect["y"] + rect["height"] // 2


def with_effect(fn: Callable[..., dict[str, Any]], /, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run an action and add what it led to: another window in front, or the element's new state."""
    before = _win32.front_window()
    result = {k: v for k, v in fn(*args, **kwargs).items() if v is not None}
    if _background.is_enabled():
        return result
    home = result.get("hwnd") or (before["hwnd"] if before else None)
    deadline = time.monotonic() + 0.05
    while True:
        front = _win32.front_window()
        is_new = front != before or not _win32.user32.IsWindow(home or 0)
        if front is not None and front["hwnd"] != home and is_new:
            result["now_in_front"] = front
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    element = result.get("element") or {}
    element_id = element.get("id") or result.get("id")
    if element_id and ("is_checked" in element or "is_selected" in element or "is_checked" in result or "is_selected" in result):
        state = _uia.element_state(element_id)
        if element:
            element.update(state)
        else:
            result.update(state)
    return result


def _rect_list(info: dict[str, Any] | None) -> list[float] | None:
    return _wake.rect_to_list(info.get("rect")) if isinstance(info, dict) else None


def _target_size(rect: list[float] | None) -> float:
    if not rect:
        return 32.0
    return max(8.0, min(rect[2], rect[3]))


def _label_with_app(prefix: str, hwnd: int | None) -> str:
    app = _wake.friendly_app_name(hwnd)
    return f"{prefix} in {app}" if app else prefix


def _quote_name(name: str | None, max_len: int = 36) -> str:
    clean = _wake.sanitize_text(name, max_len=max_len)
    return f'"{clean}"' if clean else ""


def _target_name(info: dict[str, Any] | None) -> str:
    """Quoted name of an element. Never info["name"], which can be the text inside a field."""
    element_id = info.get("id") if isinstance(info, dict) else None
    return _quote_name(_uia.element_label(element_id)) if element_id else ""


def _wait_travel(ms: int) -> None:
    """Wait for Wake's cursor to arrive; Escape cancels immediately via cancel_scope."""
    if ms <= 0:
        return
    event = _win32.current_cancel_event()
    if event is not None:
        event.wait(ms / 1000.0)
        _win32.raise_if_cancelled()
    else:
        time.sleep(ms / 1000.0)


def _send_intent(
    kind: str,
    sx: int,
    sy: int,
    info: dict[str, Any] | None,
) -> int:
    rect = _rect_list(info)
    if not _wake.is_listening():
        return 0
    ms = 0
    if _wake.should_pace():
        try:
            cx, cy = _win32.get_cursor_pos()
            dist = ((sx - cx) ** 2 + (sy - cy) ** 2) ** 0.5
        except Exception:
            dist = 0.0
        ms = _travel_ms(dist, _target_size(rect), _win32.monitor_scale(sx, sy))
    _wake.present("intent", kind=kind, x=sx, y=sy, rect=rect, travel_ms=ms)
    return ms


def _revalidate_target(
    x: Number | None,
    y: Number | None,
    hwnd: int | None,
    element_id: str | None,
    coord_space: str,
    focus: bool,
    target_hwnd: int | None,
    focused: bool,
) -> tuple[int, int, int | None, dict[str, Any] | None]:
    """Re-check target validity after the travel wait, right before sending input."""
    sx, sy, target_hwnd, info, _ = resolve_target_point(
        x, y, target_hwnd if target_hwnd is not None else hwnd, element_id, coord_space=coord_space
    )
    if focus and target_hwnd is not None and not focused:
        _win32.require_point_in_window(target_hwnd, sx, sy)
    elif focus and target_hwnd is not None:
        _win32.require_foreground(target_hwnd, allow_owned=True)
    return sx, sy, target_hwnd, info


def _prepare_mouse_action(
    kind: str,
    x: Number | None,
    y: Number | None,
    hwnd: int | None,
    element_id: str | None,
    coord_space: str,
    focus: bool,
    *,
    action_label: str | None = None,
) -> tuple[int, int, int | None, dict[str, Any] | None, str, str | None]:
    """Aim, tell Wake where we are going, wait for arrival, then re-verify the target."""
    sx, sy, target_hwnd, info, space, warning, focused = _aim_with_focus(
        x, y, hwnd, element_id, coord_space, focus
    )
    if action_label is not None:
        _wake.emit_action(action_label)
    elif _wake.is_listening():
        verb = {"click": "Click", "drag": "Drag", "move": "Move to", "scroll": "Scroll", "type": "Click"}.get(kind, "Click")
        target = _target_name(info)
        base = f"{verb} {target}" if target else verb
        _wake.emit_action(_label_with_app(base, target_hwnd))
    travel = _send_intent(kind, sx, sy, info)
    if travel > 0:
        _wait_travel(travel)
        sx, sy, target_hwnd, info = _revalidate_target(
            x, y, hwnd, element_id, coord_space, focus, target_hwnd, focused
        )
    return sx, sy, target_hwnd, info, space, warning


def _tell(headline: str | None) -> None:
    if headline is not None:
        _wake.present("say", text=_wake.sanitize_text(headline))


def _bg_watch(hwnd: int | None) -> None:
    if hwnd is not None and _wake.is_listening():
        _wake.present("watch", hwnd=int(hwnd))


def to_screen(x: Number, y: Number, hwnd: int | None, coord_space: str) -> tuple[int, int]:
    """Round (x, y) and convert it from coord_space to physical screen pixels."""
    if coord_space not in ("screen", "window"):
        raise ValueError(f"Invalid coord_space '{coord_space}'; expected 'screen' or 'window'")
    ix, iy = round(x), round(y)
    if coord_space == "window":
        if hwnd is None:
            raise ValueError("hwnd is required when coord_space='window'")
        wrect = _win32.get_window_rect(hwnd)
        return wrect.x + ix, wrect.y + iy
    return ix, iy


def resolve_target_point(
    x: Number | None,
    y: Number | None,
    hwnd: int | None,
    element_id: str | None,
    scroll_into_view: bool = True,
    coord_space: str = "screen",
) -> tuple[int, int, int | None, dict[str, Any] | None, str]:
    """Return (screen_x, screen_y, hwnd, element_info, resolved_space) for an element or point."""
    if coord_space not in ("screen", "window"):
        raise ValueError(f"Invalid coord_space '{coord_space}'; expected 'screen' or 'window'")
    if element_id is not None:
        info = _resolve_element(element_id, scroll_into_view)
        return (
            info["center"]["x"],
            info["center"]["y"],
            hwnd if hwnd is not None else info["hwnd"],
            info,
            "element",
        )
    if x is None or y is None:
        raise ValueError("Provide either element_id or both x and y")
    sx, sy = to_screen(x, y, hwnd, coord_space)
    return sx, sy, int(hwnd) if hwnd is not None else None, None, coord_space


def _aim_with_focus(
    x: Number | None,
    y: Number | None,
    hwnd: int | None,
    element_id: str | None,
    coord_space: str,
    focus: bool,
) -> tuple[int, int, int | None, dict[str, Any] | None, str, str | None, bool]:
    """Resolve a mouse target, focusing its window and checking nothing else covers the point."""
    sx, sy, target_hwnd, info, space = resolve_target_point(
        x, y, hwnd, element_id, coord_space=coord_space
    )
    warning = None
    focused = False
    if focus and target_hwnd is not None:
        focus_info = _win32.focus_window(target_hwnd)
        warning = focus_info["uipi_warning"]
        focused = bool(focus_info["focused"])
        # Focusing can restore a minimized window, which moves the target.
        sx, sy, target_hwnd, info, space = resolve_target_point(
            x, y, target_hwnd, element_id, coord_space=coord_space
        )
        if not focused:
            _win32.require_point_in_window(target_hwnd, sx, sy)
    return sx, sy, target_hwnd, info, space, warning, focused


def _element_pid(element_id: str | None, hwnd: int | None) -> int:
    owner = _uia.element_hwnd(element_id) if element_id is not None else hwnd
    return _win32.get_window_pid(owner) if owner else 0


def _click_in_background(
    element_id: str | None, button: str, clicks: int, dragging: bool
) -> dict[str, Any]:
    if element_id is None or _look.is_visual_id(element_id):
        raise _background.unavailable(
            "Clicking a screen position", "Pass element_id or query instead."
        )
    if button != "left" or clicks != 1 or dragging:
        raise _background.unavailable(
            "Right-clicking, double-clicking, or dragging", "Look for a button or menu item instead."
        )
    owner = _uia.element_hwnd(element_id)
    _bg_watch(owner)
    with _background.keep_focus(_element_pid(element_id, None)):
        res = _uia.invoke_element(element_id, allow_focus=False)
    if _wake.is_listening():
        rect = _rect_list(res)
        cx = rect[0] + rect[2] / 2.0 if rect else 0.0
        cy = rect[1] + rect[3] / 2.0 if rect else 0.0
        target = _target_name(res)
        _wake.emit_action(_label_with_app(f"Click {target}" if target else "Click", res.get("hwnd")))
        _wake.present("intent", kind="click", x=cx, y=cy, rect=rect, travel_ms=0)
        _wake.present("press", x=cx, y=cy, button="left", clicks=1)
    return res


def click(
    x: Number | None = None,
    y: Number | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    button: str = "left",
    clicks: int = 1,
    drag_to_x: Number | None = None,
    drag_to_y: Number | None = None,
    focus: bool = True,
    method: str = "send_input",
    tell_user: str | None = None,
    target_text: str | None = None,
    query: str | None = None,
    role: str | list[str] | None = None,
    automation_id_prefix: str | None = None,
    index: int | None = None,
    checked: bool | None = None,
) -> dict[str, Any]:
    _tell(tell_user)
    if element_id is None:
        element_id, spot = find_target(hwnd, query, role, automation_id_prefix, index)
        if spot is not None:
            (x, y), coord_space, target_text = _middle(spot), "screen", query
    if checked is not None:
        state = _uia.element_state(element_id) if element_id is not None else {}
        now = state.get("is_checked", state.get("is_selected"))
        if now is None:
            raise ValueError("not_checkable: this has no on/off state; leave out checked and click it instead")
        if now == bool(checked):
            return {"action": "click", "clicked": False, "id": element_id, "note": "already in that state", **state}
    if _background.is_enabled():
        dragging = drag_to_x is not None or drag_to_y is not None
        return _click_in_background(element_id, button, clicks, dragging)

    if method == "uia":
        if element_id is None:
            raise ValueError("element_id is required when method='uia'")
        if _look.is_visual_id(element_id):
            raise ValueError("ids from look are only visible, so method='uia' cannot reach them; leave method out")
        # UIA patterns act on the element itself, so a failed focus cannot misdirect them.
        focus_info = _win32.focus_window(hwnd) if focus and hwnd is not None else None
        res = _uia.invoke_element(element_id)
        if _wake.is_listening():
            rect = _rect_list(res)
            cx = rect[0] + rect[2] / 2.0 if rect else 0.0
            cy = rect[1] + rect[3] / 2.0 if rect else 0.0
            target = _target_name(res)
            _wake.emit_action(_label_with_app(f"Click {target}" if target else "Click", res.get("hwnd")))
            _wake.present("intent", kind="click", x=cx, y=cy, rect=rect, travel_ms=0)
            _wake.present("press", x=cx, y=cy, button="left", clicks=1)
        res["uipi_warning"] = focus_info["uipi_warning"] if focus_info else None
        return res

    if method != "send_input":
        raise ValueError(f"Unsupported method '{method}'; expected 'send_input' or 'uia'")
    if (drag_to_x is None) != (drag_to_y is None):
        raise ValueError("Provide both drag_to_x and drag_to_y, or neither")

    dragging = drag_to_x is not None and drag_to_y is not None
    sx, sy, target_hwnd, info, space, warning = _prepare_mouse_action(
        "drag" if dragging else "click", x, y, hwnd, element_id, coord_space, focus,
        action_label=_label_with_app(f"Click {_quote_name(target_text)}", hwnd) if target_text else None,
    )
    drag_end = screen_changed = None
    if dragging and drag_to_x is not None and drag_to_y is not None:
        tx, ty = to_screen(drag_to_x, drag_to_y, target_hwnd, coord_space)
        _wake.present("drag", x=sx, y=sy, to_x=tx, to_y=ty, ms=130)
        _win32.send_mouse_drag(sx, sy, tx, ty, button=button)
        drag_end = {"x": tx, "y": ty}
    else:
        seen = _look.picture_of(target_hwnd) if target_hwnd and _look.is_visual_id(element_id) else None
        _win32.send_mouse_click(sx, sy, button=button, clicks=clicks)
        _wake.present("press", x=sx, y=sy, button=button.lower(), clicks=clicks)
        if seen is not None and target_hwnd:
            screen_changed = _look.changed_since(target_hwnd, seen)

    return {
        "action": "drag" if drag_end else "click",
        "button": button,
        "clicks": clicks,
        "coord_space": space,
        "screen_point": {"x": sx, "y": sy},
        "drag_end": drag_end,
        "screen_changed": screen_changed,
        "note": "Nothing visible happened: it may be the wrong target, or not clickable now." if screen_changed is False else None,
        "hwnd": target_hwnd,
        "element": info,
        "uipi_warning": warning,
    }


def move(
    x: Number | None = None,
    y: Number | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    focus: bool = True,
    dwell_ms: int = 150,
    query: str | None = None,
    role: str | list[str] | None = None,
    automation_id_prefix: str | None = None,
    index: int | None = None,
) -> dict[str, Any]:
    if _background.is_enabled():
        raise _background.unavailable("Hovering", "Use click with an element_id instead.")
    if element_id is None:
        element_id, spot = find_target(hwnd, query, role, automation_id_prefix, index)
        if spot is not None:
            (x, y), coord_space = _middle(spot), "screen"
    sx, sy, target_hwnd, info, space, warning = _prepare_mouse_action(
        "move", x, y, hwnd, element_id, coord_space, focus
    )
    _win32.send_mouse_move(sx, sy, dwell_ms=dwell_ms)
    return {
        "action": "move",
        "coord_space": space,
        "screen_point": {"x": sx, "y": sy},
        "dwell_ms": dwell_ms,
        "hwnd": target_hwnd,
        "element": info,
        "uipi_warning": warning,
    }


def _scroll_direction(delta_y: int, delta_x: int) -> str:
    if abs(delta_y) >= abs(delta_x):
        return "up" if delta_y > 0 else "down"
    return "right" if delta_x > 0 else "left"


def scroll_at(
    sx: int | None, sy: int | None, hwnd: int | None, delta_y: int, delta_x: int
) -> dict[str, Any]:
    """Send the wheel at a resolved point and report what was under it and whether it moved."""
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
        if hwnd is not None
        else {"x": max(0, px - 200), "y": max(0, py - 200), "width": 400, "height": 400}
    )
    before_img = None
    try:
        before_img, _ = _capture.grab_image(hwnd=hwnd, region=diag_region, coord_space="screen")
    except Exception:
        pass

    _win32.send_mouse_scroll(sx, sy, delta_y=delta_y, delta_x=delta_x)
    _wake.present("scroll", x=px, y=py, dx=delta_x, dy=delta_y)
    changed: bool | None = None
    visual_diff: float | None = None
    if before_img is not None:
        _wake.present("wait", on=True)
        try:
            time.sleep(0.08)
            after_img, _ = _capture.grab_image(hwnd=hwnd, region=diag_region, coord_space="screen")
            visual_diff = round(_capture.thumbnail_diff(before_img, after_img), 6)
            changed = visual_diff > 0.001
        except Exception:
            pass
        finally:
            _wake.present("wait", on=False)
    return {
        "element_under_cursor": element_under_cursor,
        "changed": changed,
        "visual_diff": visual_diff,
    }


def scroll(
    delta_y: int = 0,
    delta_x: int = 0,
    x: Number | None = None,
    y: Number | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    focus: bool = True,
    tell_user: str | None = None,
    query: str | None = None,
    role: str | list[str] | None = None,
    automation_id_prefix: str | None = None,
    index: int | None = None,
) -> dict[str, Any]:
    _tell(tell_user)
    if delta_y == 0 and delta_x == 0:
        raise ValueError("At least one of delta_y or delta_x must be non-zero")
    if element_id is None:
        element_id, spot = find_target(hwnd, query, role, automation_id_prefix, index)
        if spot is not None:
            (x, y), coord_space = _middle(spot), "screen"
    direction = _scroll_direction(delta_y, delta_x)
    if _background.is_enabled():
        if _look.is_visual_id(element_id):
            raise _background.unavailable("Scrolling at a screen position", "Pass hwnd instead.")
        owner = _uia.element_hwnd(element_id) if element_id is not None else hwnd
        _bg_watch(owner)
        with _background.keep_focus(_element_pid(element_id, hwnd)):
            res = _uia.scroll_element(hwnd, element_id, delta_y, delta_x)
        if _wake.is_listening():
            rect = _rect_list(res)
            cx = rect[0] + rect[2] / 2.0 if rect else 0.0
            cy = rect[1] + rect[3] / 2.0 if rect else 0.0
            _wake.emit_action(_label_with_app(f"Scroll {direction}", res.get("hwnd") or owner))
            _wake.present("intent", kind="scroll", x=cx, y=cy, rect=rect, travel_ms=0)
            _wake.present("scroll", x=cx, y=cy, dx=delta_x, dy=delta_y)
        return {"action": "scroll", "delta_y": delta_y, "delta_x": delta_x, **res}

    sx: int | None = None
    sy: int | None = None
    target_hwnd, info, space, warning = hwnd, None, coord_space, None
    if element_id is not None or (x is not None and y is not None):
        sx, sy, target_hwnd, info, space, warning = _prepare_mouse_action(
            "scroll",
            x,
            y,
            hwnd,
            element_id,
            coord_space,
            focus,
            action_label=_label_with_app(f"Scroll {direction}", hwnd),
        )
    elif hwnd is not None:
        focus_info = _win32.focus_window(hwnd) if focus else None
        sx, sy = _win32.get_window_rect(hwnd).center
        space = "screen"
        if focus_info is not None:
            warning = focus_info["uipi_warning"]
            if not focus_info["focused"]:
                _win32.require_point_in_window(hwnd, sx, sy)
        _wake.emit_action(_label_with_app(f"Scroll {direction}", target_hwnd))
        travel = _send_intent("scroll", sx, sy, None)
        if travel > 0:
            _wait_travel(travel)
            if focus and focus_info is not None and not focus_info["focused"]:
                _win32.require_point_in_window(hwnd, sx, sy)
    else:
        _wake.emit_action(f"Scroll {direction}")

    diagnostics = scroll_at(sx, sy, target_hwnd, delta_y, delta_x)
    return {
        "action": "scroll",
        "delta_y": delta_y,
        "delta_x": delta_x,
        "coord_space": space,
        "screen_point": {"x": sx, "y": sy} if sx is not None and sy is not None else None,
        "hwnd": target_hwnd,
        "element": info,
        **diagnostics,
        "uipi_warning": warning,
    }


def _type_action_label(count: int, info: dict[str, Any] | None, hwnd: int | None) -> str:
    noun = "character" if count == 1 else "characters"
    target = _target_name(info)
    if target:
        return f"Type {count} {noun} in {target}"
    return _label_with_app(f"Type {count} {noun}", hwnd)


def type_text(
    text: str,
    hwnd: int | None = None,
    element_id: str | None = None,
    x: Number | None = None,
    y: Number | None = None,
    coord_space: str = "screen",
    select_all: bool = False,
    press_enter: bool = False,
    delay_ms: int = 8,
    method: str = "send_input",
    focus: bool = True,
    tell_user: str | None = None,
    query: str | None = None,
    role: str | list[str] | None = None,
    automation_id_prefix: str | None = None,
    index: int | None = None,
) -> dict[str, Any]:
    _tell(tell_user)
    count = len(text)
    if element_id is None:
        element_id, spot = find_target(hwnd, query, role, automation_id_prefix, index)
        if spot is not None:
            (x, y), coord_space = _middle(spot), "screen"
    if _background.is_enabled():
        if element_id is None or _look.is_visual_id(element_id):
            raise _background.unavailable("Typing at the cursor", "Pass the field's element_id.")
        if press_enter:
            raise _background.unavailable("Pressing Enter", "Click the submit or send button instead.")
        owner = _uia.element_hwnd(element_id)
        _bg_watch(owner)
        with _background.keep_focus(_element_pid(element_id, None)):
            res = _uia.set_element_value(
                element_id, text, replace=select_all or method == "uia_set_value"
            )
        if _wake.is_listening():
            rect = _rect_list(res)
            cx = rect[0] + rect[2] / 2.0 if rect else 0.0
            cy = rect[1] + rect[3] / 2.0 if rect else 0.0
            _wake.emit_action(_type_action_label(count, None, res.get("hwnd") or owner))
            _wake.present("intent", kind="type", x=cx, y=cy, rect=rect, travel_ms=0)
            _wake.present("type", rect=rect, x=cx, y=cy, chars=count, ms=120)
            _wake.present("type_end")
        return res

    if method == "uia_set_value":
        if element_id is None:
            raise ValueError("element_id is required when method='uia_set_value'")
        res = _uia.set_element_value(element_id, text)
        if _wake.is_listening():
            rect = _rect_list(res)
            cx = rect[0] + rect[2] / 2.0 if rect else 0.0
            cy = rect[1] + rect[3] / 2.0 if rect else 0.0
            _wake.emit_action(_type_action_label(count, None, res.get("hwnd")))
            _wake.present("type", rect=rect, x=cx, y=cy, chars=count, ms=120)
            _wake.present("type_end")
        if press_enter:
            _win32.focus_for_keyboard(res["hwnd"])
            time.sleep(0.03)
            _win32.send_key_chord("enter")
            _wake.present("keys", keys=["Enter"], repeat=1)
        return res

    if method not in ("send_input", "paste"):
        raise ValueError(
            f"Unsupported method '{method}'; expected 'send_input', 'paste', or 'uia_set_value'"
        )

    warning = None
    target_hwnd = hwnd
    clicked_at = None
    info: dict[str, Any] | None = None
    sx: int | None = None
    sy: int | None = None
    if element_id is not None or (x is not None and y is not None):
        sx, sy, target_hwnd, info, _, warning = _prepare_mouse_action(
            "type",
            x,
            y,
            hwnd,
            element_id,
            coord_space,
            focus,
            action_label=_type_action_label(count, None, hwnd),
        )
        _win32.send_mouse_click(sx, sy, button="left", clicks=1)
        clicked_at = {"x": sx, "y": sy}
        time.sleep(0.03)
        if focus and target_hwnd is not None:
            # The clicked field may be in a dialog that the target window owns.
            _win32.require_foreground(target_hwnd, allow_owned=True)
    elif focus and hwnd is not None:
        warning = _win32.focus_for_keyboard(hwnd)["uipi_warning"]
        time.sleep(0.03)

    if _wake.is_listening():
        _wake.emit_action(_type_action_label(count, info, target_hwnd))
        if sx is None or sy is None:
            try:
                sx, sy = _win32.get_cursor_pos()
            except Exception:
                sx, sy = 0, 0
    est_ms = 120 if method == "paste" else max(80, count * max(1, int(delay_ms)))
    _wake.present("type", rect=_rect_list(info), x=sx or 0, y=sy or 0, chars=count, ms=est_ms)
    try:
        if select_all:
            _win32.send_key_chord("ctrl+a")
            time.sleep(0.03)
        clipboard_restored = None
        if method == "paste":
            clipboard_restored = _win32.paste_text(text)
        else:
            _win32.send_unicode_text(text, delay_ms=delay_ms)
    finally:
        _wake.present("type_end")
    if press_enter:
        time.sleep(0.04)
        _win32.send_key_chord("enter")
        _wake.present("keys", keys=["Enter"], repeat=1)

    result: dict[str, Any] = {
        "method": method,
        "length": count,
        "hwnd": target_hwnd,
        "clicked_at": clicked_at,
        "selected_all": select_all,
        "pressed_enter": press_enter,
        "uipi_warning": warning,
    }
    if clipboard_restored is not None:
        result["clipboard_restored"] = clipboard_restored
    return result


def press_key(
    key: str,
    hwnd: int | None = None,
    repeat: int = 1,
    hold_ms: int = 15,
    tell_user: str | None = None,
) -> dict[str, Any]:
    _tell(tell_user)
    if _background.is_enabled():
        raise _background.unavailable("Pressing keys", "Click the matching button or menu item instead.")
    warning = None
    if hwnd is not None:
        warning = _win32.focus_for_keyboard(hwnd)["uipi_warning"]
        time.sleep(0.02)
    if _wake.is_listening():
        names = _wake.format_key_names(key)
        label = f"Press {'+'.join(names)}" if names else "Press key"
        _wake.emit_action(_label_with_app(label, hwnd))
    _win32.send_key_chord(key, repeat=repeat, hold_ms=hold_ms)
    if _wake.is_listening():
        _wake.present("keys", keys=_wake.format_key_names(key), repeat=repeat)
    return {"key": key, "repeat": repeat, "hwnd": hwnd, "uipi_warning": warning}


def focus_window(hwnd: int) -> dict[str, Any]:
    if _background.is_enabled():
        return _background.prepare_window(hwnd)
    return _win32.focus_window(hwnd)


def launch(target: str, args: str | list[str] | None = None) -> dict[str, Any]:
    background = _background.is_enabled()
    res = _win32.launch_app(target, args, activate=not background)
    if background and res["pid"]:
        with _background.keep_focus(res["pid"], watch_s=5.0):
            pass
    return res


_TARGET_KEYS = (
    "x", "y", "width", "height", "points", "hwnd", "element_id", "query", "role",
    "automation_id_prefix", "index", "coord_space",
)
_LOOK_KEYS = ("text", "color", "number", "side", "thickness", "font_size")


def _annotation_target(spec: dict[str, Any]) -> dict[str, Any]:
    """Work out where to draw: {"rect"} or {"points"} in screen pixels, and the window it belongs to."""
    hwnd = spec.get("hwnd")
    space = spec.get("coord_space") or "screen"
    if spec.get("points"):
        points = [to_screen(p["x"], p["y"], hwnd, space) for p in spec["points"]]
        return {"points": points, "hwnd": hwnd}
    element_id, rect = spec.get("element_id"), None
    if element_id is None:
        element_id, rect = find_target(
            hwnd, spec.get("query"), spec.get("role"), spec.get("automation_id_prefix"), spec.get("index")
        )
    if element_id is not None:
        info = _resolve_element(str(element_id), True)
        rect, hwnd = info["rect"], info["hwnd"]
    if rect is None:
        if spec.get("x") is None or spec.get("y") is None:
            raise ValueError("Say what to mark: query (with hwnd), element_id, x/y/width/height, or points")
        sx, sy = to_screen(spec["x"], spec["y"], hwnd, space)
        rect = {"x": sx, "y": sy, "width": round(spec.get("width") or 0), "height": round(spec.get("height") or 0)}
    return {"rect": rect, "hwnd": hwnd}


def _build_annotation(
    kind: str, target: dict[str, Any], look: dict[str, Any], others: list[dict[str, Any]],
    side: str | None = None, upcoming: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rect, points = target.get("rect"), target.get("points")
    px, py = _middle(rect) if rect else points[-1]
    annot = _annotations.make_annotation(
        kind, rect=rect, points=points, scale=_win32.monitor_scale(px, py), bounds=_win32.monitor_rect(px, py),
        avoid=[
            *(box for other in others for box in _annotations.occupied(other)),
            *(tuple(t["rect"][k] for k in ("x", "y", "width", "height")) for t in upcoming or () if t.get("rect")),
        ],
        clutter=_capture.clutter,
        **{"side": side, **look},
    )
    annot["_target"], annot["_look"] = target, look
    if target.get("hwnd") is not None:
        annot["_hwnd"] = int(target["hwnd"])
    return annot


def annotate(
    overlay: OverlayController,
    kind: str = "box",
    items: list[dict[str, Any]] | None = None,
    id: int | None = None,
    **spec: Any,
) -> dict[str, Any]:
    """Draw, change, list, or clear annotations. Several items are all drawn or, on an error, none."""
    act = str(kind).strip().lower()
    spec = {k: v for k, v in spec.items() if v is not None}
    unknown = set(spec).difference(_TARGET_KEYS, _LOOK_KEYS)
    if unknown:
        raise ValueError(f"Unknown annotate option {sorted(unknown)}; expected {sorted((*_TARGET_KEYS, *_LOOK_KEYS))}")
    if act == "list":
        return {"annotations": [_annotations.summary(a) for a in overlay.list_annotations()]}
    if act == "clear":
        return {"cleared": overlay.clear_annotations(annot_id=int(id) if id is not None else None)}
    if act == "undo":
        return {"cleared": overlay.clear_annotations(last_only=True)}

    current = overlay.list_annotations()
    if act == "update":
        old = next((a for a in current if a["id"] == id), None)
        if old is None:
            raise ValueError(f"Unknown annotation id {id!r}; on screen now: {[a['id'] for a in current]}")
        moved = any(k in spec for k in _TARGET_KEYS if k not in ("hwnd", "coord_space"))
        target = _annotation_target(spec) if moved else old["_target"]
        look = {**old["_look"], **{k: spec[k] for k in _LOOK_KEYS if k in spec}}
        # The old label is still on screen, so looking for an empty spot would make the new one jump.
        side = None if moved else old.get("_side")
        annot = _build_annotation(old["kind"], target, look, [a for a in current if a["id"] != id], side)
        return _annotations.summary(overlay.replace_annotation(old["id"], annot))

    if act not in _annotations.KINDS:
        raise ValueError(
            f"Invalid kind {kind!r}; expected one of {list(_annotations.KINDS)}, or 'update', 'clear', 'undo', 'list'"
        )
    wanted = [
        {"kind": act, **spec, **{k: v for k, v in item.items() if v is not None}}
        for item in (items if items is not None else [{}])
    ]
    targets = [_annotation_target(full) for full in wanted]
    built: list[dict[str, Any]] = []
    for i, (full, target) in enumerate(zip(wanted, targets)):
        look = {k: full[k] for k in _LOOK_KEYS if k in full}
        built.append(
            _build_annotation(str(full["kind"]), target, look, current + built, upcoming=targets[i + 1 :])
        )
    drawn = [_annotations.summary(a) for a in overlay.add_annotations(built)]
    return drawn[0] if items is None else {"annotations": drawn}
