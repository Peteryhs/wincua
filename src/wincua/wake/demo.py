"""Demo tour and contact-sheet generator for Wake.

Usage:
  uv run --no-sync python -m wincua.wake.demo
  uv run --no-sync python -m wincua.wake.demo --sheet C:\\path\\to\\out.png
"""

from __future__ import annotations

import argparse
import os
import time

from PIL import Image, ImageDraw, ImageFont

from .model import ACT, Monitor
from .renderer import render_offscreen
from .scene import Scene

VK_ESCAPE = 0x1B


def _make_demo_backdrop(w: int, h: int) -> Image.Image:
    """Create a realistic dark desktop-like backdrop with a simulated app window."""
    img = Image.new("RGB", (w, h), (22, 26, 33))
    d = ImageDraw.Draw(img)
    # Subtle wallpaper gradient
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(20 + 18 * t)
        g = int(24 + 22 * (1.0 - t * 0.5))
        b = int(34 + 28 * (1.0 - t))
        d.line([(0, y), (w, y)], fill=(r, g, b))
    # App window
    wx, wy, ww, wh = int(w * 0.14), int(h * 0.12), int(w * 0.72), int(h * 0.68)
    d.rounded_rectangle([wx, wy, wx + ww, wy + wh], radius=10, fill=(32, 34, 38), outline=(72, 76, 84), width=2)
    d.rounded_rectangle([wx, wy, wx + ww, wy + 38], radius=10, fill=(42, 45, 52))
    d.text((wx + 18, wy + 12), "Untitled - Notepad", fill=(220, 224, 232))
    # Text lines inside window
    for i in range(9):
        ly = wy + 68 + i * 28
        lw = int(ww * (0.45 + ((i * 37) % 40) / 100.0))
        d.rounded_rectangle([wx + 24, ly, wx + 24 + lw, ly + 10], radius=3, fill=(84, 90, 102))
    # Save button & input field
    d.rounded_rectangle([wx + 24, wy + wh - 76, wx + 260, wy + wh - 40], radius=6, fill=(24, 26, 30), outline=(96, 102, 114))
    d.rounded_rectangle([wx + ww - 140, wy + wh - 76, wx + ww - 28, wy + wh - 38], radius=6, fill=(60, 66, 78), outline=(112, 120, 136))
    d.text((wx + ww - 98, wy + wh - 64), "Save", fill=(238, 240, 244))
    return img


def _script_moments(w: int, h: int) -> list[tuple[float, dict]]:
    """Script covering every Wake moment over ~40 seconds."""
    return [
        (0.0, {"t": "begin", "mode": "control"}),
        (0.0, {"t": "say", "text": "Saving your notes"}),
        (0.0, {"t": "action", "text": "Taking control", "step": 1, "steps": 4}),
        (1.8, {"t": "intent", "kind": "click", "x": w * 0.62, "y": h * 0.42, "rect": [w * 0.56, h * 0.39, w * 0.12, 46], "travel_ms": 200}),
        (2.0, {"t": "press", "x": w * 0.62, "y": h * 0.42, "button": "left", "clicks": 1}),
        (2.0, {"t": "action", "text": 'Click "Save" in Notepad', "step": 1, "steps": 4}),
        (3.4, {"t": "intent", "kind": "click", "x": w * 0.36, "y": h * 0.56, "rect": [w * 0.31, h * 0.53, w * 0.10, 44], "travel_ms": 190}),
        (3.6, {"t": "press", "x": w * 0.36, "y": h * 0.56, "button": "left", "clicks": 2}),
        (3.6, {"t": "action", "text": "Double-click item", "step": 2, "steps": 4}),
        (5.0, {"t": "intent", "kind": "click", "x": w * 0.72, "y": h * 0.32, "rect": [w * 0.68, h * 0.29, 96, 40], "travel_ms": 180}),
        (5.2, {"t": "press", "x": w * 0.72, "y": h * 0.32, "button": "right", "clicks": 1}),
        (5.2, {"t": "action", "text": "Right-click context menu"}),
        (6.8, {"t": "drag", "x": w * 0.28, "y": h * 0.36, "to_x": w * 0.64, "to_y": h * 0.62, "ms": 480}),
        (6.8, {"t": "action", "text": "Drag selection", "step": 3, "steps": 4}),
        (8.4, {"t": "scroll", "x": w * 0.50, "y": h * 0.50, "dx": 0, "dy": -3}),
        (8.4, {"t": "action", "text": "Scroll down"}),
        (9.6, {"t": "type", "rect": [w * 0.18, h * 0.70, 320, 36], "x": w * 0.19, "y": h * 0.70 + 18, "chars": 20, "ms": 900}),
        (9.6, {"t": "action", "text": "Typing file name"}),
        (10.7, {"t": "type_end"}),
        (11.4, {"t": "keys", "keys": ["Ctrl", "S"], "repeat": 1}),
        (11.4, {"t": "action", "text": "Press Ctrl+S", "step": 4, "steps": 4}),
        (13.0, {"t": "look", "kind": "ocr", "rect": [w * 0.14, h * 0.12, w * 0.72, h * 0.68]}),
        (13.0, {"t": "found", "kind": "ocr", "rects": [
            [w * 0.18, h * 0.22, 110, 22], [w * 0.27, h * 0.22, 140, 22],
            [w * 0.18, h * 0.28, 160, 22], [w * 0.32, h * 0.28, 90, 22],
            [w * 0.18, h * 0.34, 210, 22], [w * 0.18, h * 0.40, 130, 22],
        ]}),
        (13.0, {"t": "action", "text": "Reading window"}),
        (15.2, {"t": "wait", "on": True}),
        (15.2, {"t": "action", "text": "Waiting for dialog"}),
        (17.2, {"t": "wait", "on": False}),
        (17.6, {"t": "mark", "rect": [w * 0.56, h * 0.39, w * 0.12, 46], "color": list(ACT)}),
        (19.0, {"t": "end"}),
        (21.0, {"t": "begin", "mode": "control"}),
        (21.0, {"t": "action", "text": "Resumed session"}),
        (22.4, {"t": "stop"}),
    ]


def render_sheet(out_path: str) -> None:
    """Render a 4x4 contact sheet of key Wake moments."""
    w, h = 1280, 720
    backdrop = _make_demo_backdrop(w, h)
    mon = Monitor(0, 0, w, h, 1.0, (0, 0, w, h - 36))
    scene = Scene([mon], dark=True, cursor=(w * 0.25, h * 0.35))
    events = _script_moments(w, h)
    ev_idx = 0

    targets: list[tuple[float, str]] = [
        (0.28, "Arrival wave"),
        (0.95, "Settled + bar"),
        (1.90, "Travel + target"),
        (2.04, "Press"),
        (3.72, "Double-click"),
        (5.30, "Right-click"),
        (7.05, "Drag thread"),
        (8.56, "Scroll"),
        (10.05, "Type"),
        (11.58, "Keys"),
        (13.26, "Look"),
        (13.85, "Found words"),
        (15.60, "Wait"),
        (19.25, "Release inward"),
        (21.12, "Resume fade"),
        (22.46, "Stop burst + msg"),
    ]

    images: dict[str, Image.Image] = {}
    tiles: list[tuple[str, Image.Image]] = []
    t = 0.0
    step = 1.0 / 60.0
    for t_tgt, label in targets:
        while t <= t_tgt + 1e-6:
            while ev_idx < len(events) and events[ev_idx][0] <= t + 1e-6:
                scene.handle(events[ev_idx][1], events[ev_idx][0])
                ev_idx += 1
            scene.frame(t)
            for k, v in scene.take_images().items():
                if v is None:
                    images.pop(k, None)
                else:
                    images[k] = v
            t += step
        f = scene.frame(t_tgt)
        for k, v in scene.take_images().items():
            if v is None:
                images.pop(k, None)
            else:
                images[k] = v
        img = render_offscreen(f, backdrop, images)
        tiles.append((f"{label} ({t_tgt:.2f}s)", img.resize((480, 270), Image.Resampling.LANCZOS)))

    cols, rows = 4, 4
    tw, th = 480, 270
    lh = 24
    pad = 12
    sheet = Image.new("RGB", (cols * tw + (cols + 1) * pad, rows * (th + lh) + (rows + 1) * pad), (14, 16, 20))
    sd = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
    for i, (label, tile) in enumerate(tiles):
        cx = i % cols
        cy = i // cols
        px = pad + cx * (tw + pad)
        py = pad + cy * (th + lh + pad)
        sheet.paste(tile, (px, py))
        sd.text((px + 4, py + th + 3), label, fill=(228, 224, 218), font=font)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    sheet.save(out_path)
    print(f"Saved contact sheet: {out_path}")


def run_live() -> int:
    """Play the scripted tour on screen through the same process the server uses. No real input is sent."""
    from .. import win32
    from .client import WakeClient

    win32.ensure_dpi_awareness()
    w, h = win32.user32.GetSystemMetrics(0), win32.user32.GetSystemMetrics(1)
    client = WakeClient()
    try:
        client.start()
        deadline = time.perf_counter() + 5.0
        while not client.ready:
            if not client.alive or time.perf_counter() > deadline:
                print("Wake could not start on this PC; wincua would use the classic overlay.")
                return 1
            time.sleep(0.02)
        print("Playing the Wake tour. Press Esc to stop.")
        t0 = time.perf_counter()
        for due, event in _script_moments(w, h):
            while (left := t0 + due - time.perf_counter()) > 0:
                if win32.user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000:
                    client.send("stop")
                    time.sleep(1.8)
                    return 0
                time.sleep(min(left, 0.01))
            fields = dict(event)
            client.send(fields.pop("t"), **fields)
        time.sleep(1.8)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wake choreography demo and contact sheet")
    ap.add_argument("--sheet", type=str, default=None, help="Write a 16-panel contact sheet PNG and exit")
    args = ap.parse_args(argv)
    if args.sheet:
        render_sheet(args.sheet)
        return 0
    return run_live()


if __name__ == "__main__":
    raise SystemExit(main())
