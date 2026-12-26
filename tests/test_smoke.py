"""Smoke tests for wincua — read-only live checks plus unit checks (no live input injection)."""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from wincua.capture import capture_to_file, wait_settled
from wincua.ocr import ocr_image
from wincua.uia import get_ui_tree, resolve_element
from wincua.win32 import (
    INPUT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    Rect,
    build_key_input,
    list_windows,
    normalize_screen_coords,
    parse_key_chord,
)


def test_input_struct_size() -> None:
    assert ctypes.sizeof(INPUT) == 40


def test_normalize_screen_coords_virtual_desktop() -> None:
    vr = Rect(x=-1920, y=0, width=3840, height=1080)
    assert normalize_screen_coords(-1920, 0, vr) == (0, 0)
    assert normalize_screen_coords(1919, 1079, vr) == (65535, 65535)
    nx, ny = normalize_screen_coords(0, 540, vr)
    assert 32000 <= nx <= 33500
    assert 32000 <= ny <= 33500
    # Clamps out-of-range coordinates
    assert normalize_screen_coords(-9999, 9999, vr) == (0, 65535)


@pytest.mark.parametrize(
    "spec,expected_mods,expected_vk,expected_extended",
    [
        ("enter", [], 0x0D, False),
        ("delete", [], 0x2E, True),
        ("ctrl+a", [0x11], ord("A"), False),
        ("shift+enter", [0x10], 0x0D, False),
        ("f5", [], 0x74, False),
        ("right", [], 0x27, True),
    ],
)
def test_key_chord_and_scan_code(
    spec: str,
    expected_mods: list[int],
    expected_vk: int,
    expected_extended: bool,
) -> None:
    mods, vk = parse_key_chord(spec)
    assert mods == expected_mods
    assert vk == expected_vk

    down = build_key_input(vk, key_up=False)
    up = build_key_input(vk, key_up=True)
    assert down.ki.wVk == vk
    assert down.ki.wScan != 0
    assert bool(down.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) is expected_extended
    assert bool(up.ki.dwFlags & KEYEVENTF_KEYUP) is True


def test_list_windows_live() -> None:
    wins = list_windows()
    assert isinstance(wins, list)
    assert len(wins) > 0
    sample = wins[0]
    for key in ("hwnd", "title", "exe", "pid", "rect", "is_minimized", "is_maximized", "is_foreground"):
        assert key in sample
    assert {"x", "y", "width", "height"} == set(sample["rect"].keys())


def test_capture_to_file_inline() -> None:
    meta, jpeg = capture_to_file(inline=True, max_inline_width=1280)
    assert Path(meta["path"]).is_file()
    assert meta["width"] > 0 and meta["height"] > 0
    assert jpeg is not None and 0 < len(jpeg) < 500_000


@pytest.mark.asyncio
async def test_ocr_rendered_image() -> None:
    img = Image.new("RGB", (900, 180), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 64)
    except OSError:
        font = ImageFont.load_default()
    draw.text((40, 50), "Hello WinCUA 2026", fill=(0, 0, 0), font=font)

    res = await ocr_image(img, offset_x=100, offset_y=200)
    assert "Hello" in res["text"]
    assert "WinCUA" in res["text"]
    assert len(res["lines"]) >= 1
    first_word = res["lines"][0]["words"][0]
    assert first_word["screen_rect"]["x"] >= 100
    assert first_word["screen_rect"]["y"] >= 200


def test_uia_tree_and_stale_handle() -> None:
    wins = [w for w in list_windows() if not w["is_minimized"] and w["rect"]["width"] > 100]
    assert wins, "Expected at least one non-minimized visible window"
    hwnd = wins[0]["hwnd"]
    t0 = time.monotonic()
    tree = get_ui_tree(hwnd=hwnd, max_nodes=30, max_depth=6, timeout_ms=3000)
    elapsed = time.monotonic() - t0
    assert elapsed < 6.0
    assert tree["hwnd"] == hwnd
    assert isinstance(tree["elements"], list)

    with pytest.raises(ValueError, match="stale_element_id"):
        resolve_element("e999999")


def test_wait_settled_live() -> None:
    res = wait_settled(quiet_ms=100, timeout_ms=800, poll_ms=50)
    assert set(("settled", "elapsed_ms", "frames_checked", "last_diff")).issubset(res.keys())
    assert res["frames_checked"] >= 2


def test_mcp_stdio_handshake() -> None:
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
        [sys.executable, "-m", "wincua.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdin and proc.stdout

        def _send(msg: dict) -> None:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def _recv() -> dict:
            line = proc.stdout.readline()
            assert line, f"Unexpected EOF from server; stderr={proc.stderr.read() if proc.stderr else ''}"
            return json.loads(line)

        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "wincua-smoke", "version": "0.1.0"},
                },
            }
        )
        init_resp = _recv()
        assert init_resp["id"] == 1 and "result" in init_resp

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        list_resp = _recv()
        assert list_resp["id"] == 2 and "result" in list_resp
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        assert expected_tools == tool_names
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
