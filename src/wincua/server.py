"""MCP server exposing the wincua Windows Computer-Use tools."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.extensions.skills.server import Skills
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from . import actions as _actions
from . import background as _background
from . import capture as _capture
from . import colors as _colors
from . import look as _look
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
    "- Fastest way to act: name the target. click, type_text, scroll, and move take query (visible name) with hwnd, optionally role; no get_ui_tree call needed first. If a name only exists as pixels, OCR finds it. ambiguous_element lists the candidates with ids; element_not_found lists the closest names.\n"
    "- get_ui_tree lists what is on screen: id, role, name, state, and 'at' (screen x, y). An element keeps its id across calls until it disappears (stale_element_id). Pass offscreen=True for things scrolled out of view.\n"
    "- To set a checkbox or radio button, use click(..., checked=True/False): it does nothing if already right.\n"
    "- Action results show what changed: now_in_front is a window that opened or took over; is_checked/is_selected are the state after the click.\n"
    "- For a task of several actions, first settle on the steps and on what the screen should show at the end. Then act, and check against that.\n"
    "- Use run_steps to batch predictable flows (click/type_text/click_text/scroll_until/wait_for_window/wait_settled + observe_after) into one call.\n"
    "- Coordinates are screen-absolute physical pixels, even when hwnd is passed; coord_space='window' makes them relative to hwnd. OCR: use screen_rect. Never estimate coordinates from a downscaled image.\n"
    "- Use click(..., method='uia') for clipped or off-screen controls; move() for hover menus.\n"
    "- capture and ocr with hwnd work even if the window is covered (source='window'); browsers and Electron apps stop updating while fully covered. Captured files are temporary: read them right away.\n"
    "- Some apps don't pass capture's picture on to you. If you got only its details, or the target has no name or text (tiles, game boards, icons), use look(hwnd): it describes the window in words and gives everything an id. Click those with click(element_id='v12'), several at once with run_steps, then look again: 'changed' says what your clicks did.\n"
    "- If the user wants to keep using the PC while you work, call background_mode(enabled=True) first. It never uses their mouse or keyboard; act by query or element_id. background_unavailable means that action can't be done this way.\n"
    "- If any tool returns user_aborted, the user pressed Escape to end control: stop ALL GUI actions immediately, do not retry, and report to the user.\n"
    "- focus_failed means input was withheld because another window would have received it; uia_timeout says whether the action may still take effect, so re-observe before retrying.\n"
    "- Use annotate to show the user where something is: annotate(query='Export', hwnd=..., text='Click here'). Placement, colour, and size are handled; pass items=[...] for several, kind='clear' when done.\n"
    "- Pass tell_user when starting a new sub-task (one short present-tense sentence for the person watching, e.g. 'Saving the invoice as PDF'); do not set it on every call.\n"
    "- Launch apps via a run_steps {'action':'launch','app':...} step. Full guide: skill://wincua/SKILL.md or prompt 'wincua-guide'."
)

mcp = MCPServer(
    "wincua",
    instructions=_SERVER_INSTRUCTIONS,
    extensions=[Skills(_SKILLS_DIR)],
)
_overlay = OverlayController.from_env()
_overlay.install_wake_hooks()
_ocr.ignore_labels(_overlay.label_rects)


@mcp.prompt(
    name="wincua-guide",
    description="Operating guide and best practices for driving Windows apps with wincua.",
)
def wincua_guide() -> str:
    """Return the full wincua agent operating guide (SKILL.md)."""
    return _SKILL_FILE.read_text(encoding="utf-8")


@asynccontextmanager
async def _activity() -> AsyncIterator[threading.Event]:
    """Run a tool body with the overlay active; yields an event that is set on Escape or cancel."""
    try:
        _overlay.check_aborted()
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc
    cancel_event = threading.Event()
    _overlay.register_cancel_event(cancel_event)
    background = _background.is_enabled()
    if background:
        _overlay.begin_background_activity()
    else:
        _overlay.begin_activity()
    try:
        with _capture.captures_in_use(), _win32.cancel_scope(cancel_event):
            yield cancel_event
        _overlay.check_aborted()
    except asyncio.CancelledError:
        cancel_event.set()
        raise
    except (ValueError, RuntimeError) as exc:
        try:
            _overlay.check_aborted()
        except RuntimeError as aborted:
            raise ToolError(str(aborted)) from exc
        raise ToolError(str(exc)) from exc
    finally:
        _overlay.unregister_cancel_event(cancel_event)
        if background:
            _overlay.end_background_activity()
        else:
            _overlay.end_activity()


async def _run_tool(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    async with _activity():
        return await asyncio.to_thread(fn, *args, **kwargs)


async def _run_action(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    return await _run_tool(_actions.with_effect, fn, *args, **kwargs)


async def _run_cancellable(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    async with _activity() as cancel_event:
        return await asyncio.to_thread(fn, *args, cancel_event=cancel_event, **kwargs)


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
    return await _run_tool(_actions.focus_window, hwnd)


@mcp.tool()
async def background_mode(enabled: bool | None = None) -> dict[str, Any]:
    """Turn background mode on or off, or report it (no argument). Use it when the user wants to
    keep working on the PC while you do.

    While on, the user's mouse and keyboard are never used and there is no screen glow. If an app
    takes focus when acted on (browsers do), it is handed back within milliseconds.
    Works: list_windows, get_ui_tree, capture/ocr/find_color (also of covered windows), waits, annotate, click by
    query or element_id, type_text into a field by query or element_id (sets the whole value;
    select_all=True to replace existing text), scroll with hwnd or an element, and run_steps of those.
    Does not work (background_unavailable): coordinates, right/double-click, drag, hover, key
    presses, press_enter, click_text. focus_window only un-minimizes, behind other windows.
    Browsers and Electron apps suspend their page while fully covered: if get_ui_tree lacks the
    page's elements, ask the user to leave a strip of that window visible.
    The user stops you with Ctrl+Alt+Esc. Ask the user before turning this off mid-task.
    """
    if enabled is not None:
        try:
            _overlay.check_aborted()
            _background.set_enabled(enabled)
        except (ValueError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc
    return {"background": _background.is_enabled(), "locked_on": _background.is_forced()}


@mcp.tool(structured_output=False)
async def capture(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    inline: bool = False,
    max_inline_width: int = 1280,
    source: str = "auto",
) -> list[TextContent | ImageContent]:
    """Capture a window, region, or monitor to PNG.

    With hwnd, a window covered by another app is read directly, without bringing it forward
    (source='auto'); fully covered browsers may return an old picture. source='screen' always reads
    visible pixels, 'window' always reads the window itself. coord_space defaults to 'screen'
    (screen-absolute even when hwnd is set); pass 'window' for window-relative region coords.
    When inline=True, scale_x/scale_y map inline image coords back to screen/capture pixels; the
    image is returned only in the image content part and path is null unless a capture folder is
    configured. Saved files are temporary: they are deleted once wincua has been idle.
    """
    meta, jpeg_bytes = await _run_tool(
        _capture.capture_to_file,
        hwnd=hwnd,
        monitor=monitor,
        region=region,
        coord_space=coord_space,
        inline=inline,
        max_inline_width=max_inline_width,
        source=source,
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
    compact: bool = True,
    max_nodes: int = 200,
    max_depth: int = 28,
    timeout_ms: int = 4000,
    offscreen: bool = False,
) -> dict[str, Any]:
    """List a window's controls: id, role, name, value, state, and where to click ('at', screen x, y).

    query filters by name, value, automation id, role, or class, best match first. 'in' names the
    surrounding group when two controls look the same. Elements keep their id between calls until they
    disappear. Only what is on screen is listed; offscreen=True adds the rest (slower on long pages).
    compact=False adds full rects, automation_id, and default values.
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
        offscreen=offscreen,
    )


@mcp.tool()
async def ocr(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    language: str | None = None,
    compact: bool = True,
    max_lines: int | None = None,
    source: str = "auto",
) -> dict[str, Any]:
    """Read the text in a window or region offline. Returns lines with their screen_rect.

    screen_rect is screen-absolute: click or annotate its middle. With hwnd, a window covered by another
    app is read directly (see capture's source). coord_space='window' makes region relative to hwnd.
    compact=False adds each word with its own screen_rect, plus rects relative to the picture;
    max_lines caps the line count. Labels drawn by annotate are left out.
    """
    async with _activity():
        return await _ocr.ocr_target(
            hwnd=hwnd, region=region, language=language, coord_space=coord_space,
            compact=compact, max_lines=max_lines, source=source,
        )


@mcp.tool()
async def look(
    hwnd: int,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    min_size: int = 12,
    max_items: int = 60,
) -> dict[str, Any]:
    """See a window without a picture: its text, boards of tiles, icons, and shapes, described in words.
    Use it for anything get_ui_tree does not list, such as games, canvases, and drawn buttons.

    boards: 'map' shows each cell where it is on screen, as id=contents; 'cells' groups the ids by colour, shape,
    and contents. Cells with the same symbol letter look the same. things: everything else, with id, look, and size.
    Click with click(element_id='v12'). An id stays the same while its thing stays in place, and is refused with
    stale_element_id once it looks different. After acting, look again: 'changed' lists what is different.
    A click on such an id returns screen_changed; false means nothing visible happened.
    Named controls are left out; click those by query. Icon names are a best guess. Pass region to look closer.
    """
    async with _activity():
        return await _look.look(
            hwnd, region=region, coord_space=coord_space, min_size=min_size, max_items=max_items
        )


@mcp.tool()
async def find_color(
    color: str,
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    tolerance: int = 40,
    min_size: int = 12,
    max_results: int = 60,
    source: str = "auto",
) -> dict[str, Any]:
    """Find areas of one colour. Use it when look does not separate what you need, or to search the whole screen.

    color: red, orange, yellow, green, cyan, blue, purple, pink, white, gray, black, or '#rrggbb'
    (tolerance is how far each channel may differ, 0-255; it only applies to '#rrggbb').
    Returns matches, largest first: 'at' is the screen x, y to click, 'color' is the exact shade. Use size and
    shade to tell tiles from other things in that colour, or pass region to search only the board.
    Areas of the same colour that touch without an outline count as one. min_size skips anything narrower
    or lower, in pixels. total is higher than the number of matches if max_results cut some off.
    """
    return await _run_tool(
        _colors.find_color,
        color,
        hwnd=hwnd,
        region=region,
        coord_space=coord_space,
        tolerance=tolerance,
        min_size=min_size,
        max_results=max_results,
        source=source,
    )


@mcp.tool()
async def click(
    query: str | None = None,
    role: str | None = None,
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
    index: int | None = None,
    checked: bool | None = None,
    tell_user: str | None = None,
) -> dict[str, Any]:
    """Click, double-click, right-click, or drag. Say what to click in one of three ways:
    query (its visible name) with hwnd and optionally role, element_id, or x/y.

    query needs no get_ui_tree call first: exact names win, text only visible as pixels is found with
    OCR, and if several fit equally you get the candidates to choose from (or pass index, 0-based).
    checked=True/False sets a checkbox, switch, or radio button, and does nothing if already right.
    The result shows now_in_front if another window opened, and the new is_checked/is_selected.

    Coordinates default to screen-absolute physical pixels (coord_space='screen') even when hwnd is
    passed (hwnd focuses the window without shifting coords); pass coord_space='window' for
    window-relative coords. Clipped elements are scrolled into view, or fail with element_clipped;
    method='uia' then still works, since it activates the control without the mouse.
    tell_user: optional one-sentence present-tense headline shown to the person watching when
    starting a new sub-task (e.g. 'Opening export settings'). Leave unset for routine follow-up calls.
    """
    return await _run_action(
        _actions.click,
        query=query,
        role=role,
        index=index,
        checked=checked,
        x=x,
        y=y,
        hwnd=hwnd,
        element_id=element_id,
        coord_space=coord_space,
        button=button,
        clicks=clicks,
        drag_to_x=drag_to_x,
        drag_to_y=drag_to_y,
        focus=focus,
        method=method,
        tell_user=tell_user,
    )


@mcp.tool()
async def move(
    query: str | None = None,
    role: str | None = None,
    x: int | float | None = None,
    y: int | float | None = None,
    hwnd: int | None = None,
    element_id: str | None = None,
    coord_space: str = "screen",
    focus: bool = True,
    dwell_ms: int = 150,
    index: int | None = None,
) -> dict[str, Any]:
    """Move the mouse without clicking, for hover menus and tooltips. Targets work as in click.

    Coordinates default to screen-absolute (coord_space='screen') even when hwnd is passed;
    pass coord_space='window' for window-relative coords.
    """
    return await _run_tool(
        _actions.move,
        query=query,
        role=role,
        index=index,
        x=x,
        y=y,
        hwnd=hwnd,
        element_id=element_id,
        coord_space=coord_space,
        focus=focus,
        dwell_ms=dwell_ms,
    )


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
    query: str | None = None,
    role: str | None = None,
    index: int | None = None,
    tell_user: str | None = None,
) -> dict[str, Any]:
    """Scroll with the mouse wheel over a target (query, element_id, or x/y as in click) or hwnd's middle.
    Stop after 2 scrolls with changed=false.

    Sign convention: delta_y > 0 scrolls up, delta_y < 0 scrolls down;
    delta_x > 0 scrolls right, delta_x < 0 scrolls left (in wheel notches).
    Coordinates default to screen-absolute (coord_space='screen') even when hwnd is passed;
    pass coord_space='window' for window-relative coords.
    tell_user: optional one-sentence present-tense headline shown when starting a new sub-task.
    """
    return await _run_tool(
        _actions.scroll,
        query=query,
        role=role,
        index=index,
        delta_y=delta_y,
        delta_x=delta_x,
        x=x,
        y=y,
        hwnd=hwnd,
        element_id=element_id,
        coord_space=coord_space,
        focus=focus,
        tell_user=tell_user,
    )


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
    query: str | None = None,
    role: str | None = None,
    index: int | None = None,
    tell_user: str | None = None,
) -> dict[str, Any]:
    """Click a field (query, element_id, or x/y as in click) and type into it, or type at the cursor.
    select_all=True replaces what is there.

    Coordinates default to screen-absolute (coord_space='screen') even when hwnd is passed.
    method: 'send_input' (default, delay_ms=8 per char), 'paste' (instant Ctrl+V with clipboard
    save/restore — best for long/multi-line text in WinUI Notepad & Electron), or 'uia_set_value'.
    tell_user: optional one-sentence present-tense headline shown when starting a new sub-task
    (do not put typed text or secrets in tell_user; the real action line shows only the character count).
    """
    return await _run_action(
        _actions.type_text,
        text,
        query=query,
        role=role,
        index=index,
        hwnd=hwnd,
        element_id=element_id,
        x=x,
        y=y,
        coord_space=coord_space,
        select_all=select_all,
        press_enter=press_enter,
        delay_ms=delay_ms,
        method=method,
        tell_user=tell_user,
    )


@mcp.tool()
async def press_key(
    key: str,
    hwnd: int | None = None,
    repeat: int = 1,
    hold_ms: int = 15,
    tell_user: str | None = None,
) -> dict[str, Any]:
    """Press a key or modifier chord with hardware scan codes.

    Chord format: modifiers joined with '+' then the key, e.g. 'ctrl+a',
    'ctrl+shift+esc', 'win+r', 'alt+f4'. Modifiers: ctrl/control, lctrl, rctrl,
    shift, lshift, rshift, alt/menu, lalt, ralt, win/super/meta, lwin, rwin.
    Keys: enter/return, esc/escape, tab, space, backspace/bs, delete/del,
    insert/ins, home, end, pageup/pgup, pagedown/pgdn, left/up/right/down,
    capslock, numlock, scrolllock, printscreen/prtsc, pause, f1-f24, a-z, 0-9;
    single characters also work, with Shift added when the character needs it ('?', '+').
    Literal '+' key: '+' or 'ctrl++'.
    tell_user: optional one-sentence present-tense headline shown when starting a new sub-task.
    """
    return await _run_action(
        _actions.press_key, key, hwnd=hwnd, repeat=repeat, hold_ms=hold_ms, tell_user=tell_user
    )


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

    Small changes such as spinners count; a blinking text caret does not. On timeout,
    last_change_rect is the screen area that was still changing.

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
    tell_user: str | None = None,
) -> dict[str, Any]:
    """Execute a fail-fast, Escape-aware batch of actions in one tool call to cut LLM round trips.

    Each step is {"action": ..., ...options}. Actions: click, move, type_text, scroll (targets as in the
    click tool: query/role/index, element_id, or x/y; click also takes checked), press_key,
    click_text (fuzzy OCR), scroll_until (query or text; click=True clicks it), wait_for_window (filter),
    wait_for_text, wait_settled, focus_window (hwnd or filter), launch (app or path, optional args),
    annotate (as the annotate tool), sleep.
    Set optional=True on a step to skip errors. observe_after: 'none' | 'tree' | 'ocr'
    returns what the window looks like afterwards; now_in_front is set if another window took over.
    tell_user: optional one-sentence present-tense headline shown when starting a new sub-task.
    """
    async with _activity() as cancel_event:
        return await _steps.run_steps(
            steps=steps,
            overlay=_overlay,
            hwnd=hwnd,
            stop_on_error=stop_on_error,
            observe_after=observe_after,
            cancel_event=cancel_event,
            tell_user=tell_user,
        )


@mcp.tool()
async def annotate(
    kind: str = "box",
    query: str | None = None,
    text: str | None = None,
    hwnd: int | None = None,
    role: str | None = None,
    element_id: str | None = None,
    x: int | float | None = None,
    y: int | float | None = None,
    width: int | float | None = None,
    height: int | float | None = None,
    points: list[dict[str, int | float]] | None = None,
    number: int | None = None,
    color: str | None = None,
    side: str | None = None,
    items: list[dict[str, Any]] | None = None,
    id: int | None = None,
    index: int | None = None,
    coord_space: str = "screen",
    thickness: float | None = None,
    font_size: float | None = None,
) -> dict[str, Any]:
    """Point things out on the user's screen, e.g. annotate(query="Export", hwnd=..., text="Click here").

    What to mark: query (visible name) with hwnd, element_id, or x/y/width/height.
    kind: 'box' (default), 'circle', 'highlight', 'arrow' (points at the target), 'text' (label only),
    'pen' (through points: [{"x", "y"}, ...]; arrow and highlight accept points too).
    text adds a label, placed where it fits and off other marks; side ('below', 'above', 'right',
    'left') prefers one. number adds a numbered badge, for steps in order.
    items marks several things in one call: [{"query": "Format", "text": "Pick PDF", "number": 1}, ...];
    other arguments apply to every item. If one can't be found, nothing is drawn.
    kind='update' with id changes a mark (new text, color, target, ...), 'clear' removes all or one id,
    'undo' removes the latest, 'list' shows them.

    Marks never block the mouse, follow their window when it moves, hide while it is covered, and stay
    until cleared or the user presses Escape. Clear them when they are no longer needed. They show up in
    capture, so you can check them. Leave color, thickness, and font_size alone unless asked.
    """
    return await _run_tool(
        _actions.annotate,
        _overlay,
        kind,
        items=items,
        id=id,
        query=query,
        text=text,
        hwnd=hwnd,
        role=role,
        element_id=element_id,
        x=x,
        y=y,
        width=width,
        height=height,
        points=points,
        number=number,
        color=color,
        side=side,
        index=index,
        coord_space=coord_space,
        thickness=thickness,
        font_size=font_size,
    )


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
    parser.add_argument(
        "--background", action="store_true", help="Never use the mouse, keyboard, or focus"
    )
    ns = parser.parse_args(args)

    if ns.capture_dir:
        os.environ["WINCUA_CAPTURE_DIR"] = ns.capture_dir

    if ns.background:
        _background.force()

    _win32.ensure_dpi_awareness()
    _capture.prune_in_background()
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
        _capture.delete_session_captures()
        _overlay.close()
        from .wake.client import set_pace_check, set_presenter

        set_presenter(None)
        set_pace_check(None)


if __name__ == "__main__":
    main()
