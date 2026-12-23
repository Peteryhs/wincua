---
name: wincua
description: "Drive Windows desktop applications reliably using the wincua MCP server (UIA tree, offline WinRT OCR, screen capture, SendInput, and UIA action patterns)."
---

# wincua Operating Guide

Use this workflow when controlling Windows apps through the `wincua` MCP server.

## 1. Core Loop (Observe -> Act -> Verify)

1. **`list_windows(filter=...)`** — find the target `hwnd` and check `is_minimized`, `is_maximized`, `is_foreground`, and physical `rect`. Use `min_width`/`min_height` to skip tiny helper windows and overlay bars, and `include_minimized=False` to skip minimized apps parked off-screen.
2. **`focus_window(hwnd)`** — bring the window to the foreground (only restores if minimized; never un-maximizes). Check `uipi_warning`: if the target runs elevated (Admin) while `wincua` does not, `SendInput` will be blocked.
3. **Observe** with the lightest accurate tool:
   - Prefer **`get_ui_tree(hwnd, compact=True, query=...)`** (or `roles` / `automation_id_prefix`) for structured controls and state.
   - Use **`ocr(hwnd=...)`** or **`ocr(region=...)`** when labels are missing, custom-painted, or you need exact pixel rects to click.
   - Use **`capture(inline=True)`** only when you visually need to inspect layout; use **`capture(inline=False)`** when a file path/metadata is enough.
4. **Act** — for predictable 2–8 step sequences, batch them with **`run_steps`** (or host code execution) instead of burning one LLM turn per click (see Section 7). When using static `element_id` handles directly, do **one mutation per UIA snapshot** (`run_steps` resolves live UIA/OCR selectors per step).
5. **Verify** with **`wait_settled(hwnd=...)`** (or `observe_after="tree" | "ocr"` on `run_steps`). Never assume a click or edit worked without checking the resulting state.

## 2. Element Handles & Tree Filtering

- **Per-window snapshot invalidation:** Every `get_ui_tree(hwnd)` call increments that window's `generation` and invalidates handles from previous snapshots of the same `hwnd`. Reusing an old handle returns **`stale_element_id`** — always re-fetch the tree before acting on a handle after a state change or another scan.
- **Keep trees small:** Use `compact=True` (emits `{id, role, name}` plus only non-default/non-empty fields), plus `query`, `roles` (e.g. `["Button", "RadioButton"]`), and `automation_id_prefix` to avoid oversized JSON outputs.
- **Read state directly from the tree** instead of taking extra screenshots: check `is_selected`, `toggle_state` (`"off"`/`"on"`/`"indeterminate"`), `is_checked`, `value`, `focused`, `enabled`, and `clipped`.
- **Nameless list/tree rows:** `wincua` falls back to `Value`, `LegacyIAccessibleName`, and child text for `ListItem`/`TreeItem`/`DataItem`. If a custom-painted list still has empty names, use `ocr` instead of guessing rows.

## 3. Clipped & Off-Screen Controls

- Before clicking an `element_id` with `method="send_input"`, `wincua` checks live scroll-container viewports and tries `ScrollItemPattern.ScrollIntoView()`. If it remains outside the viewport, it raises **`element_clipped`** instead of clicking the wrong pixel.
- **Fastest fix for Qt/Win32 dialogs** (radios, checkboxes, buttons, list items): call **`click(element_id="...", method="uia")`** to invoke `SelectionItem`/`Toggle`/`Invoke`/`ExpandCollapse` directly — works even when the control is clipped or scrolled out of view.
- Otherwise scroll the container or use keyboard navigation (click a visible sibling -> verify `focused: true` -> arrow keys -> verify focus -> `space`/`enter`).

## 4. Coordinate Space Rules

- **Default is always screen-absolute physical pixels (`coord_space="screen"`)** across `click`, `move`, `scroll`, `type_text`, `capture`, `ocr`, and `wait_settled` — **even when `hwnd` is passed**. Passing `hwnd` focuses the window without shifting coordinates.
- Pass **`coord_space="window"`** explicitly only when supplying coordinates relative to `hwnd`'s top-left corner (e.g. `rect` instead of `screen_rect` from `get_ui_tree`).
- **OCR rects:** every OCR line and word carries both `rect` (relative to the captured image — window-relative when `hwnd` was passed) and **`screen_rect` (screen-absolute)**. Always use `screen_rect` for `click`/`annotate` targets so a window move between the OCR call and the action cannot silently shift your aim.
- Float coordinates are rounded cleanly, so you do not need to round manually.

## 5. Screenshots & OCR

- **`capture` and `ocr` read visible desktop pixels**, not a private window surface. If another window overlaps the target, you will see the overlapping window's text/pixels — call `focus_window(hwnd)` first.
- **Do not eyeball click coordinates from downscaled inline images.** Full-screen inline JPEGs are resized (check `scale_x`/`scale_y` if you must map image pixels). For precise aiming, always prefer **`element_id`** or **`ocr` word `screen_rect` centers**.
- **Use fuzzy matching on OCR text** (e.g. punctuation/case glitches like `"26.4.1"` -> `"26.41"`, `"0.20.0"` -> `"0.20.o"`, `"Update"` -> `"pdate"`).
- **Keep OCR output small:** pass `compact=True` to drop the per-word arrays (lines keep `text` + `rect` + `screen_rect`), and/or `max_lines=N` to cap the line count. `run_steps` with `observe_after="ocr"` already uses compact mode capped at 60 lines.
- **Avoid base64 bloat:** Do not wrap `capture(inline=True)` results inside larger JSON return objects in host sandboxes, or the single image block can push outputs over client size limits and trigger truncation. Return the capture directly, or pass `inline=False` when you only need the file path.

## 6. Typing, Hovering, Scrolling, and Settling

- **Typing (`type_text`):** Pass `element_id` or `(x, y)` so `wincua` clicks the field first — Electron/Chromium apps often report UIA focus when OS keyboard focus is elsewhere. `method="send_input"` sends paced real keystrokes (`delay_ms=8`; raise if a slow app drops keys). For long or multi-line text, prefer **`method="paste"`** (clipboard Ctrl+V with auto-restore — instant and byte-exact in WinUI Notepad & Electron). Use `method="uia_set_value"` only for native Win32 fields where app-internal draft state won't be bypassed. Verify the resulting text via `value` or `ocr` before moving on.
- **Hover menus (`move`):** Use **`move(x, y, dwell_ms=150)`** — never small drags — to open hover submenus without clicking a row.
- **Scrolling (`scroll`):** Sign convention is `delta_y > 0` up, `delta_y < 0` down, `delta_x > 0` right, `delta_x < 0` left. Always inspect **`element_under_cursor`**, **`changed`**, and **`visual_diff`**. If 2 scrolls report `changed: false`, stop repeating pixel scrolls and switch to `click(..., method="uia")` or keyboard navigation.
- **Waiting (`wait_settled`):** `{settled: true, window_closed: true}` is a **normal return** (not an error) when a dialog closes before or during the wait.
- **Retry cap:** After 3 failed attempts with the same strategy (or 2 no-op scrolls), switch approaches (UIA pattern, keyboard navigation, or OCR) instead of retrying blindly.
- **Key chords (`press_key`):** modifiers joined with `+` then the key — `"ctrl+a"`, `"ctrl+shift+esc"`, `"win+r"`, `"alt+f4"`. Modifiers: `ctrl`/`control`, `lctrl`, `rctrl`, `shift`, `lshift`, `rshift`, `alt`/`menu`, `lalt`, `ralt`, `win`/`super`/`meta`, `lwin`, `rwin`. Keys: `enter`/`return`, `esc`/`escape`, `tab`, `space`, `backspace`/`bs`, `delete`/`del`, `insert`/`ins`, `home`, `end`, `pageup`/`pgup`, `pagedown`/`pgdn`, `left`/`up`/`right`/`down`, `capslock`, `numlock`, `scrolllock`, `printscreen`/`prtsc`, `pause`, `f1`-`f24`, `a`-`z`, `0`-`9`; single characters also work. Literal `+` key: `"++"` or `"ctrl++"`.
- **Emergency stop (`Escape` / `user_aborted`):** Pressing physical `Escape` cancels control immediately (hides the blue glow, restores the mouse cursor, wipes annotations, and aborts in-flight waits). If any tool returns `user_aborted`, STOP all GUI actions immediately, do not retry, and report to the user that control was released.

## 7. Batching & Programmatic Tool Calling (When & How)

LLM round trips dominate latency — never burn 10 separate screenshot→click turns when the next steps are predictable.

### When to use what

| Approach | Use when | Why |
|---|---|---|
| **Single tool calls** | Unfamiliar screen layout, visual debugging, or right before an irreversible action (send, delete, pay, overwrite) | Lets you inspect before committing |
| **`run_steps`** | Predictable 2–8 step flow (open dialog + fill form + click, search + Enter + wait, `click_text` + `wait_for_text`, `scroll_until` target + click) | 1 LLM turn; live UIA/OCR resolution per step, fail-fast, `Escape`-aware, optional `observe_after` |
| **Host code execution** (e.g. Vibe's `run_typescript` over `tools.mcp_wincua.*`) | You need **branching or filtering** on live results (pick a specific version/row, conditional retry, check state before acting) | 1 LLM turn with real `if`/loops without flooding context with raw trees or images |

### `run_steps` recipes

Supported step actions: `focus_window`, `wait_for_window`, `click` (`element_id`, `x`/`y`, or live UIA `query`/`role`/`roles`/`automation_id_prefix` + optional `method="uia"`), `click_text` (fuzzy WinRT OCR), `move`, `type_text` (`select_all=true`, `press_enter=true`), `press_key`, `scroll`, `scroll_until` (stops after 2 no-op scrolls), `wait_settled`, `wait_for_text`, `launch` (`path` or `app` — resolves App Paths registry/PATH, e.g. `{"action": "launch", "app": "notepad"}`; optional `args`), `annotate`, `sleep`. Mark non-critical steps `"optional": true`.

`annotate` steps accept the full standalone parameter set: `kind` (`"box"|"circle"|"highlight"|"pen"|"text"|"clear"|"undo"|"list"`), `element_id` or live UIA selector, `x`/`y`/`width`/`height`, `points`, `text`, `id`, plus `color`, `thickness`, `font_size`, `fill`, `arrow`, `padding`, `anchor`, `background`/`background_color` (see Section 8).

**1. Dialog flow (open -> wait -> fill -> select clipped radio -> settle + verify):**

```json
{
  "observe_after": "tree",
  "steps": [
    {"action": "focus_window", "filter": "Prism"},
    {"action": "click", "query": "Add Instance", "role": "Button", "method": "uia"},
    {"action": "wait_for_window", "filter": "New Instance"},
    {"action": "type_text", "role": "Edit", "text": "MyFabric", "select_all": true},
    {"action": "click", "query": "Fabric", "role": "RadioButton", "method": "uia"},
    {"action": "wait_settled"}
  ]
}
```

**2. Fuzzy OCR navigation (apps without good UIA labels):**

```json
{
  "hwnd": 123456,
  "observe_after": "ocr",
  "steps": [
    {"action": "click_text", "text": "Mods"},
    {"action": "wait_for_text", "text": "Download mods", "timeout_ms": 4000},
    {"action": "click_text", "text": "Download mods"}
  ]
}
```

**3. Scroll a long list until target appears, then click it:**

```json
{
  "hwnd": 123456,
  "observe_after": "tree",
  "steps": [
    {"action": "scroll_until", "text": "26.4", "delta_y": -6, "max_scrolls": 10, "click": true},
    {"action": "wait_settled"}
  ]
}
```

### Host programmatic tool calling recipe (e.g. `run_typescript`)

Use a short script when you need to inspect/branch in code instead of bouncing through the LLM:

```ts
const wins = await tools.mcp_wincua.list_windows({ filter: "Prism" });
const hwnd = wins[0].hwnd;
await tools.mcp_wincua.focus_window({ hwnd });

const tree = await tools.mcp_wincua.get_ui_tree({
  hwnd,
  compact: true,
  query: "Fabric",
  roles: ["RadioButton"],
});
const target = tree.elements.find((e) => !e.is_checked);
if (target) {
  await tools.mcp_wincua.click({ element_id: target.id, method: "uia" });
  await tools.mcp_wincua.wait_settled({ hwnd });
}
return { hwnd, selected: target ? target.name : "already selected" };
```

### Batching guardrails

- **Keep batches small and deterministic** (2–8 steps). End a batch *before* irreversible actions so you can inspect `observation` first.
- **Don't mix stale IDs into batches:** inside `run_steps`, use semantic selectors (`query`/`role`/`text`) instead of `element_id` from an earlier snapshot.
- **Check `ok` and `failed_step_index`** after `run_steps` — if step 3 fails, steps 0–2 already ran, so re-observe before retrying.
- **Host sandbox hygiene:** never use `setTimeout` if unsupported (use `wait_settled` or `sleep` steps), and never wrap raw `capture(inline=True)` objects inside returned JSON summaries.
- **Respect `user_aborted`:** if physical `Escape` stopped the batch, stop immediately and report to the user.

## 8. Screen Annotations (`annotate`)

Use **`annotate`** when the user should see *where* something is without reading chat — e.g. after finding an item, circle it and drop a label next to it. Annotations are drawn on click-through layered windows: they never block input, stay on screen until `annotate(kind="clear")` or physical **Escape** (which ends control and wipes them), and **appear in `capture`/`ocr` by default** — so capture the screen to see your own annotations and adjust them (`undo`, or `clear` with `id=` from `list`). While annotations remain after activity ends, a **dim glow + "Press Esc to stop" banner stays on screen** (instead of fading out completely); new activity brings the bright glow back, and clearing the last annotation fades everything out. Caveat: text labels show up in OCR results, so clear annotations before `click_text`/`wait_for_text`/`scroll_until` steps if a label could collide with the target text (or set `WINCUA_ANNOT_IN_CAPTURE=0` to keep annotations out of captures entirely).

| Kind | Geometry | Notes |
|---|---|---|
| `box` / `circle` | `x`/`y`/`width`/`height` or `element_id` | Outline around a region/element (`padding` px around elements, default 6); `fill=true` adds a translucent fill. |
| `highlight` | region rect/element, or `points` | Translucent marker fill over a region, or a thick marker stroke along `points`. |
| `pen` | `points` ([`{"x":..,"y":..}`, ...]) | Freehand polyline; `arrow=true` adds an arrowhead at the last point. Final segments shorter than **40px are auto-extended** along their direction so the head stays visible (zero-length final segments are rejected). |
| `text` | `x`/`y` (point), `x`/`y`/`width`/`height` (region), or `element_id` | Label with `text` (`\n` for multi-line, `font_size` to resize). Placement is controlled by `anchor` (below); the result includes **`label_bbox`** — the exact pill bbox — so you can verify placement without guessing. |
| `clear` / `undo` / `list` | — | Remove all (or one specific annotation with `id=`) / remove latest / show current annotations with their ids. |

**Text label placement (`anchor`):** for a **region** target (element_id or x/y/width/height) the default is `"below"` (centered under the target, `padding` px gap); for a **point** target (x/y only) the default is `"tl"` (label's top-left at the point). Accepted values: `tl`, `tc`, `tr`, `ml`, `mc`, `mr`, `bl`, `bc`, `br` (label corner/edge aligned to the target's corresponding corner/edge — for point targets the point itself), plus `above`, `below`, `left`, `right` (centered alongside the target with a `padding` px gap). Use `anchor="above"` for elements near the bottom of the screen, `"br"`/`"bl"` to keep labels inside the screen edge, etc.

**Text label background:** labels are drawn as **bare text with a contrast outline by default** (no pill). Pass `background=true` for the default dark pill, or `background_color="#RRGGBB"`/`"red"` etc. for a custom pill color — use a background only when the underlying pixels would hurt readability.

- Coordinates follow the usual rules: screen-absolute physical pixels by default; `coord_space="window"` + `hwnd` for window-relative. OCR-located targets: pass the match's **`screen_rect`** as `x`/`y`/`width`/`height`.
- `color` accepts names (`red`, `orange`, `yellow`, `green`, `blue`, `cyan`, `magenta`, `pink`, `purple`, `white`, `black`, `gray`) or `#RRGGBB`/`#RRGGBBAA`. Defaults: box=blue, circle/pen=red, highlight=translucent yellow, text=white.
- Annotations work even when the border glow is disabled (`WINCUA_OVERLAY=0`) — they force-start the overlay thread.
- In `run_steps`, annotate steps resolve live UIA selectors (`query`/`role`/`roles`/`automation_id_prefix`), `element_id`, or explicit coordinates — not OCR text. For OCR-located targets, run `ocr` first, then pass the match's `screen_rect` as `x`/`y`/`width`/`height`.
- Batch the reveal into one turn with `run_steps`, e.g. circle an element + label it:

```json
{
  "steps": [
    {"action": "annotate", "kind": "circle", "query": "26.4", "role": "ListItem", "color": "green"},
    {"action": "annotate", "kind": "text", "text": "Found: version 26.4", "query": "26.4", "role": "ListItem", "anchor": "below"}
  ]
}
```
