"""D3D11 renderer and offscreen reference path for Wake."""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import struct
import time
from pathlib import Path

from PIL import Image

from . import gpu
from .model import ACT, Cursor, Edge, Frame, Glint, Monitor, Panel, Rim, Sprite, Trail, Wave

_HLSL_PATH = Path(__file__).with_name("wake.hlsl")

_MAX_WAVES = 32
_MAX_RIMS = 16
_MAX_CURSORS = 8
_MAX_EDGES = 256
_MAX_GLINTS = 256
_MAX_PANELS = 8
_MAX_TRAIL_SEGS = 128

_ZERO_F4 = (ctypes.c_float * 4)(0.0, 0.0, 0.0, 0.0)
_NULL_SRV = (ctypes.c_void_p * 1)(None)
_NULL_RTV = (ctypes.c_void_p * 1)(None)


def _cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or "."
    return Path(base) / "wincua" / "wake_shader_cache"


def _load_or_compile(source: bytes, digest: str, entry: str, target: str) -> bytes:
    cache_file = _cache_dir() / f"{digest}_{entry}_{target}.dxbc"
    try:
        if cache_file.is_file():
            data = cache_file.read_bytes()
            if data:
                return data
    except OSError:
        pass
    t0 = time.perf_counter()
    bytecode = gpu.compile_hlsl(source, entry, target, str(_HLSL_PATH))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_ms > 100.0:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_bytes(bytecode)
        except OSError:
            pass
    return bytecode


class _Shaders:
    def __init__(self, dev: gpu.Device) -> None:
        source = _HLSL_PATH.read_bytes()
        digest = hashlib.sha256(source).hexdigest()[:16]
        self.vs_rect = dev.create_vs(_load_or_compile(source, digest, "vs_rect", "vs_5_0"))
        self.vs_wave = dev.create_vs(_load_or_compile(source, digest, "vs_wave", "vs_5_0"))
        self.ps_wave_accum = dev.create_ps(_load_or_compile(source, digest, "ps_wave_accum", "ps_5_0"))
        self.ps_wave_resolve = dev.create_ps(_load_or_compile(source, digest, "ps_wave_resolve", "ps_5_0"))
        self.vs_rim = dev.create_vs(_load_or_compile(source, digest, "vs_rim", "vs_5_0"))
        self.ps_rim_accum = dev.create_ps(_load_or_compile(source, digest, "ps_rim_accum", "ps_5_0"))
        self.ps_rim = dev.create_ps(_load_or_compile(source, digest, "ps_rim", "ps_5_0"))
        self.vs_cursor = dev.create_vs(_load_or_compile(source, digest, "vs_cursor", "vs_5_0"))
        self.ps_cursor = dev.create_ps(_load_or_compile(source, digest, "ps_cursor", "ps_5_0"))
        self.vs_edge = dev.create_vs(_load_or_compile(source, digest, "vs_edge", "vs_5_0"))
        self.ps_edge = dev.create_ps(_load_or_compile(source, digest, "ps_edge", "ps_5_0"))
        self.vs_glint = dev.create_vs(_load_or_compile(source, digest, "vs_glint", "vs_5_0"))
        self.ps_glint = dev.create_ps(_load_or_compile(source, digest, "ps_glint", "ps_5_0"))
        self.vs_trail = dev.create_vs(_load_or_compile(source, digest, "vs_trail", "vs_5_0"))
        self.ps_trail = dev.create_ps(_load_or_compile(source, digest, "ps_trail", "ps_5_0"))
        self.vs_panel = dev.create_vs(_load_or_compile(source, digest, "vs_panel", "vs_5_0"))
        self.ps_panel = dev.create_ps(_load_or_compile(source, digest, "ps_panel", "ps_5_0"))
        self.vs_sprite = dev.create_vs(_load_or_compile(source, digest, "vs_sprite", "vs_5_0"))
        self.ps_sprite = dev.create_ps(_load_or_compile(source, digest, "ps_sprite", "ps_5_0"))

    def close(self) -> None:
        for name in (
            "vs_rect", "vs_wave", "ps_wave_accum", "ps_wave_resolve",
            "vs_rim", "ps_rim_accum", "ps_rim", "vs_cursor", "ps_cursor", "vs_edge", "ps_edge", "vs_glint", "ps_glint",
            "vs_trail", "ps_trail", "vs_panel", "ps_panel", "vs_sprite", "ps_sprite",
        ):
            gpu.release(getattr(self, name, None))


class _Pipeline:
    """Shared D3D11 pipeline state, buffers, and scratch textures for a target size."""

    def __init__(self, dev: gpu.Device, width: int, height: int, *, shaders: _Shaders | None = None) -> None:
        self.dev = dev
        self.width = width
        self.height = height
        self._owns_shaders = shaders is None
        self.shaders = shaders if shaders is not None else _Shaders(dev)
        self.sampler = dev.create_sampler()
        self.blend_premul = dev.create_blend_state(enable=True, src=gpu.D3D11_BLEND_ONE, dst=gpu.D3D11_BLEND_INV_SRC_ALPHA)
        self.blend_add = dev.create_blend_state(enable=True, src=gpu.D3D11_BLEND_ONE, dst=gpu.D3D11_BLEND_ONE)

        self.cb_globals = dev.create_buffer(48, gpu.D3D11_BIND_CONSTANT_BUFFER)
        self.cb_rect = dev.create_buffer(16, gpu.D3D11_BIND_CONSTANT_BUFFER)
        self.cb_wave_tint = dev.create_buffer(16, gpu.D3D11_BIND_CONSTANT_BUFFER)
        self.cb_sprite = dev.create_buffer(32, gpu.D3D11_BIND_CONSTANT_BUFFER)
        self.cb_trail = dev.create_buffer(48, gpu.D3D11_BIND_CONSTANT_BUFFER)

        # Structured buffer for waves: 3 float4 = 48 bytes each
        self.wave_raw = bytearray(_MAX_WAVES * 48)
        self.buf_waves = dev.create_buffer(
            _MAX_WAVES * 48, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=48,
        )
        self.srv_waves = dev.create_buffer_srv(self.buf_waves, _MAX_WAVES)

        # Structured buffer for rims: 5 float4 = 80 bytes each
        self.rim_raw = bytearray(_MAX_RIMS * 80)
        self.buf_rims = dev.create_buffer(
            _MAX_RIMS * 80, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=80,
        )
        self.srv_rims = dev.create_buffer_srv(self.buf_rims, _MAX_RIMS)

        # Structured buffer for cursors: 4 float4 = 64 bytes each
        self.cursor_raw = bytearray(_MAX_CURSORS * 64)
        self.buf_cursors = dev.create_buffer(
            _MAX_CURSORS * 64, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=64,
        )
        self.srv_cursors = dev.create_buffer_srv(self.buf_cursors, _MAX_CURSORS)

        # Structured buffer for edges: 4 float4 = 64 bytes each
        self.edge_raw = bytearray(_MAX_EDGES * 64)
        self.buf_edges = dev.create_buffer(
            _MAX_EDGES * 64, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=64,
        )
        self.srv_edges = dev.create_buffer_srv(self.buf_edges, _MAX_EDGES)

        # Structured buffer for glints: 3 float4 = 48 bytes each
        self.glint_raw = bytearray(_MAX_GLINTS * 48)
        self.buf_glints = dev.create_buffer(
            _MAX_GLINTS * 48, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=48,
        )
        self.srv_glints = dev.create_buffer_srv(self.buf_glints, _MAX_GLINTS)

        # Structured buffer for trail segments: 2 float4 = 32 bytes each
        self.trail_raw = bytearray(_MAX_TRAIL_SEGS * 32)
        self.buf_trails = dev.create_buffer(
            _MAX_TRAIL_SEGS * 32, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=32,
        )
        self.srv_trails = dev.create_buffer_srv(self.buf_trails, _MAX_TRAIL_SEGS)

        # Structured buffer for panels: 4 float4 = 64 bytes each
        self.panel_raw = bytearray(_MAX_PANELS * 64)
        self.buf_panels = dev.create_buffer(
            _MAX_PANELS * 64, gpu.D3D11_BIND_SHADER_RESOURCE,
            misc_flags=gpu.D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, stride=64,
        )
        self.srv_panels = dev.create_buffer_srv(self.buf_panels, _MAX_PANELS)

        self._cb_sprite_buf = bytearray(32)
        self._cb_trail_buf = bytearray(48)

        # Displacement accumulation buffer
        self.tex_disp = dev.create_texture2d(
            width, height, gpu.DXGI_FORMAT_R16G16B16A16_FLOAT,
            bind_flags=gpu.D3D11_BIND_RENDER_TARGET | gpu.D3D11_BIND_SHADER_RESOURCE,
        )
        self.rtv_disp = dev.create_rtv(self.tex_disp)
        self.srv_disp = dev.create_srv(self.tex_disp)

        self._vp = gpu.D3D11_VIEWPORT(0.0, 0.0, float(width), float(height), 0.0, 1.0)
        self._cb_globals_buf = bytearray(48)
        self._cb_rect_buf = bytearray(16)
        self._cb_tint_buf = bytearray(16)

        self._arr_cb0 = (ctypes.c_void_p * 1)(self.cb_globals)
        self._arr_cb1 = (ctypes.c_void_p * 1)(self.cb_rect)
        self._arr_cb2 = (ctypes.c_void_p * 1)(self.cb_wave_tint)
        self._arr_cb4 = (ctypes.c_void_p * 1)(self.cb_sprite)
        self._arr_cb5 = (ctypes.c_void_p * 1)(self.cb_trail)
        self._arr_samp = (ctypes.c_void_p * 1)(self.sampler)
        self._arr_disp_srv = (ctypes.c_void_p * 1)(self.srv_disp)
        self._arr_disp_rtv = (ctypes.c_void_p * 1)(self.rtv_disp)
        self._arr_wave_srv = (ctypes.c_void_p * 1)(self.srv_waves)
        self._arr_rim_srv = (ctypes.c_void_p * 1)(self.srv_rims)
        self._arr_cursor_srv = (ctypes.c_void_p * 1)(self.srv_cursors)
        self._arr_edge_srv = (ctypes.c_void_p * 1)(self.srv_edges)
        self._arr_glint_srv = (ctypes.c_void_p * 1)(self.srv_glints)
        self._arr_trail_srv = (ctypes.c_void_p * 1)(self.srv_trails)
        self._arr_panel_srv = (ctypes.c_void_p * 1)(self.srv_panels)

    def _set_globals(self, ox: float, oy: float, has_backdrop: bool) -> None:
        w, h = float(self.width), float(self.height)
        struct.pack_into(
            "<8f4f", self._cb_globals_buf, 0,
            w, h, 1.0 / w, 1.0 / h,
            ox, oy, 1.0 if has_backdrop else 0.0, 0.0,
            0.0, 0.0, 0.0, 0.0,
        )
        self.dev.write_dynamic(self.cb_globals, self._cb_globals_buf)

    def _set_rect(self, l: float, t: float, r: float, b: float) -> None:
        struct.pack_into("<4f", self._cb_rect_buf, 0, l, t, r, b)
        self.dev.write_dynamic(self.cb_rect, self._cb_rect_buf)

    def draw_frame(
        self, frame: Frame, rtv_out: ctypes.c_void_p, backdrop_srv: ctypes.c_void_p | None,
        ox: float, oy: float,
        sprites: dict[str, tuple[ctypes.c_void_p, ctypes.c_void_p]] | None = None,
    ) -> None:
        dev = self.dev
        ctx = dev.context
        has_bg = backdrop_srv is not None
        self._set_globals(ox, oy, has_bg)

        dev.ctx_ia_set_layout(ctx, None)
        dev.ctx_ia_set_topo(ctx, gpu.D3D11_PRIMITIVE_TOPOLOGY_TRIANGLESTRIP)
        dev.ctx_rs_set_vp(ctx, 1, ctypes.byref(self._vp))
        dev.ctx_vs_set_cb(ctx, 0, 1, self._arr_cb0)
        dev.ctx_ps_set_cb(ctx, 0, 1, self._arr_cb0)
        dev.ctx_ps_set_sampler(ctx, 0, 1, self._arr_samp)

        arr_out = (ctypes.c_void_p * 1)(rtv_out)
        dev.ctx_clear_rtv(ctx, rtv_out, _ZERO_F4)

        rims = self._load_rims(frame.rims, ox, oy)
        bent_rims = rims if any(r.bend or r.ripple for r in frame.rims) else 0
        if frame.waves or bent_rims:
            self._draw_waves(frame.waves, bent_rims, arr_out, backdrop_srv, ox, oy)
        if rims:
            self._draw_rims(rims, arr_out)
        if frame.trails:
            self._draw_trails(frame.trails, arr_out, ox, oy)
        if frame.glints:
            self._draw_glints(frame.glints, arr_out, ox, oy)
        if frame.edges:
            self._draw_edges(frame.edges, arr_out, ox, oy)
        if frame.panels:
            self._draw_panels(frame.panels, arr_out, ox, oy)
        if frame.top_glints:
            self._draw_glints(frame.top_glints, arr_out, ox, oy)
        if frame.top_edges:
            self._draw_edges(frame.top_edges, arr_out, ox, oy)
        if frame.sprites and sprites:
            self._draw_sprites(frame.sprites, sprites, arr_out, ox, oy)
        if frame.cursors:
            self._draw_cursors(frame.cursors, arr_out, ox, oy)

    def _load_rims(self, rims: list[Rim], ox: float, oy: float) -> int:
        """Upload the rims that lie on this target and return how many there are."""
        count = 0
        buf = self.rim_raw
        for r in rims:
            x, y, w, h = r.rect[0] - ox, r.rect[1] - oy, r.rect[2], r.rect[3]
            if count >= _MAX_RIMS or r.light <= 0.002 or r.depth < 1.0:
                continue
            if x >= self.width or y >= self.height or x + w <= 0.0 or y + h <= 0.0:
                continue
            struct.pack_into(
                "<20f", buf, count * 80,
                x, y, w, h,
                *r.color, r.light,
                *r.outer, r.outer_light,
                r.x - ox, r.y - oy, r.radius, r.feather,
                r.depth, r.bend, r.ripple, 0.0,
            )
            count += 1
        if count:
            self.dev.write_dynamic(self.buf_rims, buf, count * 80)
        return count

    def _bind_rims(self, pixel_shader: ctypes.c_void_p) -> None:
        dev = self.dev
        dev.ctx_vs_set_shader(dev.context, self.shaders.vs_rim, None, 0)
        dev.ctx_vs_set_srv(dev.context, 8, 1, self._arr_rim_srv)
        dev.ctx_ps_set_shader(dev.context, pixel_shader, None, 0)
        dev.ctx_ps_set_srv(dev.context, 8, 1, self._arr_rim_srv)

    def _draw_rims(self, count: int, arr_out) -> None:
        dev = self.dev
        dev.ctx_om_set_rt(dev.context, 1, arr_out, None)
        dev.ctx_om_set_blend(dev.context, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        self._bind_rims(self.shaders.ps_rim)
        dev.ctx_draw_instanced(dev.context, 4, count * 4, 0, 0)

    def _draw_waves(
        self, waves: list[Wave], bent_rims: int, arr_out, backdrop_srv: ctypes.c_void_p | None,
        ox: float, oy: float,
    ) -> None:
        dev = self.dev
        ctx = dev.context
        W, H = float(self.width), float(self.height)
        count = 0
        min_x, min_y, max_x, max_y = W, H, 0.0, 0.0
        sum_r = sum_g = sum_b = sum_w = 0.0
        buf = self.wave_raw

        for w in waves:
            if count >= _MAX_WAVES:
                break
            if w.bend == 0.0 and w.light <= 0.0:
                continue
            lx, ly = w.x - ox, w.y - oy
            reach = w.radius + w.width * 0.5 + 4.0
            bmin_x = max(0.0, lx - reach)
            bmin_y = max(0.0, ly - reach)
            bmax_x = min(W, lx + reach)
            bmax_y = min(H, ly + reach)
            if bmax_x <= bmin_x or bmax_y <= bmin_y:
                continue
            min_x = min(min_x, bmin_x)
            min_y = min(min_y, bmin_y)
            max_x = max(max_x, bmax_x)
            max_y = max(max_y, bmax_y)
            crgb = w.color
            struct.pack_into(
                "<12f", buf, count * 48,
                lx, ly, w.radius, w.width,
                w.bend, w.light, 0.0, 0.0,
                crgb[0], crgb[1], crgb[2], 0.0,
            )
            weight = max(w.light, 0.01)
            sum_r += crgb[0] * weight
            sum_g += crgb[1] * weight
            sum_b += crgb[2] * weight
            sum_w += weight
            count += 1

        if count == 0 and bent_rims == 0:
            return

        if count:
            dev.write_dynamic(self.buf_waves, buf, count * 48)
        if sum_w > 0.0:
            struct.pack_into("<4f", self._cb_tint_buf, 0, sum_r / sum_w, sum_g / sum_w, sum_b / sum_w, 1.0)
        else:
            struct.pack_into("<4f", self._cb_tint_buf, 0, *ACT, 1.0)
        dev.write_dynamic(self.cb_wave_tint, self._cb_tint_buf)

        # Pass 1: accumulate displacement and light additively into tex_disp
        dev.ctx_om_set_rt(ctx, 1, self._arr_disp_rtv, None)
        dev.ctx_clear_rtv(ctx, self.rtv_disp, _ZERO_F4)
        dev.ctx_om_set_blend(ctx, self.blend_add, _ZERO_F4, 0xFFFFFFFF)
        if count:
            dev.ctx_vs_set_shader(ctx, self.shaders.vs_wave, None, 0)
            dev.ctx_vs_set_srv(ctx, 2, 1, self._arr_wave_srv)
            dev.ctx_ps_set_shader(ctx, self.shaders.ps_wave_accum, None, 0)
            dev.ctx_ps_set_srv(ctx, 2, 1, self._arr_wave_srv)
            dev.ctx_draw_instanced(ctx, 4, count, 0, 0)
        if bent_rims:
            self._bind_rims(self.shaders.ps_rim_accum)
            dev.ctx_draw_instanced(ctx, 4, bent_rims * 4, 0, 0)

        # Pass 2: resolve summed displacement over only the area it touches
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        if count:
            self._set_rect(*((0.0, 0.0, W, H) if bent_rims else (min_x, min_y, max_x, max_y)))
            dev.ctx_vs_set_shader(ctx, self.shaders.vs_rect, None, 0)
            dev.ctx_vs_set_cb(ctx, 1, 1, self._arr_cb1)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_wave_resolve, None, 0)
        dev.ctx_ps_set_cb(ctx, 2, 1, self._arr_cb2)
        bg_arr = (ctypes.c_void_p * 1)(backdrop_srv) if backdrop_srv else _NULL_SRV
        dev.ctx_ps_set_srv(ctx, 0, 1, bg_arr)
        dev.ctx_ps_set_srv(ctx, 1, 1, self._arr_disp_srv)
        if count:
            dev.ctx_draw(ctx, 4, 0)
        else:
            dev.ctx_draw_instanced(ctx, 4, bent_rims * 4, 0, 0)
        dev.ctx_ps_set_srv(ctx, 0, 1, _NULL_SRV)
        dev.ctx_ps_set_srv(ctx, 1, 1, _NULL_SRV)

    def _draw_cursors(self, cursors: list[Cursor], arr_out, ox: float, oy: float) -> None:
        dev = self.dev
        ctx = dev.context
        count = 0
        buf = self.cursor_raw
        for c in cursors[:_MAX_CURSORS]:
            if c.opacity <= 0.001:
                continue
            struct.pack_into(
                "<16f", buf, count * 64,
                c.x - ox, c.y - oy, c.size, c.opacity,
                c.lean, c.press, c.caret, c.wheel,
                c.wheel_angle, c.wheel_pos, c.busy, c.spin,
                *c.color, 0.0,
            )
            count += 1
        if count == 0:
            return
        dev.write_dynamic(self.buf_cursors, buf, count * 64)
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        dev.ctx_vs_set_shader(ctx, self.shaders.vs_cursor, None, 0)
        dev.ctx_vs_set_srv(ctx, 3, 1, self._arr_cursor_srv)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_cursor, None, 0)
        dev.ctx_ps_set_srv(ctx, 3, 1, self._arr_cursor_srv)
        dev.ctx_draw_instanced(ctx, 4, count, 0, 0)

    def _draw_edges(self, edges: list[Edge], arr_out, ox: float, oy: float) -> None:
        dev = self.dev
        ctx = dev.context
        count = 0
        buf = self.edge_raw
        for e in edges:
            if count >= _MAX_EDGES:
                break
            if e.opacity <= 0.001 or e.progress <= 0.001:
                continue
            ex, ey, ew, eh = e.rect
            cr, cg, cb = e.color
            struct.pack_into(
                "<16f", buf, count * 64,
                ex - ox, ey - oy, ew, eh,
                e.radius, e.thickness, e.progress, e.start,
                cr, cg, cb, e.opacity,
                e.bloom, e.corners, 0.0, 0.0,
            )
            count += 1
        if count == 0:
            return
        dev.write_dynamic(self.buf_edges, buf, count * 64)
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        dev.ctx_vs_set_shader(ctx, self.shaders.vs_edge, None, 0)
        dev.ctx_vs_set_srv(ctx, 4, 1, self._arr_edge_srv)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_edge, None, 0)
        dev.ctx_ps_set_srv(ctx, 4, 1, self._arr_edge_srv)
        dev.ctx_draw_instanced(ctx, 4, count, 0, 0)

    def _draw_glints(self, glints: list[Glint], arr_out, ox: float, oy: float) -> None:
        dev = self.dev
        ctx = dev.context
        count = 0
        buf = self.glint_raw
        for g in glints:
            if count >= _MAX_GLINTS:
                break
            if g.opacity <= 0.001:
                continue
            gx, gy, gw, gh = g.rect
            cr, cg, cb = g.color
            struct.pack_into(
                "<12f", buf, count * 48,
                gx - ox, gy - oy, gw, gh,
                cr, cg, cb, g.opacity,
                g.radius, 0.0, 0.0, 0.0,
            )
            count += 1
        if count == 0:
            return
        dev.write_dynamic(self.buf_glints, buf, count * 48)
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        dev.ctx_vs_set_shader(ctx, self.shaders.vs_glint, None, 0)
        dev.ctx_vs_set_srv(ctx, 5, 1, self._arr_glint_srv)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_glint, None, 0)
        dev.ctx_ps_set_srv(ctx, 5, 1, self._arr_glint_srv)
        dev.ctx_draw_instanced(ctx, 4, count, 0, 0)

    def _draw_trails(self, trails: list[Trail], arr_out, ox: float, oy: float) -> None:
        dev = self.dev
        ctx = dev.context
        count = 0
        buf = self.trail_raw
        batches: list[tuple[float, ...]] = []
        for tr in trails:
            pts = [(x - ox, y - oy) for x, y in tr.points[: _MAX_TRAIL_SEGS - count + 1]]
            if len(pts) < 2 or tr.opacity <= 0.001:
                continue
            # Taper by length, not by point, so uneven spacing never shows in the shape.
            along = [0.0]
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                along.append(along[-1] + math.hypot(bx - ax, by - ay))
            total = along[-1]
            if total <= 0.01:
                continue
            start = count
            half = max(tr.width * 0.5, 0.5)
            shares = [d / total for d in along]
            radii = [half * (tr.tail + (1.0 - tr.tail) * u) for u in shares]
            for i in range(len(pts) - 1):
                struct.pack_into(
                    "<8f", buf, count * 32, *pts[i], *pts[i + 1], radii[i], radii[i + 1], shares[i], shares[i + 1]
                )
                count += 1
            xs, ys, pad = [p[0] for p in pts], [p[1] for p in pts], half + 2.0
            batches.append((
                min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad,
                float(start), float(count - start), tr.opacity, tr.tail,
                *tr.color, 0.0,
            ))
        if count == 0:
            return
        dev.write_dynamic(self.buf_trails, buf, count * 32)
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        dev.ctx_vs_set_shader(ctx, self.shaders.vs_trail, None, 0)
        dev.ctx_vs_set_cb(ctx, 5, 1, self._arr_cb5)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_trail, None, 0)
        dev.ctx_ps_set_cb(ctx, 5, 1, self._arr_cb5)
        dev.ctx_ps_set_srv(ctx, 6, 1, self._arr_trail_srv)
        for batch in batches:
            struct.pack_into("<12f", self._cb_trail_buf, 0, *batch)
            dev.write_dynamic(self.cb_trail, self._cb_trail_buf)
            dev.ctx_draw(ctx, 4, 0)

    def _draw_panels(self, panels: list[Panel], arr_out, ox: float, oy: float) -> None:
        dev = self.dev
        ctx = dev.context
        count = 0
        buf = self.panel_raw
        for p in panels[:_MAX_PANELS]:
            if p.opacity <= 0.001:
                continue
            px, py, pw, ph = p.rect
            struct.pack_into(
                "<16f", buf, count * 64,
                px - ox, py - oy, pw, ph,
                *p.fill, p.opacity,
                *p.border,
                p.radius, 0.0, 0.0, 0.0,
            )
            count += 1
        if count == 0:
            return
        dev.write_dynamic(self.buf_panels, buf, count * 64)
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        dev.ctx_vs_set_shader(ctx, self.shaders.vs_panel, None, 0)
        dev.ctx_vs_set_srv(ctx, 7, 1, self._arr_panel_srv)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_panel, None, 0)
        dev.ctx_ps_set_srv(ctx, 7, 1, self._arr_panel_srv)
        dev.ctx_draw_instanced(ctx, 4, count, 0, 0)

    def _draw_sprites(
        self, sprites: list[Sprite],
        tex_map: dict[str, tuple[ctypes.c_void_p, ctypes.c_void_p]],
        arr_out, ox: float, oy: float,
    ) -> None:
        dev = self.dev
        ctx = dev.context
        dev.ctx_om_set_rt(ctx, 1, arr_out, None)
        dev.ctx_om_set_blend(ctx, self.blend_premul, _ZERO_F4, 0xFFFFFFFF)
        dev.ctx_vs_set_shader(ctx, self.shaders.vs_sprite, None, 0)
        dev.ctx_vs_set_cb(ctx, 4, 1, self._arr_cb4)
        dev.ctx_ps_set_shader(ctx, self.shaders.ps_sprite, None, 0)
        dev.ctx_ps_set_cb(ctx, 4, 1, self._arr_cb4)
        for sp in sprites:
            if sp.opacity <= 0.001:
                continue
            entry = tex_map.get(sp.image)
            if entry is None:
                continue
            sx, sy, sw, sh = sp.rect
            struct.pack_into("<8f", self._cb_sprite_buf, 0, sx - ox, sy - oy, sw, sh, sp.opacity, 0.0, 0.0, 0.0)
            dev.write_dynamic(self.cb_sprite, self._cb_sprite_buf)
            srv_arr = (ctypes.c_void_p * 1)(entry[1])
            dev.ctx_ps_set_srv(ctx, 1, 1, srv_arr)
            dev.ctx_draw(ctx, 4, 0)
        dev.ctx_ps_set_srv(ctx, 1, 1, _NULL_SRV)

    def close(self) -> None:
        gpu.release(self.srv_panels)
        gpu.release(self.buf_panels)
        gpu.release(self.srv_trails)
        gpu.release(self.buf_trails)
        gpu.release(self.cb_trail)
        gpu.release(self.cb_sprite)
        gpu.release(self.srv_glints)
        gpu.release(self.buf_glints)
        gpu.release(self.srv_edges)
        gpu.release(self.buf_edges)
        gpu.release(self.srv_rims)
        gpu.release(self.buf_rims)
        gpu.release(self.srv_cursors)
        gpu.release(self.buf_cursors)
        gpu.release(self.srv_disp)
        gpu.release(self.rtv_disp)
        gpu.release(self.tex_disp)
        gpu.release(self.srv_waves)
        gpu.release(self.buf_waves)
        gpu.release(self.cb_wave_tint)
        gpu.release(self.cb_rect)
        gpu.release(self.cb_globals)
        gpu.release(self.blend_add)
        gpu.release(self.blend_premul)
        gpu.release(self.sampler)
        if self._owns_shaders:
            self.shaders.close()


def _pil_to_bgra(img: Image.Image) -> tuple[bytes, int, int]:
    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
    return bgra, rgba.width, rgba.height


def _bgra_to_rgba_pil(data: bytes, w: int, h: int) -> Image.Image:
    im = Image.frombytes("RGBA", (w, h), data)
    b, g, r, a = im.split()
    return Image.merge("RGBA", (r, g, b, a))


def _premultiply_bgra(im: Image.Image) -> tuple[bytes, int, int]:
    sp_bgra, sw, sh = _pil_to_bgra(im)
    ba = bytearray(sp_bgra)
    for i in range(0, len(ba), 4):
        a = ba[i + 3]
        if a < 255:
            ba[i] = (ba[i] * a + 127) // 255
            ba[i + 1] = (ba[i + 1] * a + 127) // 255
            ba[i + 2] = (ba[i + 2] * a + 127) // 255
    return bytes(ba), sw, sh


class Renderer:
    """Live multi-monitor D3D11 + DirectComposition renderer for Wake."""

    def __init__(self, monitors: list[Monitor], *, hidden_from_capture: bool = True) -> None:
        if not monitors:
            raise ValueError("monitors must be non-empty")
        self.dev = gpu.Device(with_dcomp=True)
        self._monitors = list(monitors)
        self._windows: list[gpu.MonitorWindow] = []
        self._dupls: list[gpu.DesktopDuplicator] = []
        self._pipes: list[_Pipeline] = []
        self._sprites: dict[str, tuple[ctypes.c_void_p, ctypes.c_void_p]] = {}
        self._closed = False
        self._hidden = hidden_from_capture
        self._shared_shaders: _Shaders | None = None
        try:
            self._shared_shaders = _Shaders(self.dev)
            for m in self._monitors:
                win = gpu.MonitorWindow(
                    self.dev, m.x, m.y, m.width, m.height,
                    hidden_from_capture=hidden_from_capture,
                )
                self._windows.append(win)
                dupl = gpu.DesktopDuplicator(self.dev, m.x, m.y, m.width, m.height)
                self._dupls.append(dupl)
                pipe = _Pipeline(self.dev, m.width, m.height, shaders=self._shared_shaders)
                self._pipes.append(pipe)
        except Exception:
            self.close()
            raise

    @property
    def hwnds(self) -> list[int]:
        """Overlay window handles, one per monitor, in creation order (empty after close)."""
        if self._closed:
            return []
        return [int(w.hwnd) for w in self._windows if w.hwnd]

    def set_image(self, key: str, image: Image.Image | None) -> None:
        if self._closed:
            return
        old = self._sprites.pop(key, None)
        if old is not None:
            gpu.release(old[1])
            gpu.release(old[0])
        if image is None:
            return
        data, w, h = _premultiply_bgra(image)
        if w <= 0 or h <= 0:
            return
        tex = self.dev.create_texture2d(w, h, gpu.DXGI_FORMAT_B8G8R8A8_UNORM, data=data)
        srv = self.dev.create_srv(tex)
        self._sprites[key] = (tex, srv)

    def draw(self, frame: Frame) -> None:
        if self._closed:
            return
        if frame.empty:
            for win in self._windows:
                win.hide()
            self._suspend_desktop()
            return

        need_bg = frame.refracts
        if not need_bg:
            self._suspend_desktop()
        for i, mon in enumerate(self._monitors):
            win = self._windows[i]
            dupl = self._dupls[i]
            pipe = self._pipes[i]
            if need_bg:
                dupl.poll(0 if dupl.has_frame else 10)
                bg_srv = dupl.active_srv
            else:
                bg_srv = None
            win.show()
            pipe.draw_frame(frame, win.rtv, bg_srv, float(mon.x), float(mon.y), self._sprites)
            win.present()

    def _suspend_desktop(self) -> None:
        for dupl in self._dupls:
            dupl.suspend()

    def wait_for_vsync(self, timeout_ms: int = 50) -> None:
        if self._closed or not self._windows:
            return
        self._windows[0].wait_for_vsync(timeout_ms)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for tex, srv in self._sprites.values():
            gpu.release(srv)
            gpu.release(tex)
        self._sprites.clear()
        for pipe in self._pipes:
            pipe.close()
        self._pipes.clear()
        if self._shared_shaders is not None:
            self._shared_shaders.close()
            self._shared_shaders = None
        for dupl in self._dupls:
            dupl.close()
        self._dupls.clear()
        for win in self._windows:
            win.close()
        self._windows.clear()
        self.dev.close()


def render_offscreen(
    frame: Frame,
    backdrop: Image.Image,
    images: dict[str, Image.Image] | None = None,
    origin: tuple[int, int] = (0, 0),
) -> Image.Image:
    """Render a Frame using the exact live shaders over a static backdrop image."""
    bg_rgb = backdrop.convert("RGB")
    if frame.empty:
        return bg_rgb.copy()

    w, h = bg_rgb.size
    bgra, _, _ = _pil_to_bgra(bg_rgb)
    dev = gpu.Device(with_dcomp=False)
    tex_bg = srv_bg = tex_out = rtv_out = pipe = None
    sprite_map: dict[str, tuple[ctypes.c_void_p, ctypes.c_void_p]] = {}
    try:
        tex_bg = dev.create_texture2d(w, h, gpu.DXGI_FORMAT_B8G8R8A8_UNORM, data=bgra)
        srv_bg = dev.create_srv(tex_bg)
        tex_out = dev.create_texture2d(
            w, h, gpu.DXGI_FORMAT_B8G8R8A8_UNORM,
            bind_flags=gpu.D3D11_BIND_RENDER_TARGET | gpu.D3D11_BIND_SHADER_RESOURCE,
        )
        rtv_out = dev.create_rtv(tex_out)
        if images:
            for key, im in images.items():
                sp_bgra, sw, sh = _pil_to_bgra(im)
                ba = bytearray(sp_bgra)
                for i in range(0, len(ba), 4):
                    a = ba[i + 3]
                    if a < 255:
                        ba[i] = (ba[i] * a + 127) // 255
                        ba[i + 1] = (ba[i + 1] * a + 127) // 255
                        ba[i + 2] = (ba[i + 2] * a + 127) // 255
                stex = dev.create_texture2d(sw, sh, gpu.DXGI_FORMAT_B8G8R8A8_UNORM, data=bytes(ba))
                ssrv = dev.create_srv(stex)
                sprite_map[key] = (stex, ssrv)
        pipe = _Pipeline(dev, w, h)
        pipe.draw_frame(frame, rtv_out, srv_bg, float(origin[0]), float(origin[1]), sprite_map)
        overlay_bgra = dev.read_texture_bgra(tex_out, w, h)
        overlay = _bgra_to_rgba_pil(overlay_bgra, w, h)
        bg_bytes = bytearray(bg_rgb.tobytes())
        ov_bytes = overlay.tobytes()
        for i in range(w * h):
            si = i * 4
            a = ov_bytes[si + 3]
            if a == 0:
                continue
            inv_a = 255 - a
            di = i * 3
            bg_bytes[di] = min(255, ov_bytes[si] + (bg_bytes[di] * inv_a + 127) // 255)
            bg_bytes[di + 1] = min(255, ov_bytes[si + 1] + (bg_bytes[di + 1] * inv_a + 127) // 255)
            bg_bytes[di + 2] = min(255, ov_bytes[si + 2] + (bg_bytes[di + 2] * inv_a + 127) // 255)
        return Image.frombytes("RGB", (w, h), bytes(bg_bytes))
    finally:
        for stex, ssrv in sprite_map.values():
            gpu.release(ssrv)
            gpu.release(stex)
        if pipe:
            pipe.close()
        gpu.release(rtv_out)
        gpu.release(tex_out)
        gpu.release(srv_bg)
        gpu.release(tex_bg)
        dev.close()
