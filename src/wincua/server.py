"""MCP stdio server exposing the 9 core wincua Windows Computer-Use tools."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from mcp.extensions.skills.server import Skills
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from . import annotations as _annotations
from . import capture as _capture
from . import ocr as _ocr
from . import steps as _steps
from . import uia as _uia
from . import win32 as _win32
from .overlay import OverlayController

# Reserve stdout strictly for MCP JSON-RPC frames.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("wincua")

_SKILLS_DIR = Path(__file__).parent / "skills"
_SKILL_FILE = _SKILLS_DIR / "wincua" / "SKILL.md"
_SERVER_INSTRUCTIONS = (
    "Windows Computer-Use MCP server (wincua). Key rules:\n"
    "- All coordinates default to screen-absolute physical pixels (coord_space='screen') even when hwnd is passed.\n"
    "- Each get_ui_tree(hwnd) invalidates prior handles for that hwnd (stale_element_id on reuse); use compact=True + query/roles filters.\n"
    "- Use click(element_id=..., method='uia') for clipped/off-screen Qt/Win32 controls; move() for hover submenus.\n"
    "- capture and ocr read visible desktop pixels (call focus_window first if overlapped); prefer OCR rects over eyeballing downscaled images.\n"
    "- Check scroll's changed/visual_diff and stop after 2 no-op scrolls; wait_settled returns {settled:true, window_closed:true} normally if closed.\n"
    "- If any tool returns user_aborted, the user pressed Escape to end control — stop ALL GUI actions immediately, do not retry, and report to the user.\n"
    "- Use annotate(kind='box'|'circle'|'highlight'|'pen'|'text', ...) to mark findings on the user's screen (e.g. circle an element + text label with anchor='below'); annotations stay until annotate(kind='clear') or physical Escape, and appear in capture/ocr so you can see and adjust them (annotate(kind='list') for ids + resolved rects, clear with id= to remove one; clear annotations before click_text/wait_for_text if a label could collide with target text).\n"
    "- OCR: use screen_rect (screen-absolute) as click/annotate targets; pass compact=True to keep output small. launch apps via a run_steps {'action':'launch','path'/'app':...} step.\n"
    "- Use run_steps to batch deterministic multi-step flows (click/click_text/type_text/scroll_until/wait_for_window/wait_settled + observe_after) into 1 turn.\n"
    "- Full guide: skill://wincua/SKILL.md (via SEP-2640 skills/list or resources/read) or prompt 'wincua-guide'."
)

mcp = MCPServer(
    "wincua",
    instructions=_SERVER_INSTRUCTIONS,
    extensions=[Skills(_SKILLS_DIR)],
)
_overlay = OverlayController.from_env()


@mcp.prompt(
    name="wincua-guide",
    description="Operating guide and best practices for driving Windows apps with wincua.",
)
def wincua_guide() -> str:
    """Return the full wincua agent operating guide (SKILL.md)."""
    return _SKILL_FILE.read_text(encoding="utf-8")


async def _run_tool(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    try:
        _overlay.check_aborted()
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc
    _overlay.begin_activity()
    try:
        result = await asyncio.to_thread(fn, *args, **kwargs)
        _overlay.check_aborted()
        return result
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        _overlay.end_activity()


async def _run_cancellable(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    try:
        _overlay.check_aborted()
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc
    cancel_event = threading.Event()
    kwargs["cancel_event"] = cancel_event
    _overlay.register_cancel_event(cancel_event)
    _overlay.begin_activity()
    try:
        result = await asyncio.to_thread(fn, *args, **kwargs)
        _overlay.check_aborted()
        return result
    except asyncio.CancelledError:
        cancel_event.set()
        raise
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        _overlay.unregister_cancel_event(cancel_event)
        _overlay.end_activity()


@mcp.tool()
async def list_windows(
    filter: str | None = None,
    min_width: int = 0,
    min_height: int = 0,
    include_minimized: bool = True,
) -> list[dict[str, Any]]:
    """List visible, non-cloaked top-level windows with physical bounds and focus state.

    min_width/min_height skip smaller windows (filters overlay bars and tiny helper
    windows); include_minimized=False skips minimized windows (off-screen rects).
    """
    return await _run_tool(
        _win32.list_windows, filter, min_width, min_height, include_minimized
    )


@mcp.tool()
async def focus_window(hwnd: int) -> dict[str, Any]:
    """Bring a window to the foreground without un-maximizing it; reports UIPI warnings."""
    return await _run_tool(_win32.focus_window, hwnd)


@mcp.tool(structured_output=False)
async def capture(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    inline: bool = False,
    max_inline_width: int = 1280,
) -> list[TextContent | ImageContent]:
    """Capture a window, region, or monitor to PNG.

    Reads visible desktop pixels — occluded windows show whatever is on top (call focus_window
    first if overlapped). coord_space defaults to 'screen' (screen-absolute even when hwnd is set);
    pass 'window' for window-relative region coords. When inline=True, scale_x/scale_y map inline
    image coords back to screen/capture pixels; the image is returned only in the image content part.
    """
    meta, jpeg_bytes = await _run_tool(
        _capture.capture_to_file,
        hwnd=hwnd,
        monitor=monitor,
        region=region,
        coord_space=coord_space,
        inline=inline,
        max_inline_width=max_inline_width,
    )
    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(meta))
    ]
    if jpeg_bytes is not None:
        content.append(
            ImageContent(
                type="image",
                data=base64.b64encode(jpeg_bytes).decode("ascii"),
                mimeType="image/jpeg",
            )
        )
    return content


@mcp.tool()
async def get_ui_tree(
    hwnd: int,
    query: str | None = None,
    interactive_only: bool = True,
    roles: list[str] | None = None,
    automation_id_prefix: str | None = None,
    compact: bool = False,
    max_nodes: int = 200,
    max_depth: int = 28,
    timeout_ms: int = 4000,
) -> dict[str, Any]:
    """Walk a window's UIA tree with cached state (selected/checked/clipped), list text, and handles.

    Each call invalidates handles from previous snapshots of the same hwnd (returning
    stale_element_id on reuse). Set compact=True to omit rects/defaults and keep output small.
    """
    return await _run_cancellable(
        _uia.get_ui_tree,
        hwnd=hwnd,
        query=query,
        interactive_only=interactive_only,
        roles=roles,
        automation_id_prefix=automation_id_prefix,
        compact=compact,
        max_nodes=max_nodes,
        max_depth=max_depth,
        timeout_ms=timeout_ms,
    )


@mcp.tool()
async def ocr(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    language: str | None = None,
    compact: bool = False,
    max_lines: int | None = None,
) -> dict[str, Any]:
    """Run offline Windows.Media.Ocr on a window or region, returning lines/words and pixel rects.

    Reads visible desktop pixels — occluded windows show whatever is on top (call focus_window
    first if overlapped). coord_space defaults to 'screen' (screen-absolute even when hwnd is set);
    pass 'window' for window-relative region coords. ALL screen_rect values (lines and words)
    are screen-absolute — use them as click/annotate targets; `rect` is relative to the
    captured region (window-relative when hwnd is passed). compact=True omits the per-word
    arrays (lines only: text + rect + screen_rect) to keep output small; max_lines caps the
    line count.
    """
    try:
        _overlay.check_aborted()
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc
    _overlay.begin_activity()
    try:
        result = await _ocr.ocr_target(
            hwnd=hwnd, region=region, language=language, coord_space=coord_space,
            compact=compact, max_lines=max_lines,
        )
        _overlay.check_aborted()
        return result
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        _overlay.end_activity()


def _resolve_target_point(
    x: int | float | None,
    y: int | float | None,
    hwnd: int | None,
    element_id: str | None,
    scroll_into_view: bool = True,
    coord_space: str = "screen",
) -> tuple[int, int, int | None, dict[str, Any] | None, str]:
    if coord_space not in ("screen", "window"):
        raise ValueError(
            f"Invalid coord_space '{coord_space}'; expected 'screen' or 'window'"
        )
    if element_id is not None:
        info = _uia.resolve_element(element_id, scroll_into_view=scroll_into_view)
        return (
            info["center"]["x"],
            info["center"]["y"],
            hwnd if hwnd is not None else info["hwnd"],
            info,
            "element",
        )
    if x is None or y is None:
        raise ValueError("Provide either element_id or both x and y")
    ix, iy = round(x), round(y)
    if coord_space == "window":
        if hwnd is None:
            raise ValueError("hwnd is required when coord_space='window'")
        wrect = _win32.get_window_rect(hwnd)
        return (wrect.x + ix, wrect.y + iy, int(hwnd), None, "window")
    return (ix, iy, int(hwnd) if hwnd is not None else None, None, "screen")


@mcp.tool()
async def click(
    x: int | float | None = None,
    y: int | float | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    button: str = "left",
    clicks: int = 1,
    drag_to_x: int | float | None = None,
    drag_to_y: int | float | None = None,
    focus: bool = True,
    method: str = "send_input",
) -> dict[str, Any]:
    """Click, double-click, right-click, or drag via SendInput, or invoke a UIA pattern (method='uia').

    Coordinates default to screen-absolute physical pixels (coord_space='screen') even when hwnd is
    passed (hwnd focuses the window without shifting coords); pass coord_space='window' for
    window-relative coords. For element_id with method='send_input', errors with stale_element_id
    on outdated handles, auto-scrolls clipped elements via ScrollItemPattern, or errors with element_clipped.
    """

    def _work() -> dict[str, Any]:
        if method == "uia":
            if element_id is None:
                raise ValueError("element_id is required when method='uia'")
            focus_info = None
            if focus and hwnd is not None:
                focus_info = _win32.focus_window(hwnd)
            res = _uia.invoke_element(element_id)
            res["uipi_warning"] = focus_info["uipi_warning"] if focus_info else None
            return res

        if method != "send_input":
            raise ValueError(f"Unsupported method '{method}'; expected 'send_input' or 'uia'")

        sx, sy, target_hwnd, el_info, resolved_space = _resolve_target_point(
            x, y, hwnd, element_id, scroll_into_view=True, coord_space=coord_space
        )
        focus_info = None
        if focus and target_hwnd is not None:
            focus_info = _win32.focus_window(target_hwnd)
            # Re-resolve coordinates after focusing in case a minimized window was restored
            if element_id is not None:
                sx, sy, target_hwnd, el_info, resolved_space = _resolve_target_point(
                    None, None, target_hwnd, element_id, scroll_into_view=True
                )
            elif resolved_space == "window" and hwnd is not None and x is not None and y is not None:
                wrect = _win32.get_window_rect(hwnd)
                sx, sy = wrect.x + round(x), wrect.y + round(y)

        if (drag_to_x is None) != (drag_to_y is None):
            raise ValueError("Provide both drag_to_x and drag_to_y, or neither")

        if drag_to_x is not None and drag_to_y is not None:
            tx, ty = round(drag_to_x), round(drag_to_y)
            if resolved_space == "window" and hwnd is not None:
                wrect = _win32.get_window_rect(hwnd)
                tx, ty = wrect.x + tx, wrect.y + ty
            _win32.send_mouse_drag(sx, sy, tx, ty, button=button)
            action = "drag"
            end_point = {"x": tx, "y": ty}
        else:
            _win32.send_mouse_click(sx, sy, button=button, clicks=clicks)
            action = "click"
            end_point = None

        return {
            "action": action,
            "button": button,
            "clicks": clicks,
            "coord_space": resolved_space,
            "screen_point": {"x": sx, "y": sy},
            "drag_end": end_point,
            "hwnd": target_hwnd,
            "element": el_info,
            "uipi_warning": focus_info["uipi_warning"] if focus_info else None,
        }

    return await _run_tool(_work)


@mcp.tool()
async def move(
    x: int | float | None = None,
    y: int | float | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    focus: bool = True,
    dwell_ms: int = 150,
) -> dict[str, Any]:
    """Move/hover the mouse cursor via SendInput without clicking (useful for hover submenus).

    Coordinates default to screen-absolute (coord_space='screen') even when hwnd is passed;
    pass coord_space='window' for window-relative coords.
    """

    def _work() -> dict[str, Any]:
        sx, sy, target_hwnd, el_info, resolved_space = _resolve_target_point(
            x, y, hwnd, element_id, coord_space=coord_space
        )
        focus_info = None
        if focus and target_hwnd is not None:
            focus_info = _win32.focus_window(target_hwnd)
            if element_id is not None:
                sx, sy, target_hwnd, el_info, resolved_space = _resolve_target_point(
                    None, None, target_hwnd, element_id
                )
            elif resolved_space == "window" and hwnd is not None and x is not None and y is not None:
                wrect = _win32.get_window_rect(hwnd)
                sx, sy = wrect.x + round(x), wrect.y + round(y)

        _win32.send_mouse_move(sx, sy, dwell_ms=dwell_ms)
        return {
            "action": "move",
            "coord_space": resolved_space,
            "screen_point": {"x": sx, "y": sy},
            "dwell_ms": dwell_ms,
            "hwnd": target_hwnd,
            "element": el_info,
            "uipi_warning": focus_info["uipi_warning"] if focus_info else None,
        }

    return await _run_tool(_work)


@mcp.tool()
async def scroll(
    delta_y: int = 0,
    delta_x: int = 0,
    x: int | float | None = None,
    y: int | float | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    focus: bool = True,
) -> dict[str, Any]:
    """Scroll with the mouse wheel via SendInput.

    Sign convention: delta_y > 0 scrolls up, delta_y < 0 scrolls down;
    delta_x > 0 scrolls right, delta_x < 0 scrolls left (in wheel notches).
    Coordinates default to screen-absolute (coord_space='screen') even when hwnd is passed;
    pass coord_space='window' for window-relative coords.
    """

    def _work() -> dict[str, Any]:
        if delta_y == 0 and delta_x == 0:
            raise ValueError("At least one of delta_y or delta_x must be non-zero")

        focus_info = None
        el_info = None
        target_hwnd = hwnd
        sx: int | None = None
        sy: int | None = None
        resolved_space = coord_space

        if element_id is not None or (x is not None and y is not None):
            sx, sy, target_hwnd, el_info, resolved_space = _resolve_target_point(
                x, y, hwnd, element_id, coord_space=coord_space
            )
            if focus and target_hwnd is not None:
                focus_info = _win32.focus_window(target_hwnd)
                if element_id is not None:
                    sx, sy, target_hwnd, el_info, resolved_space = _resolve_target_point(
                        None, None, target_hwnd, element_id
                    )
                elif resolved_space == "window" and hwnd is not None and x is not None and y is not None:
                    wrect = _win32.get_window_rect(hwnd)
                    sx, sy = wrect.x + round(x), wrect.y + round(y)
        elif hwnd is not None:
            if focus:
                focus_info = _win32.focus_window(hwnd)
            cx, cy = _win32.get_window_rect(hwnd).center
            sx, sy = cx, cy
            resolved_space = "screen"

        # Diagnostic: inspect element under wheel point and measure visual diff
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
            "coord_space": resolved_space,
            "screen_point": {"x": sx, "y": sy} if sx is not None and sy is not None else None,
            "hwnd": target_hwnd,
            "element": el_info,
            "element_under_cursor": element_under_cursor,
            "changed": changed,
            "visual_diff": visual_diff,
            "uipi_warning": focus_info["uipi_warning"] if focus_info else None,
        }

    return await _run_tool(_work)


@mcp.tool()
async def type_text(
    text: str,
    hwnd: int | None = None,
    element_id: str | None = None,
    x: int | float | None = None,
    y: int | float | None = None,
    coord_space: str = "screen",
    select_all: bool = False,
    press_enter: bool = False,
    delay_ms: int = 8,
    method: str = "send_input",
) -> dict[str, Any]:
    """Type text via paced SendInput (real VKs + Unicode fallback), clipboard paste, or UIA ValuePattern.

    Coordinates default to screen-absolute (coord_space='screen') even when hwnd is passed.
    method: 'send_input' (default, delay_ms=8 per char), 'paste' (instant Ctrl+V with clipboard
    save/restore — best for long/multi-line text in WinUI Notepad & Electron), or 'uia_set_value'.
    """

    def _work() -> dict[str, Any]:
        if method == "uia_set_value":
            if element_id is None:
                raise ValueError("element_id is required when method='uia_set_value'")
            res = _uia.set_element_value(element_id, text)
            if press_enter:
                _win32.focus_window(res["hwnd"])
                time.sleep(0.03)
                _win32.send_key_chord("enter")
            return res

        if method not in ("send_input", "paste"):
            raise ValueError(
                f"Unsupported method '{method}'; expected 'send_input', 'paste', or 'uia_set_value'"
            )

        focus_info = None
        target_hwnd = hwnd
        clicked_at = None

        if element_id is not None or (x is not None and y is not None):
            sx, sy, resolved_hwnd, _, resolved_space = _resolve_target_point(
                x, y, hwnd, element_id, coord_space=coord_space
            )
            target_hwnd = resolved_hwnd
            if target_hwnd is not None:
                focus_info = _win32.focus_window(target_hwnd)
                if element_id is not None:
                    sx, sy, target_hwnd, _, resolved_space = _resolve_target_point(
                        None, None, target_hwnd, element_id
                    )
                elif resolved_space == "window" and hwnd is not None and x is not None and y is not None:
                    wrect = _win32.get_window_rect(hwnd)
                    sx, sy = wrect.x + round(x), wrect.y + round(y)
            _win32.send_mouse_click(sx, sy, button="left", clicks=1)
            clicked_at = {"x": sx, "y": sy}
            time.sleep(0.03)
        elif target_hwnd is not None:
            focus_info = _win32.focus_window(target_hwnd)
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

        return {
            "method": method,
            "length": len(text),
            "hwnd": target_hwnd,
            "clicked_at": clicked_at,
            "selected_all": select_all,
            "pressed_enter": press_enter,
            "uipi_warning": focus_info["uipi_warning"] if focus_info else None,
        }

    return await _run_tool(_work)


@mcp.tool()
async def press_key(
    key: str,
    hwnd: int | None = None,
    repeat: int = 1,
    hold_ms: int = 15,
) -> dict[str, Any]:
    """Press a key or modifier chord with hardware scan codes.

    Chord format: modifiers joined with '+' then the key, e.g. 'ctrl+a',
    'ctrl+shift+esc', 'win+r', 'alt+f4'. Modifiers: ctrl/control, lctrl, rctrl,
    shift, lshift, rshift, alt/menu, lalt, ralt, win/super/meta, lwin, rwin.
    Keys: enter/return, esc/escape, tab, space, backspace/bs, delete/del,
    insert/ins, home, end, pageup/pgup, pagedown/pgdn, left/up/right/down,
    capslock, numlock, scrolllock, printscreen/prtsc, pause, f1-f24, a-z, 0-9;
    single characters also work. Literal '+' key: '++' or 'ctrl++'.
    """

    def _work() -> dict[str, Any]:
        focus_info = None
        if hwnd is not None:
            focus_info = _win32.focus_window(hwnd)
            time.sleep(0.02)
        _win32.send_key_chord(key, repeat=repeat, hold_ms=hold_ms)
        return {
            "key": key,
            "repeat": repeat,
            "hwnd": hwnd,
            "uipi_warning": focus_info["uipi_warning"] if focus_info else None,
        }

    return await _run_tool(_work)


@mcp.tool()
async def wait_settled(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    quiet_ms: int = 250,
    timeout_ms: int = 5000,
    poll_ms: int = 60,
) -> dict[str, Any]:
    """Wait until screen/window visual changes stop for quiet_ms (up to timeout_ms).

    If hwnd is already closed or closes mid-wait, returns {settled: true, window_closed: true}
    as a normal result instead of raising an error.
    """
    return await _run_cancellable(
        _capture.wait_settled,
        hwnd=hwnd,
        region=region,
        coord_space=coord_space,
        quiet_ms=quiet_ms,
        timeout_ms=timeout_ms,
        poll_ms=poll_ms,
    )


@mcp.tool()
async def run_steps(
    steps: list[dict[str, Any]],
    hwnd: int | None = None,
    stop_on_error: bool = True,
    observe_after: str = "none",
) -> dict[str, Any]:
    """Execute a fail-fast, Escape-aware batch of actions in one tool call to cut LLM round trips.

    Supported step actions: focus_window, wait_for_window, click (supports element_id, x/y, or
    semantic UIA query/role/roles/automation_id_prefix + method='uia'), click_text (fuzzy WinRT OCR),
    move, type_text (supports select_all, press_enter, UIA selector), press_key, scroll,
    scroll_until (UIA or OCR with no-op stop), wait_settled, wait_for_text,
    annotate (kind='box'/'circle'/'highlight'/'pen'/'text'/'clear'/'undo'; params:
    element_id or UIA query/role/roles/automation_id_prefix, x/y/width/height, points,
    text, color, thickness, font_size, fill, arrow, padding, anchor, background,
    background_color, coord_space, hwnd; clear/undo also accept id=),
    launch (path or app name, optional args — starts an app detached; chain
    wait_for_window to verify), sleep.
    Set optional=True on a step to skip errors. observe_after: 'none' | 'tree' | 'ocr'
    ('ocr' returns compact lines only; call the ocr tool directly for full word data).
    """
    try:
        _overlay.check_aborted()
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc
    cancel_event = threading.Event()
    _overlay.register_cancel_event(cancel_event)
    _overlay.begin_activity()
    try:
        result = await _steps.run_steps(
            steps=steps,
            overlay=_overlay,
            hwnd=hwnd,
            stop_on_error=stop_on_error,
            observe_after=observe_after,
            cancel_event=cancel_event,
        )
        _overlay.check_aborted()
        return result
    except asyncio.CancelledError:
        cancel_event.set()
        raise
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        _overlay.unregister_cancel_event(cancel_event)
        _overlay.end_activity()


@mcp.tool()
async def annotate(
    kind: str,
    x: int | float | None = None,
    y: int | float | None = None,
    width: int | float | None = None,
    height: int | float | None = None,
    points: list[dict[str, int | float]] | None = None,
    text: str | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    color: str | None = None,
    thickness: int | None = None,
    font_size: int | None = None,
    fill: bool = False,
    arrow: bool = False,
    padding: int = 6,
    id: int | None = None,
    anchor: str | None = None,
    background: bool = False,
    background_color: str | None = None,
) -> dict[str, Any]:
    """Draw click-through annotations on the user's screen.

    Use this to show the user where something is without them reading chat: circle
    or box a found element, highlight a region, draw a pen stroke/arrow, or place a
    text label. Annotations stay visible until annotate(kind='clear') or physical
    Escape (which ends control and wipes them); they never block mouse/keyboard
    input. While annotations remain, a dim glow + 'Press Esc to stop' banner stays
    on screen. By default annotations ARE visible in capture/ocr (set
    WINCUA_ANNOT_IN_CAPTURE=0 to hide them from captures) — capture the screen to
    see your annotations and adjust them (undo, or clear with id=). Note: text
    labels show up in ocr results, so clear annotations before click_text /
    wait_for_text steps if a label could collide with the target text.

    Kinds:
    - 'box' / 'circle': outline around a region (x/y/width/height) or around
      element_id (padded by `padding` px); fill=True adds a translucent fill.
    - 'highlight': translucent marker — over a rect region (x/y/width/height or
      element_id), or a thick stroke along `points` when points are passed.
    - 'pen': freehand polyline through `points` ([{"x":..,"y":..}, ...]);
      arrow=True adds an arrowhead at the final point (final segments shorter
      than 40px are auto-extended so the head stays visible).
    - 'text': label showing `text` (\\n for multi-line, font_size to resize).
      Placement via `anchor`: with element_id or x/y/width/height (a region
      target) the default anchor 'below' puts the label under the target;
      'above'/'left'/'right' sit alongside it (gap = `padding` px), and grid
      anchors tl/tc/tr/ml/mc/mr/bl/bc/br align the label's matching point with
      the target's matching point. With only x/y (a point target) the default
      'tl' puts the label's top-left at (x, y); grid anchors place the label's
      matching point at (x, y). The returned annotation's rect is the label's
      resolved screen bbox — check it to verify placement. background=False
      (default) draws bare text with a contrast outline; background=True draws
      a dark pill; background_color='#RRGGBB' draws a custom-colored pill.
    - 'clear': remove all annotations, or just one when `id` is given (ids come
      from the annotation/list results). 'undo': remove the most recent one.
    - 'list': return the current annotations with their ids and resolved rects.

    Coordinates default to screen-absolute physical pixels (coord_space='screen')
    even when hwnd is passed; pass coord_space='window' with hwnd for
    window-relative coords. OCR results: use `screen_rect` (screen-absolute) as
    annotate targets — `rect` is relative to the captured region. color accepts
    names ('red', 'orange', 'yellow', 'green', 'blue', 'cyan', 'magenta', 'pink',
    'purple', 'white', 'black', 'gray') or '#RRGGBB'/'#RRGGBBAA'; defaults:
    box=blue, circle/pen=red, highlight=translucent yellow, text=white.
    """

    def _work() -> dict[str, Any]:
        act = str(kind).strip().lower()
        if act == "list":
            annots = _overlay.list_annotations()
            return {"count": len(annots), "annotations": annots}
        if act == "clear":
            return {"cleared": _overlay.clear_annotations(annot_id=id)}
        if act == "undo":
            return {"cleared": _overlay.clear_annotations(last_only=True)}
        if act not in _annotations.KINDS:
            raise ValueError(
                f"Invalid kind {kind!r}; expected one of {list(_annotations.KINDS)} "
                "plus 'clear', 'undo', 'list'"
            )
        if coord_space not in ("screen", "window"):
            raise ValueError(f"Invalid coord_space {coord_space!r}; expected 'screen' or 'window'")

        def _to_screen(px: int | float, py: int | float) -> tuple[int, int]:
            ix, iy = round(px), round(py)
            if coord_space == "window":
                if hwnd is None:
                    raise ValueError("hwnd is required when coord_space='window'")
                wr = _win32.get_window_rect(hwnd)
                return (wr.x + ix, wr.y + iy)
            return (ix, iy)

        rect: dict[str, int] | None = None
        pts: list[dict[str, int]] | None = None
        pad = max(0, int(padding))
        bg = background_color if background_color else (True if background else False)

        if element_id is not None:
            if act == "pen":
                raise ValueError("pen does not accept element_id; pass points instead")
            info = _uia.resolve_element(element_id, scroll_into_view=True)
            er = info["rect"]
            if act == "text":
                if x is not None and y is not None:
                    sx, sy = _to_screen(x, y)
                    rect = {"x": sx, "y": sy, "width": 0, "height": 0}
                else:
                    # Raw element rect; make_annotation resolves the label position
                    # from it via `anchor` (default 'below').
                    rect = {"x": er["x"], "y": er["y"], "width": er["width"], "height": er["height"]}
            else:
                rect = {
                    "x": er["x"] - pad,
                    "y": er["y"] - pad,
                    "width": er["width"] + 2 * pad,
                    "height": er["height"] + 2 * pad,
                }
        elif act == "pen" or (act == "highlight" and points is not None):
            if not points:
                raise ValueError(f"{act} requires points (at least 2 {{x, y}} entries)")
            pts = []
            for p in points:
                sx, sy = _to_screen(p["x"], p["y"])
                pts.append({"x": sx, "y": sy})
        elif act == "text":
            if not text or not str(text).strip():
                raise ValueError("text kind requires non-empty text")
            if x is None or y is None:
                raise ValueError("text kind requires x/y (or element_id)")
            sx, sy = _to_screen(x, y)
            if width is not None and height is not None:
                # Region target: anchor (default 'below') positions the label relative to it.
                rect = {"x": sx, "y": sy, "width": round(width), "height": round(height)}
            else:
                # Point target: anchor (default 'tl') places the label's matching point at (x, y).
                rect = {"x": sx, "y": sy, "width": 0, "height": 0}
        else:
            if x is None or y is None or width is None or height is None:
                raise ValueError(f"{act} requires element_id or x/y/width/height")
            sx, sy = _to_screen(x, y)
            rect = {"x": sx, "y": sy, "width": round(width), "height": round(height)}

        annot = _annotations.make_annotation(
            act,
            rect=rect,
            points=pts,
            text=text,
            color=color,
            thickness=thickness,
            font_size=font_size,
            fill=fill,
            arrow=arrow,
            anchor=anchor,
            background=bg,
            padding=pad,
        )
        stored = _overlay.add_annotation(annot)
        result: dict[str, Any] = {
            "annotation": stored,
            "count": _overlay.annotation_count,
            "visible": True,
            "hint": "On the user's screen now; stays until annotate(kind='clear') or physical Escape.",
        }
        if act == "text":
            # rect is the label's resolved screen bbox — verify placement with it.
            result["label_bbox"] = stored.get("rect")
        return result

    return await _run_tool(_work)


def _run_cli_subcommand(args: list[str]) -> int:
    from .http_server import call_http_tool, list_http_tools

    default_url = os.environ.get("WINCUA_URL", "http://127.0.0.1:8765/mcp")
    default_token = os.environ.get("WINCUA_HTTP_TOKEN", "")
    sub = args[0]

    if sub == "tools":
        p = argparse.ArgumentParser(prog="wincua tools")
        p.add_argument("--url", default=default_url)
        p.add_argument("--token", default=default_token)
        ns = p.parse_args(args[1:])
        tools = list_http_tools(ns.url, ns.token)
        compact = [{"name": t["name"], "description": t.get("description", "")} for t in tools]
        print(json.dumps(compact, indent=2))
        return 0

    p = argparse.ArgumentParser(prog="wincua call")
    p.add_argument("tool")
    p.add_argument("json_args", nargs="?", default=None)
    p.add_argument("--file", default=None, help="Read JSON arguments from file path")
    p.add_argument("--url", default=default_url)
    p.add_argument("--token", default=default_token)
    ns = p.parse_args(args[1:])

    if ns.file is not None:
        raw_args = Path(ns.file).read_text(encoding="utf-8")
    elif ns.json_args == "-":
        raw_args = sys.stdin.read()
    elif ns.json_args is not None:
        raw_args = ns.json_args
    else:
        raw_args = "{}"

    parsed = json.loads(raw_args) if raw_args.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError("Tool arguments must be a JSON object")

    res = call_http_tool(ns.url, ns.token, ns.tool, parsed)
    print(json.dumps(res, indent=2))
    return 1 if res.get("isError") else 0


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in ("call", "tools"):
        try:
            code = _run_cli_subcommand(args)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            raise SystemExit(1) from exc
        raise SystemExit(code)

    parser = argparse.ArgumentParser(prog="wincua")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
    )
    parser.add_argument("--http", action="store_true", help="Shortcut for --transport streamable-http")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--path", default="/mcp")
    parser.add_argument("--token", default=os.environ.get("WINCUA_HTTP_TOKEN"))
    parser.add_argument("--public-url", default=os.environ.get("WINCUA_PUBLIC_URL"))
    parser.add_argument("--pair-ttl", type=float, default=180.0)
    parser.add_argument("--max-pair-attempts", type=int, default=5)
    parser.add_argument("--allow-redirect-host", action="append", default=None)
    parser.add_argument("--allowed-host", action="append", default=None)
    parser.add_argument("--stateless", action="store_true")
    parser.add_argument("--capture-dir", default=None)
    ns = parser.parse_args(args)

    if ns.capture_dir:
        os.environ["WINCUA_CAPTURE_DIR"] = ns.capture_dir

    _win32.ensure_dpi_awareness()
    transport = "streamable-http" if (ns.http or ns.public_url) else ns.transport
    try:
        if transport == "streamable-http":
            if ns.public_url:
                from .http_server import run_oauth_http_server

                run_oauth_http_server(
                    mcp,
                    public_url=ns.public_url,
                    host=ns.host,
                    port=ns.port,
                    path=ns.path,
                    stateless=ns.stateless,
                    pair_ttl_s=ns.pair_ttl,
                    max_attempts=ns.max_pair_attempts,
                    extra_redirect_hosts=ns.allow_redirect_host,
                    static_cli_token=ns.token,
                    allowed_hosts=ns.allowed_host,
                )
            else:
                from .http_server import run_http_server

                run_http_server(
                    mcp,
                    host=ns.host,
                    port=ns.port,
                    path=ns.path,
                    token=ns.token,
                    stateless=ns.stateless,
                    allowed_hosts=ns.allowed_host,
                )
        else:
            mcp.run(transport="stdio")
    finally:
        _overlay.close()


if __name__ == "__main__":
    main()
