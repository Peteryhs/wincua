"""Text rendering and theme colours shared by Wake's status bar and annotation labels."""

from __future__ import annotations

import bisect
import os
import re
import struct
import unicodedata
import winreg
from collections import OrderedDict
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont

from .motion import clamp

_FONT_DIR = r"C:\Windows\Fonts"
_VAR_FONT = os.path.join(_FONT_DIR, "SegUIVar.ttf")
_FALLBACK_ORDER = (
    "segoeui.ttf",
    "seguisb.ttf",
    "seguisym.ttf",
    "seguiemj.ttf",
    "msyh.ttc",
    "YuGothR.ttc",
    "malgun.ttf",
    "Nirmala.ttc",
    "ebrima.ttf",
    "tahoma.ttf",
    "arial.ttf",
)

_WINDOWS_PATH_RE = re.compile(r"^[A-Za-z]:\\|^\\\\|^/")

@dataclass(frozen=True, slots=True)
class ThemeColors:
    panel: tuple[float, float, float]
    border: tuple[float, float, float, float]
    primary: tuple[float, float, float]
    secondary: tuple[float, float, float]


# The panel is opaque, so text contrast does not depend on the wallpaper.
_DARK = ThemeColors(
    panel=(0.106, 0.106, 0.114),
    border=(1.0, 1.0, 1.0, 0.11),
    primary=(0.965, 0.965, 0.970),
    secondary=(0.655, 0.655, 0.680),
)
_LIGHT = ThemeColors(
    panel=(0.995, 0.995, 1.0),
    border=(0.0, 0.0, 0.0, 0.10),
    primary=(0.105, 0.105, 0.115),
    secondary=(0.400, 0.400, 0.425),
)


def theme_colors(dark: bool) -> ThemeColors:
    return _DARK if dark else _LIGHT


def read_dark_theme() -> bool:
    """True when Windows apps use the dark theme; also on failure."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except OSError:
        return True


def _to_rgba255(rgb: tuple[float, float, float], alpha: int = 255) -> tuple[int, int, int, int]:
    return (
        int(round(clamp(rgb[0]) * 255.0)),
        int(round(clamp(rgb[1]) * 255.0)),
        int(round(clamp(rgb[2]) * 255.0)),
        int(clamp(alpha, 0, 255)),
    )


def _read_cmap_ranges(path: str) -> tuple[list[int], list[int]]:
    """Parse format 12/4 Unicode cmap ranges from a TTF/TTC file."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return [], []
    if len(data) < 12:
        return [], []
    sfnt = struct.unpack_from(">I", data, 0)[0]
    off = 0
    if sfnt == 0x74746366:  # ttcf
        if len(data) < 16:
            return [], []
        off = struct.unpack_from(">I", data, 12)[0]
    if off + 12 > len(data):
        return [], []
    num_tables = struct.unpack_from(">H", data, off + 4)[0]
    cmap_off = None
    for i in range(num_tables):
        pos = off + 12 + i * 16
        if pos + 16 > len(data):
            break
        tag, _, tbl_off, _ = struct.unpack_from(">4sIII", data, pos)
        if tag == b"cmap":
            cmap_off = tbl_off
            break
    if cmap_off is None or cmap_off + 4 > len(data):
        return [], []
    ntbl = struct.unpack_from(">H", data, cmap_off + 2)[0]
    f12 = None
    f4 = None
    for i in range(ntbl):
        pos = cmap_off + 4 + i * 8
        if pos + 8 > len(data):
            break
        pid, _eid, sub = struct.unpack_from(">HHI", data, pos)
        sub_off = cmap_off + sub
        if sub_off + 2 > len(data):
            continue
        fmt = struct.unpack_from(">H", data, sub_off)[0]
        if fmt == 12 and pid in (0, 3):
            f12 = sub_off
        elif fmt == 4 and pid in (0, 3) and f4 is None:
            f4 = sub_off

    pairs: list[tuple[int, int]] = []
    if f12 is not None and f12 + 16 <= len(data):
        ng = struct.unpack_from(">I", data, f12 + 12)[0]
        for i in range(ng):
            pos = f12 + 16 + i * 12
            if pos + 12 > len(data):
                break
            s, e, _ = struct.unpack_from(">III", data, pos)
            pairs.append((s, e))
    elif f4 is not None and f4 + 14 <= len(data):
        segx2 = struct.unpack_from(">H", data, f4 + 6)[0]
        n = segx2 // 2
        ends_off = f4 + 14
        starts_off = ends_off + segx2 + 2
        if starts_off + segx2 <= len(data):
            ends = struct.unpack_from(f">{n}H", data, ends_off)
            starts = struct.unpack_from(f">{n}H", data, starts_off)
            for s, e in zip(starts, ends):
                if s != 0xFFFF:
                    pairs.append((s, e))
    if not pairs:
        return [], []
    pairs.sort()
    starts_out: list[int] = []
    ends_out: list[int] = []
    for s, e in pairs:
        if starts_out and s <= ends_out[-1] + 1:
            if e > ends_out[-1]:
                ends_out[-1] = e
        else:
            starts_out.append(s)
            ends_out.append(e)
    return starts_out, ends_out


class _FontEntry:
    __slots__ = ("path", "is_variable", "is_emoji", "starts", "ends", "_loaded")

    def __init__(self, path: str, is_variable: bool = False, is_emoji: bool = False) -> None:
        self.path = path
        self.is_variable = is_variable
        self.is_emoji = is_emoji
        self.starts: list[int] | None = None
        self.ends: list[int] | None = None
        self._loaded = False

    def covers(self, cp: int) -> bool:
        if not self._loaded:
            self.starts, self.ends = _read_cmap_ranges(self.path)
            self._loaded = True
        if not self.starts or not self.ends:
            return False
        idx = bisect.bisect_right(self.starts, cp) - 1
        return idx >= 0 and cp <= self.ends[idx]


_FONT_ENTRIES: list[_FontEntry] | None = None
_PIL_FONT_CACHE: dict[tuple[str, int, int, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font_entries() -> list[_FontEntry]:
    global _FONT_ENTRIES
    if _FONT_ENTRIES is not None:
        return _FONT_ENTRIES
    entries: list[_FontEntry] = []
    if os.path.exists(_VAR_FONT):
        entries.append(_FontEntry(_VAR_FONT, is_variable=True))
    for name in _FALLBACK_ORDER:
        p = os.path.join(_FONT_DIR, name)
        if os.path.exists(p):
            entries.append(_FontEntry(p, is_emoji=(name == "seguiemj.ttf")))
    _FONT_ENTRIES = entries
    return entries


def _load_pil_font(
    entry: _FontEntry,
    size_px: int,
    weight: int = 400,
    optical_u: int = 12,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (entry.path, size_px, weight if entry.is_variable else 0, optical_u if entry.is_variable else 0)
    cached = _PIL_FONT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        font = ImageFont.truetype(entry.path, size_px)
        if entry.is_variable:
            try:
                font.set_variation_by_axes([clamp(weight, 300, 700), clamp(optical_u, 5, 36)])
            except (OSError, ValueError, AttributeError):
                pass
    except OSError:
        font = ImageFont.load_default()
    _PIL_FONT_CACHE[key] = font
    return font


def _pick_font_for_char(ch: str) -> _FontEntry | None:
    entries = _font_entries()
    if not entries:
        return None
    cp = ord(ch)
    if cp == 0xFE0F or cp == 0xFE0E or cp == 0x200D:
        return entries[0]
    # Prefer the emoji font for astral pictographs so colour glyphs are used.
    if cp >= 0x1F000 or 0x2600 <= cp <= 0x27BF:
        for e in entries:
            if e.is_emoji and e.covers(cp):
                return e
    for e in entries:
        if e.covers(cp):
            return e
    return entries[0]


def _reorder_rtl_runs(text: str) -> str:
    """Lightweight visual reorder for RTL segments when Pillow lacks libraqm."""
    if not any(unicodedata.bidirectional(c) in ("R", "AL") for c in text):
        return text
    # Split into runs of RTL vs non-RTL while keeping spaces inside contiguous RTL runs.
    n = len(text)
    classes = [unicodedata.bidirectional(c) for c in text]
    rtl_flags = [c in ("R", "AL") for c in classes]
    # Treat whitespace/punctuation flanked by RTL as RTL.
    for i, c in enumerate(classes):
        if c in ("WS", "ON", "CS", "ET", "ES"):
            left_rtl = i > 0 and rtl_flags[i - 1]
            right_rtl = False
            for j in range(i + 1, n):
                if classes[j] in ("WS", "ON", "CS", "ET", "ES"):
                    continue
                right_rtl = classes[j] in ("R", "AL")
                break
            if left_rtl and right_rtl:
                rtl_flags[i] = True
    out: list[str] = []
    i = 0
    while i < n:
        flag = rtl_flags[i]
        j = i + 1
        while j < n and rtl_flags[j] == flag:
            j += 1
        seg = text[i:j]
        out.append(seg[::-1] if flag else seg)
        i = j
    return "".join(out)


def _split_runs(text: str) -> list[tuple[str, _FontEntry | None]]:
    """Split text into contiguous runs sharing the same font entry."""
    runs: list[tuple[str, _FontEntry | None]] = []
    cur_entry: _FontEntry | None = None
    cur_chars: list[str] = []
    for ch in text:
        if ch in ("\u200d", "\ufe0f", "\ufe0e"):
            if cur_chars:
                cur_chars.append(ch)
            continue
        entry = _pick_font_for_char(ch)
        if cur_chars and entry is cur_entry:
            cur_chars.append(ch)
        else:
            if cur_chars:
                runs.append(("".join(cur_chars), cur_entry))
            cur_entry = entry
            cur_chars = [ch]
    if cur_chars:
        runs.append(("".join(cur_chars), cur_entry))
    return runs


def _measure_runs(
    draw: ImageDraw.ImageDraw,
    runs: list[tuple[str, _FontEntry | None]],
    size_px: int,
    weight: int,
    optical_u: int,
) -> tuple[float, int, int]:
    total_w = 0.0
    ascent = int(round(size_px * 0.85))
    descent = int(round(size_px * 0.25))
    for seg, entry in runs:
        if entry is None:
            font = ImageFont.load_default()
        else:
            font = _load_pil_font(entry, size_px, weight, optical_u)
        if hasattr(font, "getmetrics"):
            try:
                a, d = font.getmetrics()
                if entry is not None and not entry.is_emoji:
                    ascent = max(ascent, a)
                    descent = max(descent, d)
            except OSError:
                pass
        try:
            adv = draw.textlength(seg, font=font)
        except Exception:
            bb = draw.textbbox((0, 0), seg, font=font)
            adv = float(bb[2] - bb[0])
        total_w += adv
    return total_w, ascent, descent


def _draw_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    baseline_y: float,
    runs: list[tuple[str, _FontEntry | None]],
    size_px: int,
    weight: int,
    optical_u: int,
    fill: tuple[int, int, int, int],
) -> None:
    cur_x = x
    for seg, entry in runs:
        if entry is None:
            font = ImageFont.load_default()
            draw.text((cur_x, baseline_y), seg, font=font, fill=fill, anchor="ls")
            cur_x += draw.textlength(seg, font=font)
            continue
        font = _load_pil_font(entry, size_px, weight, optical_u)
        if entry.is_emoji:
            try:
                draw.text((cur_x, baseline_y), seg, font=font, fill=fill, anchor="ls", embedded_color=True)
            except Exception:
                draw.text((cur_x, baseline_y), seg, font=font, fill=fill, anchor="ls")
        else:
            draw.text((cur_x, baseline_y), seg, font=font, fill=fill, anchor="ls")
        try:
            cur_x += draw.textlength(seg, font=font)
        except Exception:
            bb = draw.textbbox((0, 0), seg, font=font)
            cur_x += float(bb[2] - bb[0])


def looks_like_path(text: str) -> bool:
    return bool(_WINDOWS_PATH_RE.match(text.strip()))


def truncate_text(
    text: str,
    max_width_px: float,
    size_px: int,
    weight: int = 400,
    optical_u: int = 12,
) -> str:
    """Shorten text to fit max_width_px: middle ellipsis for paths, end ellipsis otherwise."""
    text = text.replace("\u2014", "-").replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return ""
    scratch = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    draw = ImageDraw.Draw(scratch)

    def width_of(s: str) -> float:
        w, _, _ = _measure_runs(draw, _split_runs(s), size_px, weight, optical_u)
        return w

    if width_of(text) <= max_width_px:
        return text

    ell = "..."
    if width_of(ell) >= max_width_px:
        return ell

    if looks_like_path(text):
        lo, hi = 1, len(text) - 1
        best = ell
        while lo <= hi:
            mid = (lo + hi) // 2
            left_n = max(1, (mid * 4) // 10)
            right_n = max(1, mid - left_n)
            cand = text[:left_n] + ell + text[-right_n:]
            if width_of(cand) <= max_width_px:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    lo, hi = 1, len(text) - 1
    best = ell
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = text[:mid].rstrip() + ell
        if width_of(cand) <= max_width_px:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def wrap_text(text: str, max_width_u: float, *, size_u: float, scale: float, weight: int = 400) -> list[str]:
    """Break text into lines no wider than max_width_u, keeping its own line breaks."""
    s = clamp(scale, 0.75, 4.0)
    size_px = max(8, int(round(size_u * s)))
    optical_u = int(round(clamp(size_u, 5.0, 36.0)))
    draw = ImageDraw.Draw(Image.new("RGBA", (8, 8)))

    def fits(line: str) -> bool:
        return _measure_runs(draw, _split_runs(line), size_px, weight, optical_u)[0] <= max_width_u * s

    lines: list[str] = []
    for paragraph in text.replace("\u2014", "-").splitlines():
        line = ""
        for word in paragraph.split():
            joined = f"{line} {word}".strip()
            if line and not fits(joined):
                lines.append(line)
                joined = word
            while not fits(joined) and len(joined) > 1:  # one very long word
                end = next(i for i in range(len(joined) - 1, 0, -1) if i == 1 or fits(joined[:i]))
                lines.append(joined[:end])
                joined = joined[end:]
            line = joined
        lines.append(line)
    return lines or [""]


def render_text_sprite(
    text: str,
    *,
    size_u: float,
    scale: float,
    weight: int,
    color: tuple[float, float, float],
    max_width_u: float = 520.0,
) -> Image.Image:
    """Render a crisp single line of text at monitor scale with transparent background."""
    s = clamp(scale, 0.75, 4.0)
    size_px = max(8, int(round(size_u * s)))
    optical_u = int(round(clamp(size_u, 5.0, 36.0)))
    max_w_px = max(32.0, max_width_u * s)

    clean = truncate_text(text, max_w_px, size_px, weight, optical_u)
    visual = _reorder_rtl_runs(clean)
    runs = _split_runs(visual)

    scratch = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scratch)
    total_w, ascent, descent = _measure_runs(sd, runs, size_px, weight, optical_u)

    pad_x = max(2, int(round(2.0 * s)))
    pad_y = max(2, int(round(2.0 * s)))
    w = max(1, int(math_ceil(total_w)) + pad_x * 2)
    h = max(1, ascent + descent + pad_y * 2)

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_runs(draw, float(pad_x), float(pad_y + ascent), runs, size_px, weight, optical_u, _to_rgba255(color))
    return img


def math_ceil(x: float) -> int:
    i = int(x)
    return i if x <= i else i + 1


class SpriteCache:
    """LRU cache of rendered PIL images that records new uploads and evictions."""

    def __init__(self, max_items: int = 128) -> None:
        self._max_items = max_items
        self._entries: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self._pending: dict[str, Image.Image | None] = {}

    def get_text(
        self,
        text: str,
        *,
        size_u: float,
        scale: float,
        weight: int,
        color: tuple[float, float, float],
        max_width_u: float = 520.0,
    ) -> tuple[str, int, int]:
        scale_q = round(clamp(scale, 0.75, 4.0), 2)
        col_q = (round(color[0], 3), round(color[1], 3), round(color[2], 3))
        key = f"txt|{scale_q}|{size_u:.1f}|{weight}|{max_width_u:.0f}|{col_q[0]},{col_q[1]},{col_q[2]}|{text}"
        dims = self._entries.get(key)
        if dims is not None:
            self._entries.move_to_end(key)
            return key, dims[0], dims[1]
        img = render_text_sprite(
            text,
            size_u=size_u,
            scale=scale_q,
            weight=weight,
            color=color,
            max_width_u=max_width_u,
        )
        self._put(key, img)
        return key, img.width, img.height

    def _put(self, key: str, img: Image.Image) -> None:
        self._entries[key] = (img.width, img.height)
        self._entries.move_to_end(key)
        self._pending[key] = img
        while len(self._entries) > self._max_items:
            old_key, _ = self._entries.popitem(last=False)
            self._pending[old_key] = None

    def take_pending(self) -> dict[str, Image.Image | None]:
        if not self._pending:
            return {}
        out = self._pending
        self._pending = {}
        return out
