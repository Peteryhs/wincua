---
name: wincua
description: "Drive Windows desktop applications reliably using the wincua MCP server (UIA tree, offline WinRT OCR, screen capture, SendInput, and UIA action patterns)."
---

# wincua Operating Guide

Use this workflow when controlling Windows apps through the `wincua` MCP server.

## 1. Core Loop (Plan -> Act by name -> Verify)

1. **Plan.** For a task of several actions, settle on the steps and on what the screen should show at the end before touching anything. Mark the steps that can't be undone (send, delete, pay, overwrite) and look at the screen right before each of those. Keep it short, and change it when the app surprises you.
2. **`list_windows(filter=...)`** gives the target `hwnd`. Use `min_width`/`min_height` to skip helper windows.
3. **Act by name.** `click(query="Save", hwnd=...)`, `type_text("...", query="File name", hwnd=..., select_all=True)`. No tree call is needed first, and the window is brought to the front for you. Batch predictable steps with **`run_steps`** (Section 7).
4. **Look only when you need to**, with the lightest tool that answers the question:
   - **`get_ui_tree(hwnd)`** for controls and their state; add `query`, `roles`, or `automation_id_prefix` to narrow it.
   - **`ocr(hwnd=...)`** for text that is drawn rather than exposed as controls.
   - **`look(hwnd)`** for anything without a name: game boards, tiles, icons, canvases. It describes the window in words, so you need no picture.
   - **`capture(inline=True)`** only when layout or images matter.
5. **Verify.** Read the action's own result first: `now_in_front` names a window that opened or took over, and `is_checked`/`is_selected` are the state after the click. Otherwise use `wait_settled` or `observe_after="tree" | "ocr"`. Never assume an edit worked.

### Errors that need a decision

- **`ambiguous_element`** - several elements fit equally well. The message lists their ids and positions; use an id, add `role`, or pass `index` (0-based).
- **`element_not_found`** - the message lists the closest names. Use one of those, scroll, or look with `ocr`/`capture`.
- **`focus_failed`** - the target window could not be brought to the front, so nothing was sent. Look for a dialog in front of it (`list_windows`) or an elevated window, then retry.
- **`uia_timeout`** — the app did not answer. The message says whether the action was cancelled before it started (safe to retry) or may still take effect (re-observe first, or you may do it twice).

## 2. Finding Elements

- **How `query` matches:** the exact name wins, then names starting with it, then names containing it, then value and automation id. If no control matches, text that is only visible as pixels is found with OCR, exact matches only.
- **Ids last.** An element keeps its id across `get_ui_tree` calls until it disappears or its list row shows something else; then you get **`stale_element_id`** and need to find it again.
- **The tree is compact by default:** `id`, `role`, `name`, `at` (screen x, y of its middle), and state that is not the default. `in` names the surrounding group when two controls look the same. `compact=False` adds rects and automation ids.
- **Only what is on screen is listed.** Pass `offscreen=True` for controls scrolled out of view.
- **Read state directly from the tree** instead of taking extra screenshots: check `is_selected`, `toggle_state` (`"off"`/`"on"`/`"indeterminate"`), `is_checked`, `value`, `focused`, `enabled`, and `clipped`.
- **Checkboxes, switches, radio buttons:** `click(query="Keep a copy", hwnd=..., checked=True)` sets the state and does nothing if it is already right, so you never toggle by mistake.
- **Nameless list/tree rows:** `wincua` falls back to `Value`, `LegacyIAccessibleName`, and child text for `ListItem`/`TreeItem`/`DataItem`. If a custom-painted list still has empty names, use `ocr` instead of guessing rows.

## 3. Clipped & Off-Screen Controls

- Before clicking an `element_id` with `method="send_input"`, `wincua` checks live scroll-container viewports and tries `ScrollItemPattern.ScrollIntoView()`. If it remains outside the viewport, it raises **`element_clipped`** instead of clicking the wrong pixel.
- **Fastest fix for Qt/Win32 dialogs** (radios, checkboxes, buttons, list items): call **`click(element_id="...", method="uia")`** to invoke `SelectionItem`/`Toggle`/`Invoke`/`ExpandCollapse` directly — works even when the control is clipped or scrolled out of view.
- Otherwise scroll the container or use keyboard navigation (click a visible sibling -> verify `focused: true` -> arrow keys -> verify focus -> `space`/`enter`).

## 4. Coordinate Space Rules

- **Default is always screen-absolute physical pixels (`coord_space="screen"`)** across `click`, `move`, `scroll`, `type_text`, `capture`, `ocr`, and `wait_settled` — **even when `hwnd` is passed**. Passing `hwnd` focuses the window without shifting coordinates.
- Pass **`coord_space="window"`** explicitly only when supplying coordinates relative to `hwnd`'s top-left corner (for example the picture-relative `rect` from `ocr(compact=False)`).
- **OCR rects:** lines carry **`screen_rect` (screen-absolute)**; `compact=False` adds words and a `rect` relative to the picture. Always use `screen_rect` for `click`/`annotate` targets so a window move between the OCR call and the action cannot silently shift your aim.
- Float coordinates are rounded cleanly, so you do not need to round manually.

## 5. Screenshots & OCR

- **Covered windows:** with `hwnd`, `capture`, `ocr`, and `wait_settled` read a covered window directly (`source: "window"` in the `capture`/`ocr` result), so you don't need to focus it just to look. Without `hwnd` you get visible pixels, whatever is on top. Read any `note` in the result: browsers and Electron apps stop updating while fully covered, so the picture can be old. Minimized windows return `window_minimized`; call `focus_window` first.
- **Captured files are temporary.** Read a returned `path` right away; it is deleted once no tool has been called for about 2 minutes. `inline=True` returns `path: null` unless the user configured a capture folder.
- **Do not eyeball click coordinates from downscaled inline images.** Full-screen inline JPEGs are resized (check `scale_x`/`scale_y` if you must map image pixels). For precise aiming, always prefer **`query`**, **`element_id`**, or **`ocr` `screen_rect` centers**.
- **Use fuzzy matching on OCR text** (e.g. punctuation/case glitches like `"26.4.1"` -> `"26.41"`, `"0.20.0"` -> `"0.20.o"`, `"Update"` -> `"pdate"`).
- **OCR output is lines only by default.** `compact=False` adds every word with its own rect; `max_lines=N` caps the line count. `run_steps` with `observe_after="ocr"` already uses compact mode capped at 60 lines.
- **No picture after `capture(inline=True)`?** Some apps pass on only the details (size, scale) and drop the image. Don't retry or read the PNG as text; use `look` instead.
- **Seeing without a picture (`look`):** read `text` for the instructions on screen, then `boards` and `things`. In a board, `map` shows where each cell is and `cells` groups the ids that look alike, so "click all red" is one group and "find the odd one" is the group with a single id. The same symbol letter means the same drawing. Click with `click(element_id="v12")`, and batch clicks that don't depend on each other in `run_steps`. If each click changes the board, look after each one: `changed` says what happened, and `screen_changed: false` on a click means nothing visible did. `stale_element_id` means the thing looks different now, so look again. Icon names and single characters are best guesses. Clicking these ids needs normal mode.
- **One colour only (`find_color`):** click each match's **`at`** (screen-absolute). Compare size and `color` to tell tiles from other things in that colour, and pass a `region` around the board if there are too many. Call it again after clicking: the board may have moved or changed. Clicking `at` needs normal mode, not background mode.
- **Avoid base64 bloat:** Do not wrap `capture(inline=True)` results inside larger JSON return objects in host sandboxes, or the single image block can push outputs over client size limits and trigger truncation. Return the capture directly, or pass `inline=False` when you only need the file path.

## 6. Typing, Hovering, Scrolling, and Settling

- **Typing (`type_text`):** Pass `query`, `element_id`, or `(x, y)` so `wincua` clicks the field first — Electron/Chromium apps often report UIA focus when OS keyboard focus is elsewhere. `method="send_input"` sends paced real keystrokes (`delay_ms=8`; raise if a slow app drops keys). For long or multi-line text, prefer **`method="paste"`** (clipboard Ctrl+V with auto-restore, `clipboard_restored: false` if the user's previous content could not be fully put back — instant and byte-exact in WinUI Notepad & Electron). Use `method="uia_set_value"` only for native Win32 fields where app-internal draft state won't be bypassed. Verify the resulting text via `value` or `ocr` before moving on.
- **Hover menus (`move`):** Use **`move(x, y, dwell_ms=150)`** — never small drags — to open hover submenus without clicking a row.
- **Scrolling (`scroll`):** Sign convention is `delta_y > 0` up, `delta_y < 0` down, `delta_x > 0` right, `delta_x < 0` left. Always inspect **`element_under_cursor`**, **`changed`**, and **`visual_diff`**. If 2 scrolls report `changed: false`, stop repeating pixel scrolls and switch to `click(..., method="uia")` or keyboard navigation.
- **Waiting (`wait_settled`):** `{settled: true, window_closed: true}` is a **normal return** (not an error) when a dialog closes before or during the wait. Small changes such as spinners keep it waiting (a blinking text caret does not); on `settled: false`, `last_change_rect` shows what was still moving. For windows with constant animation, pass a `region` that excludes it.
- **Retry cap:** After 3 failed attempts with the same strategy (or 2 no-op scrolls), switch approaches (UIA pattern, keyboard navigation, or OCR) instead of retrying blindly.
- **Key chords (`press_key`):** modifiers joined with `+` then the key — `"ctrl+a"`, `"ctrl+shift+esc"`, `"win+r"`, `"alt+f4"`. Modifiers: `ctrl`/`control`, `lctrl`, `rctrl`, `shift`, `lshift`, `rshift`, `alt`/`menu`, `lalt`, `ralt`, `win`/`super`/`meta`, `lwin`, `rwin`. Keys: `enter`/`return`, `esc`/`escape`, `tab`, `space`, `backspace`/`bs`, `delete`/`del`, `insert`/`ins`, `home`, `end`, `pageup`/`pgup`, `pagedown`/`pgdn`, `left`/`up`/`right`/`down`, `capslock`, `numlock`, `scrolllock`, `printscreen`/`prtsc`, `pause`, `f1`-`f24`, `a`-`z`, `0`-`9`; single characters also work, with Shift added when the character needs it (`"?"`, `"+"`). Literal `+` key: `"+"` or `"ctrl++"`.
- **Emergency stop (`Escape` / `user_aborted`):** Pressing physical `Escape` cancels control immediately (drops visuals, restores the mouse cursor, wipes annotations, and aborts in-flight waits). If any tool returns `user_aborted`, STOP all GUI actions immediately, do not retry, and report to the user that control was released.
- **What the user sees & `tell_user`:** Wake puts a glow around the screen (green while you act, blue while you read or wait), shows a pointer moving to the target, outlines the control before the click, marks what `ocr`/`get_ui_tree` found in grey, and names the real action in a bar at the bottom (`Click "Save" in Notepad`, `Type 24 characters in "Name"`). Typed text is never shown. Pass `tell_user` on `click`, `type_text`, `press_key`, `scroll`, or `run_steps` when starting a new sub-task: one short present-tense sentence for the person watching, such as `"Saving the invoice as PDF"`. Do not set it on every call, and never put typed text or secrets in it.

### Background mode (the user keeps working)

If the user wants to use the PC while you work, call **`background_mode(enabled=True)`** before anything else. Mouse and keyboard input is then refused with `background_unavailable`.

- **Act by name or id:** `click(query=..., hwnd=...)`, `type_text(text, query=..., hwnd=...)`, `scroll(hwnd=...)`, also inside `run_steps`. OCR is not used to find a target here.
- **`type_text` sets the whole value.** A field that already has text returns `field_not_empty`; pass `select_all=True` only if replacing it is intended. Some web apps ignore values set this way, so check the result.
- **Not available:** coordinates, `click_text`, right/double-click, drag, hover, `press_key`, `press_enter`. Look for a button or menu item instead.
- **`focus_window`** only un-minimizes a window, behind the user's other windows.
- **Page elements missing from a browser or Electron app?** It suspends while fully covered. Ask the user to leave a strip of it visible, then read the tree again.
- **If a step can't be done this way, ask the user** before calling `background_mode(enabled=False)`. The user stops you with Ctrl+Alt+Esc (`user_aborted`).

## 7. Batching & Programmatic Tool Calling (When & How)

LLM round trips dominate latency — never burn 10 separate screenshot→click turns when the next steps are predictable.

### When to use what

| Approach | Use when | Why |
|---|---|---|
| **Single tool calls** | Unfamiliar screen layout, visual debugging, or right before an irreversible action (send, delete, pay, overwrite) | Lets you inspect before committing |
| **`run_steps`** | Predictable 2–8 step flow (open dialog + fill form + click, search + Enter + wait, `click_text` + `wait_for_text`, `scroll_until` target + click) | 1 LLM turn; live UIA/OCR resolution per step, fail-fast, `Escape`-aware, optional `observe_after` |
| **Host code execution** (e.g. Vibe's `run_typescript` over `tools.mcp_wincua.*`) | You need **branching or filtering** on live results (pick a specific version/row, conditional retry, check state before acting) | 1 LLM turn with real `if`/loops without flooding context with raw trees or images |

### `run_steps` recipes

Supported step actions: `focus_window` (`filter` switches to another window mid-batch), `wait_for_window`, `click` (`query`/`role`/`index`, `element_id`, or `x`/`y`; also `checked`, `method="uia"`), `click_text` (fuzzy WinRT OCR), `move`, `type_text` (`select_all=true`, `press_enter=true`), `press_key`, `scroll`, `scroll_until` (stops after 2 no-op scrolls), `wait_settled`, `wait_for_text`, `launch` (`path` or `app` — resolves App Paths registry/PATH, e.g. `{"action": "launch", "app": "notepad"}`; optional `args`), `annotate`, `sleep`. Mark non-critical steps `"optional": true`.

`annotate` steps take the same options as the tool (Section 8).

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
- **Prefer names over ids in batches:** `query`/`role` are looked up when the step runs, so they still work after a dialog opens or a list reloads.
- **Check `ok` and `failed_step_index`** after `run_steps` — if step 3 fails, steps 0–2 already ran, so re-observe before retrying.
- **Host sandbox hygiene:** never use `setTimeout` if unsupported (use `wait_settled` or `sleep` steps), and never wrap raw `capture(inline=True)` objects inside returned JSON summaries.
- **Respect `user_aborted`:** if physical `Escape` stopped the batch, stop immediately and report to the user.

## 8. Screen Annotations (`annotate`)

Use **`annotate`** when the user should see *where* something is: to answer "where do I click?", to walk them through steps they do themselves, or to point at what you found.

```json
{"query": "Export", "hwnd": 123456, "text": "Click here"}
```

Several marks in one call, numbered in the order the user should follow:

```json
{
  "hwnd": 123456,
  "items": [
    {"query": "Format", "text": "Pick PDF", "number": 1},
    {"query": "Pages", "text": "Check the range", "number": 2},
    {"query": "Export", "text": "Then export", "number": 3, "kind": "arrow"}
  ]
}
```

| Kind | Use it for |
|---|---|
| `box` (default), `circle` | Outlining a control or area |
| `arrow` | Pointing at something small; or pass `points` to draw your own |
| `highlight` | Marking text, or a stroke along `points` |
| `pen` | A free line through `points` |
| `text` | A label on its own at `x`/`y`, or next to a target |
| `update` | Changing the mark with `id`: new `text`, `color`, target, and so on |
| `clear`, `undo`, `list` | Removing all (or one `id`), removing the latest, listing them |

- **What to mark:** `query` with `hwnd`, `element_id`, or `x`/`y`/`width`/`height` (an OCR `screen_rect` fits directly).
- **Keep labels short.** They are placed where they cover the least; `side` (`below`, `above`, `right`, `left`) asks for one side. Leave colour and size alone unless the user wants something else.
- **All or nothing:** if one of the `items` can't be found, nothing is drawn and the error says which.
- Marks never block input, follow their window when it moves, hide while it is covered (`"visible": false` in `list`), and disappear with it. They do not follow scrolling: clear or update them after scrolling the content.
- They stay until you clear them or the user presses **Escape**. Clear them once they have served their purpose.
- They appear in `capture`, so you can check the result. `ocr` leaves their labels out, unless the window is read while covered, where they don't show anyway.
