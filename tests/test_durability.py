"""Durability tests for wincua — handle stability, STA concurrency, cancellation, OCR edge cases, and live MCP stdio session."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from wincua.actions import resolve_target_point
from wincua.capture import capture_to_file, wait_settled
from wincua.ocr import ocr_image
from wincua.uia import (
    _intersect_rect,
    _is_clipped_or_offscreen,
    element_from_point,
    get_ui_tree,
    invoke_element,
    resolve_element,
)
from wincua.win32 import (
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_WHEEL,
    VK_SHIFT,
    WHEEL_DELTA,
    Rect,
    build_char_inputs,
    build_scroll_inputs,
    get_clipboard_text,
    list_windows,
    parse_key_chord,
    set_clipboard_text,
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
_user32.VkKeyScanW.restype = ctypes.c_short
_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_user32.GetGuiResources.restype = wintypes.DWORD


def _gdi_object_count() -> int:
    # GR_GDIOBJECTS = 0
    return int(_user32.GetGuiResources(_kernel32.GetCurrentProcess(), 0))


def test_is_clipped_or_offscreen_helper() -> None:
    win = Rect(100, 100, 500, 400)
    assert _is_clipped_or_offscreen(Rect(150, 150, 80, 30), win, False) is False
    assert _is_clipped_or_offscreen(Rect(150, 510, 80, 30), win, False) is True  # below
    assert _is_clipped_or_offscreen(Rect(150, 50, 80, 30), win, False) is True  # above
    assert _is_clipped_or_offscreen(Rect(10, 150, 50, 30), win, False) is True  # left
    assert _is_clipped_or_offscreen(Rect(620, 150, 50, 30), win, False) is True  # right
    assert _is_clipped_or_offscreen(Rect(150, 150, 0, 30), win, False) is True  # zero-size
    assert _is_clipped_or_offscreen(Rect(150, 150, 80, 30), win, True) is True  # offscreen


def test_uia_role_prefix_filters_and_element_from_point() -> None:
    wins = [w for w in list_windows() if not w["is_minimized"] and w["rect"]["width"] > 100]
    assert wins
    hwnd = wins[0]["hwnd"]

    buttons = get_ui_tree(hwnd=hwnd, roles=["Button"], max_nodes=20, max_depth=20, timeout_ms=2500)
    for el in buttons["elements"]:
        assert el["role"] == "Button"

    prefixed = get_ui_tree(
        hwnd=hwnd,
        automation_id_prefix="__unlikely_prefix__",
        max_nodes=10,
        max_depth=10,
        timeout_ms=1500,
    )
    assert prefixed["node_count"] == 0

    pt_el = element_from_point(100, 100)
    assert pt_el is not None
    assert {"role", "name", "automation_id", "class_name", "rect"}.issubset(pt_el.keys())


def test_wait_settled_closed_window() -> None:
    res = wait_settled(hwnd=999999999, quiet_ms=100, timeout_ms=500)
    assert res["settled"] is True
    assert res["window_closed"] is True


def test_unknown_element_id_is_stale() -> None:
    with pytest.raises(ValueError, match="stale_element_id"):
        resolve_element("e999999999")
    with pytest.raises(ValueError, match="stale_element_id"):
        invoke_element("e999999999")


def test_viewport_intersect_and_clipping() -> None:
    outer_dialog = Rect(100, 100, 600, 700)  # y: 100..800
    inner_scroll = Rect(120, 200, 560, 300)  # y: 200..500
    clip = _intersect_rect(outer_dialog, inner_scroll)
    assert clip == Rect(120, 200, 560, 300)
    # Inside outer dialog (y=600) but clipped below inner scroll viewport (y=500)
    assert _is_clipped_or_offscreen(Rect(150, 600, 100, 24), outer_dialog, False) is False
    assert _is_clipped_or_offscreen(Rect(150, 600, 100, 24), clip, False) is True


def test_compact_tree_mode() -> None:
    wins = [w for w in list_windows() if not w["is_minimized"] and w["rect"]["width"] > 100]
    assert wins
    hwnd = wins[0]["hwnd"]
    full = get_ui_tree(hwnd=hwnd, compact=False, max_nodes=20, max_depth=20, timeout_ms=2500)
    comp = get_ui_tree(hwnd=hwnd, compact=True, max_nodes=20, max_depth=20, timeout_ms=2500)
    if comp["elements"]:
        sample = comp["elements"][0]
        assert {"id", "role", "name"}.issubset(sample.keys())
        assert "rect" not in sample
        assert "screen_rect" not in sample
        assert "automation_id" not in sample
        assert len(json.dumps(comp)) < len(json.dumps(full))


def test_coord_space_modes() -> None:
    from wincua.win32 import get_window_rect

    wins = [w for w in list_windows() if not w["is_minimized"] and w["rect"]["width"] > 100]
    assert wins
    hwnd = wins[0]["hwnd"]
    wrect = get_window_rect(hwnd)

    # Default coord_space is 'screen' even when hwnd is supplied
    sx, sy, thwnd, _, space = resolve_target_point(100, 200, hwnd, None)
    assert (sx, sy, thwnd, space) == (100, 200, hwnd, "screen")

    # Explicit 'window' shifts by window origin
    wx, wy, thwnd, _, space = resolve_target_point(10, 20, hwnd, None, coord_space="window")
    assert (wx, wy, thwnd, space) == (wrect.x + 10, wrect.y + 20, hwnd, "window")

    with pytest.raises(ValueError, match="hwnd is required"):
        resolve_target_point(10, 20, None, None, coord_space="window")


def test_build_char_inputs_ascii_and_unicode() -> None:
    lower_a = build_char_inputs("a", caps_lock_on=False)
    assert len(lower_a) == 2
    assert lower_a[0].ki.wVk == ord("A")
    assert not (lower_a[0].ki.dwFlags & KEYEVENTF_UNICODE)

    upper_a = build_char_inputs("A", caps_lock_on=False)
    assert len(upper_a) == 4
    assert upper_a[0].ki.wVk == VK_SHIFT and upper_a[3].ki.wVk == VK_SHIFT
    assert upper_a[1].ki.wVk == ord("A")

    upper_a_caps = build_char_inputs("A", caps_lock_on=True)
    assert len(upper_a_caps) == 2
    assert upper_a_caps[0].ki.wVk == ord("A")

    for ch in (",", "1"):
        evs = build_char_inputs(ch, caps_lock_on=False)
        assert len(evs) == 2
        assert evs[0].ki.wVk != 0
        assert not (evs[0].ki.dwFlags & KEYEVENTF_UNICODE)

    emoji = build_char_inputs("🚀", caps_lock_on=False)
    assert len(emoji) == 4
    assert all(bool(ev.ki.dwFlags & KEYEVENTF_UNICODE) for ev in emoji)


def test_clipboard_text_roundtrip() -> None:
    orig = get_clipboard_text()
    sample = "Hello WinCUA 26.4, line2"
    try:
        set_clipboard_text(sample)
        assert get_clipboard_text() == sample
    finally:
        if orig is not None:
            set_clipboard_text(orig)


def test_float_coord_rounding() -> None:
    sx, sy, hwnd, el, space = resolve_target_point(100.6, 200.4, None, None)
    assert (sx, sy, hwnd, el, space) == (101, 200, None, None, "screen")


def test_scroll_inputs_and_validation() -> None:
    with pytest.raises(ValueError, match="non-zero"):
        build_scroll_inputs(0, 0)

    down = build_scroll_inputs(delta_y=-3)
    assert len(down) == 3
    for ev in down:
        assert ev.mi.dwFlags == MOUSEEVENTF_WHEEL
        assert ev.mi.mouseData == ((-WHEEL_DELTA) & 0xFFFFFFFF)

    right = build_scroll_inputs(delta_x=2)
    assert len(right) == 2
    for ev in right:
        assert ev.mi.dwFlags == MOUSEEVENTF_HWHEEL
        assert ev.mi.mouseData == 2 * WHEEL_DELTA // 2

    both = build_scroll_inputs(delta_y=1, delta_x=-1)
    assert len(both) == 2
    assert both[0].mi.dwFlags == MOUSEEVENTF_WHEEL
    assert both[0].mi.mouseData == WHEEL_DELTA
    assert both[1].mi.dwFlags == MOUSEEVENTF_HWHEEL
    assert both[1].mi.mouseData == ((-WHEEL_DELTA) & 0xFFFFFFFF)


def test_key_chord_edge_cases() -> None:
    # Some layouts have an unshifted '+' key, so expect what the active layout needs.
    plus_shift = [VK_SHIFT] if (_user32.VkKeyScanW("+") >> 8) & 1 else []
    mods, vk = parse_key_chord("+")
    assert mods == plus_shift and vk != 0

    mods, vk = parse_key_chord("ctrl++")
    assert mods == [0x11, *plus_shift] and vk != 0

    mods, vk = parse_key_chord("alt+f4")
    assert mods == [0x12] and vk == 0x73

    mods, vk = parse_key_chord("ctrl+shift+escape")
    assert mods == [0x11, 0x10] and vk == 0x1B

    with pytest.raises(ValueError):
        parse_key_chord("")
    with pytest.raises(ValueError):
        parse_key_chord("notamod+a")
    with pytest.raises(ValueError):
        parse_key_chord("nonexistentkey")


def test_capture_gdi_handle_stability() -> None:
    # Warm up once so any first-call lazy GDI resources are excluded from delta
    capture_to_file(inline=True, max_inline_width=640)
    before = _gdi_object_count()

    for i in range(25):
        inline = (i % 2) == 1
        meta, jpeg = capture_to_file(inline=inline, max_inline_width=800)
        assert Path(meta["path"]).is_file()
        assert meta["width"] > 0 and meta["height"] > 0
        if inline:
            assert jpeg is not None and 0 < len(jpeg) < 500_000

    after = _gdi_object_count()
    assert (after - before) < 20, f"GDI object growth too high: {before} -> {after}"


def test_uia_concurrent_and_error_recovery() -> None:
    wins = [w for w in list_windows() if not w["is_minimized"] and w["rect"]["width"] > 100]
    assert wins, "Expected at least one visible non-minimized window"
    target_hwnd = wins[0]["hwnd"]

    def _query(i: int) -> dict:
        hwnd = wins[i % len(wins)]["hwnd"]
        return get_ui_tree(hwnd=hwnd, max_nodes=20, max_depth=5, timeout_ms=2500)

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_query, i) for i in range(6)]
        results = [f.result(timeout=15) for f in futures]
    assert len(results) == 6
    for res in results:
        assert isinstance(res["elements"], list)

    with pytest.raises(ValueError, match="Invalid window handle"):
        get_ui_tree(hwnd=0x7FFFFFFF, max_nodes=10, timeout_ms=1000)

    pre_cancelled = threading.Event()
    pre_cancelled.set()
    cancelled_res = get_ui_tree(
        hwnd=target_hwnd,
        max_nodes=50,
        max_depth=6,
        timeout_ms=2000,
        cancel_event=pre_cancelled,
    )
    assert cancelled_res["truncated"] is True

    # Follow-up valid call proves the STA worker thread stayed healthy
    recovery = get_ui_tree(hwnd=target_hwnd, max_nodes=15, max_depth=4, timeout_ms=2500)
    assert recovery["hwnd"] == target_hwnd
    assert isinstance(recovery["elements"], list)


def test_wait_settled_cancellation() -> None:
    cancel = threading.Event()
    timer = threading.Timer(0.08, cancel.set)
    timer.start()
    t0 = time.monotonic()
    try:
        res = wait_settled(quiet_ms=3000, timeout_ms=5000, poll_ms=40, cancel_event=cancel)
    finally:
        timer.cancel()
    elapsed = time.monotonic() - t0
    assert res.get("cancelled") is True
    assert res["settled"] is False
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_ocr_repeated_and_blank_image() -> None:
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 48)
    except OSError:
        font = ImageFont.load_default()

    multiline = Image.new("RGB", (800, 240), color=(255, 255, 255))
    draw = ImageDraw.Draw(multiline)
    draw.text((30, 30), "Line One Alpha", fill=(0, 0, 0), font=font)
    draw.text((30, 120), "Line Two Beta", fill=(0, 0, 0), font=font)

    blank = Image.new("RGB", (400, 200), color=(255, 255, 255))

    for i in range(8):
        if i % 2 == 0:
            res = await ocr_image(multiline)
            assert "Alpha" in res["text"]
            assert "Beta" in res["text"]
        else:
            res = await ocr_image(blank)
            assert res["text"] == ""
            assert res["lines"] == []


def test_mcp_stdio_durability_session() -> None:
    exe = r"C:\Users\peter\Work\CUA\.venv\Scripts\wincua.exe"
    assert Path(exe).is_file(), f"Missing binary: {exe}"

    expected_tools = {
        "list_windows",
        "focus_window",
        "background_mode",
        "capture",
        "get_ui_tree",
        "ocr",
        "find_color",
        "look",
        "click",
        "move",
        "scroll",
        "type_text",
        "press_key",
        "wait_settled",
        "annotate",
        "run_steps",
    }

    proc = subprocess.Popen(
        [exe],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    stderr_lines: list[str] = []
    try:
        assert proc.stdin and proc.stdout and proc.stderr

        def _drain_stderr() -> None:
            for line in proc.stderr:
                stderr_lines.append(line)

        threading.Thread(target=_drain_stderr, daemon=True).start()
        next_id = 1

        def _send(msg: dict) -> None:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def _recv() -> tuple[str, dict]:
            line = proc.stdout.readline()
            assert line, f"Unexpected EOF; stderr={''.join(stderr_lines)}"
            return line, json.loads(line)

        def _call_tool(name: str, args: dict) -> tuple[str, dict]:
            nonlocal next_id
            req_id = next_id
            next_id += 1
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                }
            )
            raw, resp = _recv()
            assert resp["id"] == req_id
            return raw, resp

        _send(
            {
                "jsonrpc": "2.0",
                "id": next_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "wincua-durability", "version": "0.1.0"},
                },
            }
        )
        next_id += 1
        _, init_resp = _recv()
        assert "result" in init_resp
        init_result = init_resp["result"]
        assert init_result.get("instructions")
        assert "io.modelcontextprotocol/skills" in init_result["capabilities"].get("extensions", {})

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # Verify SEP-2640 skills/list, resources/read, and prompts/list + prompts/get
        _send({"jsonrpc": "2.0", "id": next_id, "method": "skills/list", "params": {}})
        next_id += 1
        _, skills_resp = _recv()
        skills = skills_resp["result"]["skills"]
        assert any(s["uri"] == "skill://wincua/SKILL.md" for s in skills)

        _send(
            {
                "jsonrpc": "2.0",
                "id": next_id,
                "method": "resources/read",
                "params": {"uri": "skill://wincua/SKILL.md"},
            }
        )
        next_id += 1
        _, res_resp = _recv()
        skill_text = res_resp["result"]["contents"][0]["text"]
        assert "wincua Operating Guide" in skill_text

        _send({"jsonrpc": "2.0", "id": next_id, "method": "prompts/list", "params": {}})
        next_id += 1
        _, plist_resp = _recv()
        assert any(p["name"] == "wincua-guide" for p in plist_resp["result"]["prompts"])

        _send(
            {
                "jsonrpc": "2.0",
                "id": next_id,
                "method": "prompts/get",
                "params": {"name": "wincua-guide"},
            }
        )
        next_id += 1
        _, pget_resp = _recv()
        assert "wincua Operating Guide" in pget_resp["result"]["messages"][0]["content"]["text"]

        _send({"jsonrpc": "2.0", "id": next_id, "method": "tools/list", "params": {}})
        next_id += 1
        _, list_resp = _recv()
        tools = {t["name"] for t in list_resp["result"]["tools"]}
        assert tools == expected_tools

        # 1. list_windows (mcp 2.x emits one TextContent per dict in a list return)
        _, r_wins = _call_tool("list_windows", {})
        assert r_wins["result"]["isError"] is False
        wins = [json.loads(c["text"]) for c in r_wins["result"]["content"]]
        assert len(wins) > 0
        visible = [w for w in wins if not w["is_minimized"] and w["rect"]["width"] > 100]
        target_hwnd = (visible or wins)[0]["hwnd"]

        # 2. capture (file only)
        _, r_cap = _call_tool("capture", {"inline": False})
        assert r_cap["result"]["isError"] is False
        cap_meta = json.loads(r_cap["result"]["content"][0]["text"])
        assert Path(cap_meta["path"]).is_file()

        # 3. capture (inline JPEG) — includes explicit scale_x/scale_y metadata
        raw_cap_in, r_cap_in = _call_tool("capture", {"inline": True, "max_inline_width": 800})
        assert r_cap_in["result"]["isError"] is False
        content_types = [c["type"] for c in r_cap_in["result"]["content"]]
        assert "text" in content_types and "image" in content_types
        cap_in_meta = json.loads(r_cap_in["result"]["content"][0]["text"])
        assert cap_in_meta["inline_width"] <= 800
        assert cap_in_meta["scale_x"] >= 1.0 and cap_in_meta["scale_y"] >= 1.0
        assert "screen_rect" in cap_in_meta
        assert len(raw_cap_in.encode("utf-8")) < 500_000

        # 4. get_ui_tree
        _, r_uia = _call_tool(
            "get_ui_tree", {"hwnd": target_hwnd, "max_nodes": 25, "max_depth": 5}
        )
        assert r_uia["result"]["isError"] is False

        # 5. ocr on small region
        _, r_ocr = _call_tool(
            "ocr", {"region": {"x": 0, "y": 0, "width": 200, "height": 100}}
        )
        assert r_ocr["result"]["isError"] is False

        # 5b. find_color answers in text only
        _, r_color = _call_tool("find_color", {"color": "red"})
        assert r_color["result"]["isError"] is False
        assert [c["type"] for c in r_color["result"]["content"]] == ["text"]
        assert "matches" in json.loads(r_color["result"]["content"][0]["text"])

        # 6. wait_settled
        _, r_wait = _call_tool("wait_settled", {"quiet_ms": 100, "timeout_ms": 600})
        assert r_wait["result"]["isError"] is False

        # 6b. wait_settled on already-closed hwnd returns normal window_closed result
        _, r_closed = _call_tool("wait_settled", {"hwnd": 999999999})
        assert r_closed["result"]["isError"] is False
        closed_data = json.loads(r_closed["result"]["content"][0]["text"])
        assert closed_data["settled"] is True and closed_data["window_closed"] is True

        # 7. Intentional error calls — server must return clear messages and stay alive
        for bad_name, bad_args, expected_substr in (
            ("focus_window", {"hwnd": 999999999}, "Invalid window handle"),
            ("click", {"element_id": "e999999"}, "stale_element_id"),
            ("click", {"element_id": "e999999", "method": "uia"}, "stale_element_id"),
            ("click", {"x": 10, "y": 10, "method": "uia"}, "element_id"),
            ("scroll", {"delta_y": 0, "delta_x": 0}, "non-zero"),
        ):
            _, r_err = _call_tool(bad_name, bad_args)
            assert r_err["result"]["isError"] is True
            err_text = r_err["result"]["content"][0]["text"]
            assert expected_substr in err_text, f"Expected '{expected_substr}' in '{err_text}'"

        # 8. Final list_windows proves stream stayed healthy
        _, r_final = _call_tool("list_windows", {})
        assert r_final["result"]["isError"] is False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
