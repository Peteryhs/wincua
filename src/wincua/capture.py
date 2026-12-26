"""Screen/window capture and frame-diff settle detection."""

from __future__ import annotations

import io
import itertools
import logging
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import mss
from PIL import Image, ImageChops, ImageFilter, ImageStat

from . import background as _background
from .wake import client as _wake
from .win32 import (
    Rect,
    ensure_dpi_awareness,
    get_virtual_screen_rect,
    get_window_rect,
    is_process_running,
    is_window_covered,
    print_window,
    user32,
)

# shortcut: uses mss + thumbnail frame-diff instead of DXGI/windows-capture because windows-capture lacks win_arm64 wheels; upgrade when native ARM64 WGC/DXGI wheels exist

logger = logging.getLogger("wincua.capture")

_CAPTURE_ROOT = Path(tempfile.gettempdir()) / "wincua"
_SESSION_DIR = _CAPTURE_ROOT / str(os.getpid())
_counter = itertools.count(1)
_counter_lock = threading.Lock()
_STALE_SESSION_S = 24 * 3600.0
_use_lock = threading.Lock()
_calls_in_flight = 0
_cleanup_timer: threading.Timer | None = None


def _capture_dir() -> Path:
    env_dir = os.environ.get("WINCUA_CAPTURE_DIR", "").strip()
    return Path(env_dir) if env_dir else _SESSION_DIR


def _keep_minutes() -> float:
    try:
        return float(os.environ.get("WINCUA_CAPTURE_KEEP_MINUTES", "2"))
    except ValueError:
        return 2.0


def delete_session_captures() -> int:
    """Delete this process's temp captures. A custom WINCUA_CAPTURE_DIR is never touched."""
    if _keep_minutes() <= 0:
        return 0
    return _delete_captures(_SESSION_DIR)


def _delete_captures(session: Path, before: float | None = None) -> int:
    removed = 0
    for path in session.glob("cap_*.png"):
        try:
            if before is None or path.stat().st_mtime < before:
                path.unlink()
                removed += 1
        except OSError:
            continue
    try:
        session.rmdir()  # fails harmlessly if anything else is in there
    except OSError:
        pass
    return removed


def prune_captures(root: Path) -> int:
    """Delete captures left by wincua processes that were killed before they could clean up."""
    removed = 0
    try:
        sessions = [d for d in root.iterdir() if d.name.isdigit() and d.is_dir()]
    except OSError:
        return 0
    for session in sessions:
        if session == _SESSION_DIR:
            continue
        # A reused process id can make a dead session look alive, so old files go regardless.
        alive = is_process_running(int(session.name))
        removed += _delete_captures(session, time.time() - _STALE_SESSION_S if alive else None)
    return removed


def prune_in_background() -> None:
    if _keep_minutes() <= 0:
        return

    def _work() -> None:
        removed = prune_captures(_CAPTURE_ROOT)
        if removed:
            logger.info("Deleted %d captures left by earlier sessions.", removed)

    threading.Thread(target=_work, name="wincua-prune", daemon=True).start()


@contextmanager
def captures_in_use() -> Iterator[None]:
    """Wrap each tool call: captures are deleted once no call has happened for a while.

    MCP does not tell servers when an agent's turn ends, so a quiet period stands in for it.
    """
    global _calls_in_flight, _cleanup_timer
    with _use_lock:
        _calls_in_flight += 1
        if _cleanup_timer is not None:
            _cleanup_timer.cancel()
            _cleanup_timer = None
    try:
        yield
    finally:
        with _use_lock:
            _calls_in_flight -= 1
            if _calls_in_flight == 0 and _keep_minutes() > 0 and _SESSION_DIR.exists():
                _cleanup_timer = threading.Timer(_keep_minutes() * 60.0, _clean_if_idle)
                _cleanup_timer.daemon = True
                _cleanup_timer.start()


def _clean_if_idle() -> None:
    with _use_lock:
        if _calls_in_flight == 0:
            delete_session_captures()


def _save_capture(img: Image.Image) -> Path:
    target_dir = _capture_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    with _counter_lock:
        idx = next(_counter)
    path = target_dir / f"cap_{idx:05d}.png"
    if target_dir == _SESSION_DIR:
        # 256 colours keep text and layout readable at roughly a quarter of the size.
        img = img.quantize(256, method=Image.Quantize.FASTOCTREE)
    img.save(path, format="PNG")
    return path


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


@dataclass(frozen=True)
class Shot:
    image: Image.Image
    rect: Rect
    coord_space: str
    source: str  # "screen", or "window" when the window was drawn off-screen
    note: str | None = None


_COVERED_NOTE = (
    "Another window covers this one, so it was read directly. Browsers and Electron apps stop "
    "updating while fully covered; if this looks out of date, part of the window must be visible."
)


def _window_pixels(hwnd: int, rect: Rect) -> Image.Image | None:
    drawn = print_window(hwnd)
    if drawn is None:
        return None
    pixels, full = drawn
    img = Image.frombytes("RGB", (full.width, full.height), pixels, "raw", "BGRX")
    left, top = rect.x - full.x, rect.y - full.y
    return img.crop((left, top, left + rect.width, top + rect.height))


def grab(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    source: str = "auto",
) -> Shot:
    """Capture a window, region, or monitor.

    source 'screen' reads visible pixels, 'window' has hwnd draw itself, and 'auto' does the
    latter only when hwnd is covered by another app.
    """
    if source not in ("auto", "screen", "window"):
        raise ValueError(f"Invalid source '{source}'; expected 'auto', 'screen', or 'window'")
    if source == "window" and hwnd is None:
        raise ValueError("hwnd is required when source='window'")
    ensure_dpi_awareness()
    needs_window = hwnd is not None and (region is None or "window" in (coord_space, source))
    if needs_window and user32.IsIconic(hwnd):
        raise ValueError("window_minimized: a minimized window has no picture; call focus_window first")

    with mss.MSS() as sct:
        rect, space = _resolve_capture_rect(
            sct, hwnd=hwnd, monitor=monitor, region=region, coord_space=coord_space
        )
        note = None
        if hwnd is not None and source != "screen":
            window = get_window_rect(hwnd)
            inside = _contains(window, rect)
            if source == "window" and not inside:
                raise ValueError(f"region {rect} is not inside window {window}")
            covered = inside and is_window_covered(hwnd, rect)
            if covered or source == "window":
                img = _window_pixels(hwnd, rect)
                if img is not None:
                    if all(low == high for low, high in img.getextrema()):
                        note = "The window drew a single flat colour; it may not support being read while covered."
                    elif covered:
                        note = _COVERED_NOTE
                    return Shot(img, rect, space, "window", note)
                if source == "window":
                    raise RuntimeError("window_capture_failed: the window did not draw itself; use source='screen'")
                note = "Another window covers this one and it could not be read directly, so the picture shows what is on top."
        shot = sct.grab(
            {"left": rect.x, "top": rect.y, "width": rect.width, "height": rect.height}
        )
        img = Image.frombuffer("RGB", shot.size, shot.raw, "raw", "BGRX", 0, 1)
        return Shot(img, rect, space, "screen", note)


def _contains(outer: Rect, inner: Rect) -> bool:
    return (
        inner.x >= outer.x
        and inner.y >= outer.y
        and inner.right <= outer.right
        and inner.bottom <= outer.bottom
    )


def grab_image(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
) -> tuple[Image.Image, Rect]:
    """Capture a window, region, or monitor into an RGB Pillow Image and physical Rect."""
    shot = grab(hwnd=hwnd, monitor=monitor, region=region, coord_space=coord_space)
    return shot.image, shot.rect


def capture_to_file(
    hwnd: int | None = None,
    monitor: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    inline: bool = False,
    max_inline_width: int = 1280,
    jpeg_quality: int = 80,
    source: str = "auto",
) -> tuple[dict, bytes | None]:
    """Save a PNG capture, or return downscaled JPEG bytes when inline.

    An inline capture is only also saved when a custom capture folder is configured.
    """
    if _background.is_enabled() and hwnd is not None and _wake.is_listening():
        _wake.present("watch", hwnd=int(hwnd))
    shot = grab(hwnd=hwnd, monitor=monitor, region=region, coord_space=coord_space, source=source)
    img, rect = shot.image, shot.rect
    if _wake.is_listening():
        app = _wake.friendly_app_name(hwnd)
        _wake.emit_action(f"Capture {app}" if app else "Capture screen")
        _wake.present("look", kind="capture", rect=_wake.rect_to_list(rect))
    save = not inline or _capture_dir() != _SESSION_DIR
    path = _save_capture(img) if save else None

    inline_w = img.width
    inline_h = img.height
    jpeg_bytes: bytes | None = None
    if inline:
        preview = img
        if max_inline_width > 0 and img.width > max_inline_width:
            new_h = max(1, round(img.height * (max_inline_width / img.width)))
            preview = img.resize((max_inline_width, new_h), Image.Resampling.HAMMING)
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
        "path": str(path) if path is not None else None,
        "source": shot.source,
        "width": img.width,
        "height": img.height,
        "coord_space": shot.coord_space,
        "screen_rect": rect.to_dict(),
        "window_relative_rect": win_rel_rect,
        "rect": rect.to_dict(),
    }
    if shot.note:
        meta["note"] = shot.note
    if inline:
        meta["inline_width"] = inline_w
        meta["inline_height"] = inline_h
        meta["scale_x"] = round(img.width / inline_w, 4)
        meta["scale_y"] = round(img.height / inline_h, 4)
    return meta, jpeg_bytes


def clutter(areas: list[tuple[int, int, int, int]]) -> list[float]:
    """How much is on screen in each (x, y, width, height): the share of it that is an edge of something."""
    margin = 4  # the edge filter leaves the outermost pixels as they are
    x0, y0 = min(a[0] for a in areas) - margin, min(a[1] for a in areas) - margin
    x1, y1 = max(a[0] + a[2] for a in areas) + margin, max(a[1] + a[3] for a in areas) + margin
    try:
        img, rect = grab_image(region={"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
    except Exception as exc:  # locked screen, protected content
        logger.debug("Could not look at the screen: %s", exc)
        return [0.0] * len(areas)
    edges = img.convert("L").reduce(2).filter(ImageFilter.FIND_EDGES).point([0] * 25 + [255] * 231)
    shares = []
    for x, y, w, h in areas:
        left, top = (x - rect.x) // 2, (y - rect.y) // 2
        part = edges.crop((left, top, left + max(1, w // 2), top + max(1, h // 2)))
        shares.append(part.histogram()[255] / (part.width * part.height))
    return shares


def _thumb(img: Image.Image) -> Image.Image:
    return img.convert("L").resize((128, 72), Image.Resampling.NEAREST)


def thumbnail_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    """Normalized mean pixel diff (0.0..1.0) between two images using 128x72 grayscale thumbnails."""
    diff_img = ImageChops.difference(_thumb(img_a), _thumb(img_b))
    return float(ImageStat.Stat(diff_img).mean[0]) / 255.0


_PIXEL_DELTA = 6
_CARET_MAX_WIDTH = 4
_CARET_MAX_HEIGHT = 80


def changed_box(gray_a: Image.Image, gray_b: Image.Image) -> tuple[int, int, int, int] | None:
    """Bounding box of the pixels that differ, or None if nothing moved.

    Works at full resolution so small spinners and single lines of text count. A change shaped
    like a text caret is ignored, or a focused text field would never settle.
    """
    if gray_a.size != gray_b.size:
        return (0, 0, *gray_b.size)
    diff = ImageChops.difference(gray_a, gray_b)
    if diff.getbbox() is None:
        return None
    mask = diff.point(
        [255 if delta > _PIXEL_DELTA else 0 for delta in range(256)]
    )
    box = mask.getbbox()
    if box is not None:
        left, top, right, bottom = box
        if right - left <= _CARET_MAX_WIDTH and bottom - top <= _CARET_MAX_HEIGHT:
            return None
    return box


def wait_settled(
    hwnd: int | None = None,
    region: dict[str, int] | None = None,
    coord_space: str = "screen",
    quiet_ms: int = 250,
    timeout_ms: int = 5000,
    poll_ms: int = 60,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Wait until no visible pixels change (text carets aside) for quiet_ms.

    On timeout, last_change_rect is the screen area that was still changing.
    """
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
    prev_gray = prev_img.convert("L")
    last_change_rect: dict[str, int] | None = None
    frames_checked = 1
    quiet_since: float | None = None
    last_diff = 0.0

    if _background.is_enabled() and hwnd is not None and _wake.is_listening():
        _wake.present("watch", hwnd=int(hwnd))
    if _wake.is_listening():
        app = _wake.friendly_app_name(hwnd)
        _wake.emit_action(f"Wait for {app} to settle" if app else "Wait for screen to settle")
        _wake.present("wait", on=True)
    try:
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
                    "last_change_rect": last_change_rect,
                }

            # Once it looks still, a few more looks are enough to be sure.
            # And if it has been moving for a second, a video or animation is playing: look less often.
            if quiet_since is not None:
                pause = max(poll_s, quiet_s / 3)
            else:
                pause = poll_s if now - start < 1.0 else 2 * poll_s
            sleep_for = min(pause, deadline - now)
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

            cur_img, cur_rect = grab_image(hwnd=hwnd, region=region, coord_space=coord_space)
            cur_gray = cur_img.convert("L")
            frames_checked += 1

            box = changed_box(prev_gray, cur_gray)
            last_diff = thumbnail_diff(prev_gray, cur_gray) if box is not None else 0.0
            prev_gray = cur_gray
            if box is not None:
                last_change_rect = Rect(
                    cur_rect.x + box[0], cur_rect.y + box[1], box[2] - box[0], box[3] - box[1]
                ).to_dict()

            check_now = time.monotonic()
            if box is None:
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
    finally:
        _wake.present("wait", on=False)
