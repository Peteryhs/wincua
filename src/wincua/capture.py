"""Screen/window capture and frame-diff settle detection."""

from __future__ import annotations

import io
import itertools
import os
import tempfile
import threading
import time
from pathlib import Path

import mss
from PIL import Image, ImageChops, ImageStat

from .win32 import Rect, ensure_dpi_awareness, get_virtual_screen_rect, get_window_rect, user32

# shortcut: uses mss + thumbnail frame-diff instead of DXGI/windows-capture because windows-capture lacks win_arm64 wheels; upgrade when native ARM64 WGC/DXGI wheels exist

_SESSION_DIR = Path(tempfile.gettempdir()) / "wincua" / str(os.getpid())
_counter = itertools.count(1)
_counter_lock = threading.Lock()


def _capture_dir() -> Path:
    env_dir = os.environ.get("WINCUA_CAPTURE_DIR", "").strip()
    return Path(env_dir) if env_dir else _SESSION_DIR


def _next_capture_path() -> Path:
    target_dir = _capture_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    with _counter_lock:
        idx = next(_counter)
    return target_dir / f"cap_{idx:05d}.png"


def _clip_rect(target: Rect, bounds: Rect) -> Rect:
    left = max(target.x, bounds.x)
    top = max(target.y, bounds.y)
    right = min(target.right, bounds.right)
    bottom = min(target.bottom, bounds.bottom)
    width = max(0, right - left)
    height = max(0, bottom - top)
    if width <= 0 or height <= 0:
        raise ValueError(f"Capture rect {target} lies outside virtual screen {bounds}")
    return Rect(left, top, width, height)


def _resolve_capture_rect(
    sct: mss.base.MSSBase,
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
) -> tuple[Rect, str]:
    if coord_space not in ("screen", "window"):
        raise ValueError(
            f"Invalid coord_space '{coord_space}'; expected 'screen' or 'window'"
        )
    vscreen = get_virtual_screen_rect()
    base: Rect | None = None
    if hwnd is not None:
        base = get_window_rect(hwnd)

    if region is not None:
        rx = int(region["x"])
        ry = int(region["y"])
        rw = int(region["width"])
        rh = int(region["height"])
        if rw <= 0 or rh <= 0:
            raise ValueError("region width and height must be positive")
        if coord_space == "window":
            if base is None:
                raise ValueError("hwnd is required when coord_space='window'")
            rx += base.x
            ry += base.y
            resolved_space = "window"
        else:
            resolved_space = "screen"
        return _clip_rect(Rect(rx, ry, rw, rh), vscreen), resolved_space

    if base is not None:
        return _clip_rect(base, vscreen), "screen"

    mon_idx = 1 if monitor is None else int(monitor)
    if mon_idx < 0 or mon_idx >= len(sct.monitors):
        raise ValueError(
            f"monitor index {mon_idx} out of range (0..{len(sct.monitors) - 1})"
        )
    m = sct.monitors[mon_idx]
    return Rect(int(m["left"]), int(m["top"]), int(m["width"]), int(m["height"])), "screen"


def grab_image(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
) -> tuple[Image.Image, Rect]:
    """Capture a window, region, or monitor into an RGB Pillow Image and physical Rect."""
    ensure_dpi_awareness()
    with mss.MSS() as sct:
        rect, _ = _resolve_capture_rect(
            sct, hwnd=hwnd, monitor=monitor, region=region, coord_space=coord_space
        )
        shot = sct.grab(
            {
                "left": rect.x,
                "top": rect.y,
                "width": rect.width,
                "height": rect.height,
            }
        )
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return img, rect


def capture_to_file(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    inline: bool = False,
    max_inline_width: int = 1280,
    jpeg_quality: int = 80,
) -> tuple[dict, bytes | None]:
    """Save a PNG capture to the session temp dir; optionally return downscaled JPEG bytes."""
    ensure_dpi_awareness()
    with mss.MSS() as sct:
        rect, resolved_space = _resolve_capture_rect(
            sct, hwnd=hwnd, monitor=monitor, region=region, coord_space=coord_space
        )
        shot = sct.grab(
            {
                "left": rect.x,
                "top": rect.y,
                "width": rect.width,
                "height": rect.height,
            }
        )
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    path = _next_capture_path()
    img.save(path, format="PNG")

    inline_w = img.width
    inline_h = img.height
    jpeg_bytes: bytes | None = None
    if inline:
        preview = img
        if max_inline_width > 0 and img.width > max_inline_width:
            new_h = max(1, round(img.height * (max_inline_width / img.width)))
            preview = img.resize((max_inline_width, new_h), Image.Resampling.LANCZOS)
            inline_w, inline_h = preview.width, preview.height
        buf = io.BytesIO()
        preview.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        jpeg_bytes = buf.getvalue()

    win_rel_rect: dict[str, int] | None = None
    if hwnd is not None:
        wrect = get_window_rect(hwnd)
        win_rel_rect = {
            "x": rect.x - wrect.x,
            "y": rect.y - wrect.y,
            "width": rect.width,
            "height": rect.height,
        }

    meta: dict[str, object] = {
        "path": str(path),
        "width": img.width,
        "height": img.height,
        "coord_space": resolved_space,
        "screen_rect": rect.to_dict(),
        "window_relative_rect": win_rel_rect,
        "rect": rect.to_dict(),
    }
    if inline:
        meta["inline_width"] = inline_w
        meta["inline_height"] = inline_h
        meta["scale_x"] = round(img.width / inline_w, 4)
        meta["scale_y"] = round(img.height / inline_h, 4)
    return meta, jpeg_bytes


def _thumb(img: Image.Image) -> Image.Image:
    return img.convert("L").resize((128, 72), Image.Resampling.NEAREST)


def thumbnail_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    """Normalized mean pixel diff (0.0..1.0) between two images using 128x72 grayscale thumbnails."""
    diff_img = ImageChops.difference(_thumb(img_a), _thumb(img_b))
    return float(ImageStat.Stat(diff_img).mean[0]) / 255.0


def wait_settled(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    quiet_ms: int = 250,
    timeout_ms: int = 5000,
    poll_ms: int = 60,
    diff_threshold: float = 0.002,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Wait until frame-to-frame thumbnail diff stays <= diff_threshold for quiet_ms."""
    ensure_dpi_awareness()
    if hwnd is not None and not user32.IsWindow(hwnd):
        return {
            "settled": True,
            "window_closed": True,
            "elapsed_ms": 0,
            "frames_checked": 0,
            "last_diff": 0.0,
        }

    start = time.monotonic()
    deadline = start + max(0, timeout_ms) / 1000.0
    quiet_s = max(0, quiet_ms) / 1000.0
    poll_s = max(0.01, poll_ms / 1000.0)

    prev_img, _ = grab_image(hwnd=hwnd, region=region, coord_space=coord_space)
    prev_thumb = _thumb(prev_img)
    frames_checked = 1
    quiet_since: float | None = None
    last_diff = 0.0

    while True:
        if cancel_event and cancel_event.is_set():
            return {
                "settled": False,
                "cancelled": True,
                "elapsed_ms": round((time.monotonic() - start) * 1000),
                "frames_checked": frames_checked,
                "last_diff": round(last_diff, 6),
            }
        if hwnd is not None and not user32.IsWindow(hwnd):
            return {
                "settled": True,
                "window_closed": True,
                "elapsed_ms": round((time.monotonic() - start) * 1000),
                "frames_checked": frames_checked,
                "last_diff": round(last_diff, 6),
            }
        now = time.monotonic()
        if now >= deadline:
            return {
                "settled": False,
                "elapsed_ms": round((now - start) * 1000),
                "frames_checked": frames_checked,
                "last_diff": round(last_diff, 6),
            }

        sleep_for = min(poll_s, deadline - now)
        if cancel_event:
            if cancel_event.wait(sleep_for):
                continue
        else:
            time.sleep(sleep_for)

        if hwnd is not None and not user32.IsWindow(hwnd):
            return {
                "settled": True,
                "window_closed": True,
                "elapsed_ms": round((time.monotonic() - start) * 1000),
                "frames_checked": frames_checked,
                "last_diff": round(last_diff, 6),
            }

        cur_img, _ = grab_image(hwnd=hwnd, region=region, coord_space=coord_space)
        cur_thumb = _thumb(cur_img)
        frames_checked += 1

        diff_img = ImageChops.difference(prev_thumb, cur_thumb)
        mean = ImageStat.Stat(diff_img).mean[0]
        last_diff = mean / 255.0
        prev_thumb = cur_thumb

        check_now = time.monotonic()
        if last_diff <= diff_threshold:
            if quiet_since is None:
                quiet_since = check_now
            if check_now - quiet_since >= quiet_s:
                return {
                    "settled": True,
                    "elapsed_ms": round((check_now - start) * 1000),
                    "frames_checked": frames_checked,
                    "last_diff": round(last_diff, 6),
                }
        else:
            quiet_since = None
