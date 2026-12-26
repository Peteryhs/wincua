// Wake GPU shaders (VS/PS 5.0). All colour output is premultiplied BGRA/RGBA.

cbuffer Globals : register(b0) {
    float2 u_viewSize;
    float2 u_invViewSize;
    float2 u_origin;      // virtual desktop offset of this render target
    float  u_hasBackdrop; // 1.0 if backdrop SRV is valid, 0.0 otherwise
    float  u_pad0;
    float4 u_clipPad;     // reserved
};

Texture2D    t_backdrop : register(t0);
Texture2D    t_aux      : register(t1); // displacement buffer or sprite
SamplerState s_linear   : register(s0);

struct WaveData {
    float4 geom;   // x, y, radius, width
    float4 params; // bend, light, 0, 0
    float4 color;  // r, g, b, 0
};
StructuredBuffer<WaveData> b_waves : register(t2);

static const float PI = 3.14159265359;
static const float3 CORE  = float3(0.925, 1.0, 0.973);
static const float2 LIGHT_DIR = float2(-0.624695, -0.780869); // normalize(-0.6, -0.75)

float hash12(float2 p) {
    float3 p3 = frac(float3(p.xyx) * 0.1031);
    p3 += dot(p3, p3.yzx + 33.33);
    return frac((p3.x + p3.y) * p3.z);
}

float dither(float2 px) {
    return (hash12(px) - 0.5) * (1.0 / 255.0);
}

float4 over(float4 dst, float3 rgb, float a) {
    return float4(rgb * a, a) + dst * (1.0 - a);
}

float4 sampleBackdrop(float2 px) {
    float2 uv = clamp(px * u_invViewSize, u_invViewSize * 0.5, 1.0 - u_invViewSize * 0.5);
    return t_backdrop.SampleLevel(s_linear, uv, 0);
}

float sdRoundedBox(float2 p, float2 b, float r) {
    float2 q = abs(p) - b + r;
    return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - r;
}

float2 quadCorner(uint vid) {
    // Clockwise triangle strip in Y-up NDC so default back-face culling keeps it
    return float2((vid >> 1) & 1, 1 - (vid & 1));
}

// ---------------------------------------------------------------------------
// Full-bounds screen quad VS (used for the wave resolve pass)
// ---------------------------------------------------------------------------
struct RectVSOut {
    float4 pos : SV_Position;
    float2 px  : TEXCOORD0;
};

cbuffer RectCB : register(b1) {
    float4 u_rect; // left, top, right, bottom
};

RectVSOut vs_rect(uint vid : SV_VertexID) {
    RectVSOut o;
    float2 c = quadCorner(vid);
    float2 p = lerp(u_rect.xy, u_rect.zw, c);
    o.px = p;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

// ---------------------------------------------------------------------------
// Waves: pass 1 accumulates displacement + light into R16G16B16A16_FLOAT buffer
// (rg = displacement px, b = specular/crest light, a = tinted energy)
// ---------------------------------------------------------------------------
struct WaveVSOut {
    float4 pos : SV_Position;
    float2 px  : TEXCOORD0;
    nointerpolation uint idx : TEXCOORD1;
};

WaveVSOut vs_wave(uint vid : SV_VertexID, uint iid : SV_InstanceID) {
    WaveData w = b_waves[iid];
    float2 c = quadCorner(vid);
    float reach = w.geom.z + w.geom.w * 0.5 + 4.0;
    float2 mn = max(w.geom.xy - reach, 0.0);
    float2 mx = min(w.geom.xy + reach, u_viewSize);
    float2 p = lerp(mn, mx, c);
    WaveVSOut o;
    o.px = p;
    o.idx = iid;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float4 ps_wave_accum(WaveVSOut inp) : SV_Target {
    WaveData w = b_waves[inp.idx];
    float2 px = inp.px;

    float halfW = max(w.geom.w * 0.5, 1.0);
    float2 away = px - w.geom.xy;
    float dist = length(away);
    float2 dir = dist > 1e-3 ? away / dist : float2(1.0, 0.0);

    float u = (dist - w.geom.z) / halfW;
    if (abs(u) >= 1.0) return float4(0.0, 0.0, 0.0, 0.0);

    // Smooth envelope: zero value, slope, and curvature at both edges
    float m = 1.0 - u * u;
    float env = m * m * m;

    // Capillary displacement profile: strong push at leading crest, soft trailing trough
    float dispProf = env * (sin((u + 0.12) * PI) * 0.92 - sin(u * PI * 2.0) * 0.22);
    // Normalize slight peak overshoot
    float2 disp = dir * (w.params.x * dispProf * 1.15);

    // Surface slope proxy for directional specular lighting
    float slope = -cos(u * PI) * env;
    float facing = dot(dir, LIGHT_DIR);

    // Tight capillary crest, so the light never turns into haze
    float bodyLight = exp(-pow((u - 0.16) * 4.8, 2.0)) * m;

    // Fine crisp specular highlight on leading face tilted toward upper-left light
    float specBase = exp(-pow((u - 0.26) * 9.5, 2.0)) * m;
    float spec = specBase * saturate(facing * 0.65 * slope + facing * 0.45 + 0.22);

    // Subtle trough shadow on trailing/opposite face so wave reads on white too
    float trough = exp(-pow((u + 0.24) * 4.8, 2.0)) * m * saturate(-facing * 0.5 + 0.5);

    float E = w.params.y;
    float tintAmt = bodyLight * E * 0.28;
    float specAmt = spec * E * 0.72;
    return float4(disp.x, disp.y, specAmt - trough * E * 0.18, tintAmt);
}

// ---------------------------------------------------------------------------
// Waves: pass 2 resolves summed displacement + chromatic split + light
// ---------------------------------------------------------------------------
cbuffer WaveTintCB : register(b2) {
    float4 u_waveColor; // light-weighted wave rgb, unused
};

float4 ps_wave_resolve(RectVSOut inp) : SV_Target {
    float4 acc = t_aux.SampleLevel(s_linear, inp.px * u_invViewSize, 0);
    float2 disp = acc.xy;
    float specSigned = acc.z;
    float tintE = acc.w;

    float dispMag = length(disp);
    float lightAbs = abs(specSigned) + tintE;
    if (dispMag < 0.01 && lightAbs < 0.002) discard;

    float3 col = float3(0.0, 0.0, 0.0);
    float alpha = 0.0;

    if (u_hasBackdrop > 0.5 && dispMag >= 0.01) {
        // Subtle chromatic dispersion along displacement at steepest regions
        float2 split = disp * clamp(dispMag * 0.006, 0.0, 0.065);
        float r = sampleBackdrop(inp.px + disp + split).r;
        float g = sampleBackdrop(inp.px + disp).g;
        float b = sampleBackdrop(inp.px + disp - split).b;
        float3 refracted = float3(r, g, b);

        // Opaque wherever meaningfully displaced; seamless ramp to 0 as disp -> 0
        float dispAlpha = smoothstep(0.02, 0.35, dispMag);
        float bgLum = dot(refracted, float3(0.299, 0.587, 0.114));
        // Subtle physical shade from wave slope: highlight crest on dark, darken trough on bright
        float specPos0 = max(specSigned, 0.0);
        float troughNeg0 = max(-specSigned, 0.0);
        float3 shaded = refracted * (1.0 - troughNeg0 * lerp(0.35, 0.95, bgLum));
        shaded = shaded + CORE * specPos0 * lerp(0.38, 0.18, bgLum);
        col = saturate(shaded) * dispAlpha;
        alpha = dispAlpha;
    }

    // Add tinted crest light and near-white specular highlight (soft shoulder so overlaps stay physical)
    float specPos = min(max(specSigned, 0.0), 1.1);
    float troughNeg = max(-specSigned, 0.0);
    float tintSoft = tintE / (1.0 + tintE * 0.65);
    float specSoft = specPos / (1.0 + specPos * 0.45);
    float bgLumOut = (alpha > 0.01) ? dot(col / alpha, float3(0.299, 0.587, 0.114)) : 0.0;
    float lightA = saturate(tintSoft * (0.52 - 0.14 * bgLumOut) + specSoft * (0.70 - 0.22 * bgLumOut));
    float outA = saturate(alpha + lightA - alpha * lightA);
    // Tinted crest over bright surfaces, luminous tint + core specular over dark
    float3 tintDark = u_waveColor.rgb * tintSoft * 0.78 + CORE * specSoft * 0.85;
    float3 tintLight = u_waveColor.rgb * tintSoft * 0.70 * alpha + col * lerp(1.0, 0.72, tintSoft);
    float3 outCol = col + tintDark * (1.0 - bgLumOut);
    outCol = lerp(outCol, lerp(tintLight, u_waveColor.rgb * outA, saturate(tintSoft * 0.68)), bgLumOut * 0.88);
    // Slight darkening on trough over bright surfaces
    float shadowA = (u_hasBackdrop > 0.5) ? saturate(troughNeg * 0.25) : saturate(troughNeg * 0.45);
    alpha = saturate(outA + shadowA - outA * shadowA);
    col = outCol;

    // Tiny dither on soft light gradients; enforce valid premultiplied output
    float d = dither(inp.px) * alpha;
    col = clamp(col + d, 0.0, alpha);
    return float4(col, alpha);
}

// ---------------------------------------------------------------------------
// Rim: a band of glass along the screen edges. Its bend joins the waves' displacement
// buffer; its light is a pass of its own, so it looks the same with and without a backdrop.
// ---------------------------------------------------------------------------
struct RimData {
    float4 rect;   // x, y, w, h (local px)
    float4 color;  // r, g, b, light
    float4 outer;  // r, g, b, light share outside the circle
    float4 circle; // x, y, radius, feather
    float4 params; // depth, bend, ripple, 0
};
StructuredBuffer<RimData> b_rims : register(t8);

static const float RIM_REACH = 1.27; // how far a corner's rounded contour runs past `depth`

WaveVSOut vs_rim(uint vid : SV_VertexID, uint iid : SV_InstanceID) {
    // Four strips per rim, so the middle of the screen is never touched
    RimData r = b_rims[iid >> 2];
    uint side = iid & 3;
    float reach = r.params.x * RIM_REACH;
    float2 a = r.rect.xy, b = r.rect.xy + r.rect.zw;
    float2 mn = side == 0 ? a : side == 1 ? float2(a.x, b.y - reach) : side == 2 ? float2(a.x, a.y + reach) : float2(b.x - reach, a.y + reach);
    float2 mx = side == 0 ? float2(b.x, a.y + reach) : side == 1 ? b : side == 2 ? float2(a.x + reach, b.y - reach) : float2(b.x, b.y - reach);
    float2 p = lerp(mn, mx, quadCorner(vid));
    WaveVSOut o;
    o.px = p;
    o.idx = iid >> 2;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

// Distance from the screen edge, with rounded contours in the corners; n points into the screen
float rimDepth(RimData r, float2 px, out float2 n) {
    float2 halfSz = r.rect.zw * 0.5;
    float2 p = px - r.rect.xy - halfSz;
    float2 e = max(halfSz - abs(p), 1e-3);
    float k = min(e.x, e.y) / max(e.x, e.y);
    float k3 = k * k * k;
    n = -normalize(e.x < e.y ? float2(1.0, k3 * k) : float2(k3 * k, 1.0)) * float2(p.x < 0.0 ? -1.0 : 1.0, p.y < 0.0 ? -1.0 : 1.0);
    return min(e.x, e.y) * pow(1.0 + k3, -1.0 / 3.0);
}

// x = share of the inner colour, y = the circle's border
float2 rimCircle(RimData r, float2 px) {
    float s = (r.circle.z - length(px - r.circle.xy)) / max(r.circle.w, 1.0);
    float b = (s - 0.5) * 1.7;
    return float2(smoothstep(0.0, 1.0, s), exp(-b * b));
}

float4 ps_rim_accum(WaveVSOut inp) : SV_Target {
    RimData r = b_rims[inp.idx];
    float2 n;
    float u = rimDepth(r, inp.px, n) / r.params.x;
    if (u >= 1.0) discard;
    float2 c = rimCircle(r, inp.px);
    float v = 1.0 - u;
    float bend = (r.params.y * lerp(r.outer.a, 1.0, c.x) + r.params.z * c.y) * v * v * v;
    return float4(n * bend, 0.0, 0.0);
}

float4 ps_rim(WaveVSOut inp) : SV_Target {
    RimData r = b_rims[inp.idx];
    float2 n;
    float d = rimDepth(r, inp.px, n);
    float u = d / r.params.x;
    float2 c = rimCircle(r, inp.px);
    float light = r.color.a * lerp(r.outer.a, 1.0, c.x);
    if (u >= 1.0 || light <= 0.002) discard;
    float3 tint = lerp(r.outer.rgb, r.color.rgb, c.x);
    float v = 1.0 - u;
    float facing = dot(-n, LIGHT_DIR);
    float crest = c.y * saturate(r.params.z * 4.0 / r.params.x);

    // Halo: dense at the edge, then a long soft fall into the screen, stronger on the lit sides
    float v2 = v * v, v4 = v2 * v2;
    float body = (v2 * v * 0.34 + v4 * v4 * v2 * 0.50) * (1.0 + 0.22 * facing) * (1.0 + 0.45 * crest);
    float4 col = over(float4(0.0, 0.0, 0.0, 0.0), tint, saturate(body));

    // One fine highlight just inside the edge, fading out on the sides away from the light
    float h = (u - 0.055) * 30.0;
    float spec = exp(-h * h) * saturate(0.42 + 0.62 * facing) * 0.66;
    col = over(col, lerp(CORE, tint, 0.22), saturate(spec * (1.0 + 0.6 * crest)));

    col *= light;
    if (col.a <= 0.002) discard;
    return float4(clamp(col.rgb + dither(inp.px) * col.a, 0.0, col.a), col.a);
}

// ---------------------------------------------------------------------------
// Cursor: solid arrow with a white rim, blending into a caret or a scroll pill
// ---------------------------------------------------------------------------
struct CursorData {
    float4 pos;   // x, y, size, opacity
    float4 shape; // lean, press, caret, wheel
    float4 extra; // wheel_angle, wheel_pos, busy, spin
    float4 color; // r, g, b, 0
};
StructuredBuffer<CursorData> b_cursors : register(t3);

float coverage(float d) {
    return 1.0 - smoothstep(-0.6, 0.6, d);
}

float sdSegment(float2 p, float2 a, float2 b) {
    float2 pa = p - a, ba = b - a;
    float h = saturate(dot(pa, ba) / max(dot(ba, ba), 1e-5));
    return length(pa - ba * h);
}

float2 rot2(float2 p, float angle) {
    float s = sin(angle), c = cos(angle);
    return float2(p.x * c + p.y * s, -p.x * s + p.y * c);
}

// The arrow at height 1, tip at the origin. Corners are rounded by ARROW_R.
static const float ARROW_R = 0.085;
static const float2 ARROW[4] = {
    float2(0.062, 0.062), float2(0.292, 0.900), float2(0.470, 0.470), float2(0.900, 0.292)
};

float sdArrow(float2 p) {
    float d = dot(p - ARROW[0], p - ARROW[0]);
    float s = 1.0;
    [unroll]
    for (int i = 0; i < 4; ++i) {
        float2 vi = ARROW[i], vj = ARROW[(i + 3) % 4];
        float2 e = vj - vi, w = p - vi;
        float2 b = w - e * saturate(dot(w, e) / dot(e, e));
        d = min(d, dot(b, b));
        bool c1 = p.y >= vi.y, c2 = p.y < vj.y, c3 = e.x * w.y > e.y * w.x;
        if ((c1 && c2 && c3) || (!c1 && !c2 && !c3)) s = -s;
    }
    return s * sqrt(d) - ARROW_R;
}

float sdCursor(float2 p, CursorData c) {
    float size = c.pos.z;
    float k = size * (1.0 - 0.15 * saturate(c.shape.y));
    float arrow = sdArrow(rot2(p, c.shape.x) / k) * k;
    float2 dir = float2(cos(c.extra.x), sin(c.extra.x)) * size * 0.30;
    float wheel = sdSegment(p, -dir, dir) - size * 0.24;
    float2 half_h = float2(0.0, size * 0.42);
    float caret = sdSegment(p, -half_h, half_h) - size * 0.062;
    return lerp(lerp(arrow, wheel, saturate(c.shape.w)), caret, saturate(c.shape.z));
}

WaveVSOut vs_cursor(uint vid : SV_VertexID, uint iid : SV_InstanceID) {
    CursorData cur = b_cursors[iid];
    float2 p = cur.pos.xy + (quadCorner(vid) * 2.0 - 1.0) * (cur.pos.z * 1.55 + 8.0);
    WaveVSOut o;
    o.px = p;
    o.idx = iid;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float4 ps_cursor(WaveVSOut inp) : SV_Target {
    CursorData c = b_cursors[inp.idx];
    float2 p = inp.px - c.pos.xy;
    float size = c.pos.z;
    float unit = size / 22.0;
    float press = saturate(c.shape.y), caret = saturate(c.shape.z), wheel = saturate(c.shape.w);
    float rim = 1.6 * unit * lerp(1.0, 0.65, caret);

    // The shadow tightens while the button is down, as if the arrow touched the surface.
    float drop = lerp(2.2, 0.9, press) * unit;
    float ds = max(sdCursor(p - float2(0.0, drop), c) - rim, 0.0) / (lerp(3.6, 2.2, press) * unit);
    float4 col = over(float4(0.0, 0.0, 0.0, 0.0), float3(0.0, 0.0, 0.0), exp(-ds * ds) * 0.34);

    float d = sdCursor(p, c);
    col = over(col, float3(1.0, 1.0, 1.0), coverage(d - rim));
    col = over(col, c.color.rgb, coverage(d));

    if (wheel > 0.01) {
        float2 dir = float2(cos(c.extra.x), sin(c.extra.x)) * size * 0.27;
        float dot_d = length(p - dir * c.extra.y) - size * 0.115;
        col = over(col, float3(1.0, 1.0, 1.0), coverage(dot_d) * wheel * (1.0 - caret));
    }

    float busy = saturate(c.extra.z);
    if (busy > 0.01) {
        float2 q = p - float2(0.98, 0.98) * size;
        float ring = abs(length(q) - size * 0.21);
        float turn = frac((atan2(q.y, q.x) - c.extra.w) / (2.0 * PI));
        float2 head = float2(cos(c.extra.w), sin(c.extra.w)) * size * 0.21;
        float w = size * 0.052;
        float arc = max(coverage(ring - w) * smoothstep(0.0, 1.0, turn), coverage(length(q - head) - w));
        col = over(col, float3(0.0, 0.0, 0.0), exp(-pow(max(ring - w, 0.0) / (1.6 * unit), 2.0)) * 0.22 * busy);
        col = over(col, c.color.rgb, arc * busy);
    }

    col *= saturate(c.pos.w);
    if (col.a <= 0.002) discard;
    return col;
}

// ---------------------------------------------------------------------------
// Edges: outline of a rounded rectangle, whole, partial, or corners only
// ---------------------------------------------------------------------------
struct EdgeData {
    float4 rect;   // x, y, w, h (local px)
    float4 geom;   // radius, thickness, progress, start
    float4 style;  // r, g, b, opacity
    float4 extra;  // bloom, corners, 0, 0
};
StructuredBuffer<EdgeData> b_edges : register(t4);

float roundedRectArcPos(float2 p, float2 halfSz, float r) {
    // Returns normalized clockwise perimeter position in [0, 1) starting at top-left end of top edge
    r = clamp(r, 0.0, min(halfSz.x, halfSz.y));
    float2 inner = max(halfSz - r, 0.0);
    float straightX = inner.x * 2.0;
    float straightY = inner.y * 2.0;
    float arc = 0.5 * PI * r;
    float perim = 2.0 * (straightX + straightY) + 4.0 * arc;
    if (perim < 1e-4) return 0.0;

    float s = 0.0;
    float2 ap = abs(p);
    // Determine closest region clockwise from top-left tangent point (-inner.x, -halfSz.y)
    if (ap.x > inner.x && ap.y > inner.y) {
        // Corner quadrant
        float2 c;
        float base;
        float startAng;
        if (p.x >= 0.0 && p.y < 0.0) {
            c = float2(inner.x, -inner.y); base = straightX; startAng = -PI * 0.5;
        } else if (p.x >= 0.0 && p.y >= 0.0) {
            c = float2(inner.x, inner.y); base = straightX + arc + straightY; startAng = 0.0;
        } else if (p.x < 0.0 && p.y >= 0.0) {
            c = float2(-inner.x, inner.y); base = 2.0 * straightX + 2.0 * arc + straightY; startAng = PI * 0.5;
        } else {
            c = float2(-inner.x, -inner.y); base = 2.0 * straightX + 3.0 * arc + 2.0 * straightY; startAng = PI;
        }
        float2 d = p - c;
        float ang = atan2(d.y, d.x);
        float rel = ang - startAng;
        if (rel < -0.1) rel += 2.0 * PI;
        if (rel > PI) rel -= 2.0 * PI;
        s = base + clamp(rel, 0.0, PI * 0.5) * r;
    } else if (p.y < 0.0 && ap.x <= inner.x && (-p.y / max(halfSz.y, 1.0)) >= (ap.x / max(halfSz.x, 1.0)) * 0.5) {
        s = p.x + inner.x;
    } else if (p.x > 0.0 && ap.y <= inner.y) {
        s = straightX + arc + (p.y + inner.y);
    } else if (p.y > 0.0 && ap.x <= inner.x) {
        s = straightX + 2.0 * arc + straightY + (inner.x - p.x);
    } else {
        s = 2.0 * straightX + 3.0 * arc + straightY + (inner.y - p.y);
    }
    return frac(s / perim);
}

WaveVSOut vs_edge(uint vid : SV_VertexID, uint iid : SV_InstanceID) {
    EdgeData e = b_edges[iid];
    float pad = e.geom.y + e.extra.x + 6.0;
    float2 mn = e.rect.xy - pad;
    float2 mx = e.rect.xy + e.rect.zw + pad;
    float2 p = lerp(mn, mx, quadCorner(vid));
    WaveVSOut o;
    o.px = p;
    o.idx = iid;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float4 ps_edge(WaveVSOut inp) : SV_Target {
    EdgeData e = b_edges[inp.idx];
    float opacity = e.style.a;
    float progress = saturate(e.geom.z);
    if (opacity <= 0.001 || progress <= 0.001) discard;

    float2 halfSz = e.rect.zw * 0.5;
    float2 center = e.rect.xy + halfSz;
    float2 p = inp.px - center;
    float rad = clamp(e.geom.x, 0.0, min(halfSz.x, halfSz.y));
    float d = sdRoundedBox(p, halfSz, rad);
    float thick = max(e.geom.y, 0.8);
    float bloom = max(e.extra.x, 0.0);

    // Core line mask (centered on box boundary)
    float halfT = thick * 0.5;
    float aa = max(fwidth(d), 0.75);
    float lineMask = 1.0 - smoothstep(halfT - aa * 0.5, halfT + aa * 0.5, abs(d));

    // Soft outward bloom (optional)
    float bloomMask = 0.0;
    if (bloom > 0.1) {
        float bd = max(d - halfT * 0.5, 0.0);
        float inFade = smoothstep(-thick * 2.0, 0.0, d);
        bloomMask = exp(-bd * bd / max(bloom * bloom * 0.28, 0.5)) * 0.34 * inFade;
    }

    // Arc progress mask, soft at both ends of the drawn part
    float arcMask = 1.0;
    if (progress < 0.999) {
        float u = roundedRectArcPos(p, halfSz, rad);
        float dist = abs(frac(u - e.geom.w + 0.5) - 0.5); // 0..0.5 from start
        float halfSpan = progress * 0.5;
        float perim = 2.0 * (e.rect.z + e.rect.w);
        float softU = 1.0 / max(perim, 8.0);
        arcMask = 1.0 - smoothstep(halfSpan - softU, halfSpan + softU, dist);
    }

    if (e.extra.y > 0.0) {
        float2 along = halfSz - abs(p);
        arcMask *= 1.0 - smoothstep(e.extra.y - 1.0, e.extra.y + 1.0, max(along.x, along.y));
    }

    float alpha = saturate((lineMask + bloomMask) * arcMask * opacity);
    if (alpha <= 0.002) discard;
    float3 col = e.style.rgb * alpha;
    float dv = dither(inp.px) * alpha;
    col = clamp(col + dv, 0.0, alpha);
    return float4(col, alpha);
}

// ---------------------------------------------------------------------------
// Glints: flat rounded patch
// ---------------------------------------------------------------------------
struct GlintData {
    float4 rect;   // x, y, w, h (local px)
    float4 style;  // r, g, b, opacity
    float4 extra;  // radius, 0, 0, 0
};
StructuredBuffer<GlintData> b_glints : register(t5);

WaveVSOut vs_glint(uint vid : SV_VertexID, uint iid : SV_InstanceID) {
    GlintData g = b_glints[iid];
    float pad = 2.5;
    float2 mn = g.rect.xy - pad;
    float2 mx = g.rect.xy + g.rect.zw + pad;
    float2 p = lerp(mn, mx, quadCorner(vid));
    WaveVSOut o;
    o.px = p;
    o.idx = iid;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float4 ps_glint(WaveVSOut inp) : SV_Target {
    GlintData g = b_glints[inp.idx];
    float opacity = g.style.a;
    if (opacity <= 0.001) discard;
    float2 halfSz = max(g.rect.zw * 0.5, 0.25);
    float2 p = inp.px - (g.rect.xy + halfSz);
    float rad = clamp(g.extra.x, 0.0, min(halfSz.x, halfSz.y));
    float d = sdRoundedBox(p, halfSz, rad);
    float aa = max(fwidth(d), 0.75);
    float mask = 1.0 - smoothstep(-aa * 0.5, aa * 0.5, d);
    float a = mask * opacity;
    if (a <= 0.002) discard;
    float3 col = clamp(g.style.rgb * a + dither(inp.px) * a, 0.0, a);
    return float4(col, a);
}

// ---------------------------------------------------------------------------
// Trails: solid tapered ribbon (one quad per trail, so joints never show)
// ---------------------------------------------------------------------------
struct TrailSegData {
    float4 pts;   // ax, ay, bx, by (local px)
    float4 radii; // ra, rb, ta, tb (radius & share of the length so far, 0..1)
};
StructuredBuffer<TrailSegData> b_trails : register(t6);

cbuffer TrailCB : register(b5) {
    float4 u_trailBounds; // minX, minY, maxX, maxY
    float4 u_trailParams; // startIdx, count, opacity, tail
    float4 u_trailColor;  // r, g, b, 0
};

RectVSOut vs_trail(uint vid : SV_VertexID) {
    RectVSOut o;
    float2 p = lerp(u_trailBounds.xy, u_trailBounds.zw, quadCorner(vid));
    o.px = p;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float4 ps_trail(RectVSOut inp) : SV_Target {
    uint start = (uint)u_trailParams.x;
    uint count = (uint)u_trailParams.y;
    float best = 1e6;
    float t = 1.0;
    [loop]
    for (uint i = 0; i < count; ++i) {
        TrailSegData s = b_trails[start + i];
        float2 ab = s.pts.zw - s.pts.xy;
        float h = saturate(dot(inp.px - s.pts.xy, ab) / max(dot(ab, ab), 1e-4));
        float d = length(inp.px - (s.pts.xy + ab * h)) - lerp(s.radii.x, s.radii.y, h);
        if (d < best) {
            best = d;
            t = lerp(s.radii.z, s.radii.w, h);
        }
    }
    float a = coverage(best) * u_trailParams.z * lerp(u_trailParams.w, 1.0, smoothstep(0.0, 0.9, t));
    if (a <= 0.002) discard;
    return float4(clamp(u_trailColor.rgb * a + dither(inp.px) * a, 0.0, a), a);
}

// ---------------------------------------------------------------------------
// Panel: opaque surface with a hairline border and a soft shadow
// ---------------------------------------------------------------------------
struct PanelData {
    float4 rect;   // x, y, w, h (local px)
    float4 fill;   // r, g, b, opacity
    float4 border; // r, g, b, strength
    float4 extra;  // radius, 0, 0, 0
};
StructuredBuffer<PanelData> b_panels : register(t7);

static const float PANEL_PAD = 56.0;

WaveVSOut vs_panel(uint vid : SV_VertexID, uint iid : SV_InstanceID) {
    PanelData p = b_panels[iid];
    float2 pos = lerp(p.rect.xy - PANEL_PAD, p.rect.xy + p.rect.zw + PANEL_PAD, quadCorner(vid));
    WaveVSOut o;
    o.px = pos;
    o.idx = iid;
    float2 ndc = float2(pos.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - pos.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float panelShadow(float2 lp, float2 halfSz, float rad, float drop, float blur) {
    float d = sdRoundedBox(lp - float2(0.0, drop), halfSz, rad);
    float x = saturate(0.5 - d / (2.0 * blur));
    return x * x * (3.0 - 2.0 * x);
}

float4 ps_panel(WaveVSOut inp) : SV_Target {
    PanelData pn = b_panels[inp.idx];
    float2 halfSz = pn.rect.zw * 0.5;
    float2 lp = inp.px - pn.rect.xy - halfSz;
    float rad = clamp(pn.extra.x, 0.0, min(halfSz.x, halfSz.y));
    float d = sdRoundedBox(lp, halfSz, rad);

    // One tight shadow for contact, one wide one for height
    float shadow = panelShadow(lp, halfSz, rad, 1.5, 4.0) * 0.20 + panelShadow(lp, halfSz, rad, halfSz.y * 0.35, halfSz.y * 1.3) * 0.26;
    float4 col = over(float4(0.0, 0.0, 0.0, 0.0), float3(0.0, 0.0, 0.0), shadow);
    float3 fill = lerp(pn.fill.rgb, pn.border.rgb, pn.border.a * coverage(abs(d + 0.75) - 0.75));
    col = over(col, fill, coverage(d));
    col *= saturate(pn.fill.a);
    if (col.a <= 0.002) discard;
    return float4(clamp(col.rgb + dither(inp.px) * col.a, 0.0, col.a), col.a);
}

// ---------------------------------------------------------------------------
// Sprites: premultiplied textured quad (text labels, keycaps, etc.)
// ---------------------------------------------------------------------------
cbuffer SpriteCB : register(b4) {
    float4 u_spriteRect;   // x, y, w, h (local px)
    float4 u_spriteParams; // opacity, 0, 0, 0
};

struct SpriteVSOut {
    float4 pos : SV_Position;
    float2 uv  : TEXCOORD0;
};

SpriteVSOut vs_sprite(uint vid : SV_VertexID) {
    float2 c = quadCorner(vid);
    float2 p = u_spriteRect.xy + u_spriteRect.zw * c;
    SpriteVSOut o;
    o.uv = c;
    float2 ndc = float2(p.x * u_invViewSize.x * 2.0 - 1.0, 1.0 - p.y * u_invViewSize.y * 2.0);
    o.pos = float4(ndc, 0.0, 1.0);
    return o;
}

float4 ps_sprite(SpriteVSOut inp) : SV_Target {
    float4 s = t_aux.SampleLevel(s_linear, inp.uv, 0);
    return s * u_spriteParams.x;
}
