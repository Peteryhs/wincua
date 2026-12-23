# wincua

Fast, reliable Windows Computer-Use MCP server (stdio transport) built with Python + `uv`.

- Per-Monitor V2 DPI aware (physical pixels end-to-end across mixed-DPI displays).
- `SendInput`-first input with `MapVirtualKeyW(MAPVK_VK_TO_VSC_EX)` scan codes, extended-key flags, guaranteed modifier cleanup, and UIPI elevation warnings.
- Dedicated STA UI Automation worker with `IUIAutomationCacheRequest` and validated short-lived element handles (`e1`, `e2`, ...).
- Offline `Windows.Media.Ocr` (WinRT) text + bounding boxes.
- File-backed screenshots by default (optional downscaled inline JPEG) so large base64 payloads don't overflow MCP client sandboxes.
- Click-through, capture-excluded blue edge-fade overlay while active (set `WINCUA_OVERLAY=0` to disable or `WINCUA_OVERLAY_IDLE_SEC=8` to tune fade-out hold time).
- **Cursor glow**: while the overlay is active, a blue cursor glow tracks the mouse event-driven via a low-level mouse hook (no polling lag) and the real OS cursor is hidden through the Magnification API, so the glow fully replaces it — hovering over text no longer changes the visible cursor. Set `WINCUA_CURSOR_HIDE=0` to keep the real cursor visible.
- **Screen annotations** (`annotate` tool): the agent can draw click-through markup on your screen — boxes, circles, highlighter, pen strokes/arrows, and text labels with predictable anchor-based placement — so you can watch the screen instead of the chat. Annotations persist until `annotate(kind="clear")` (optionally `id=` to remove one) or physical **Escape**, work even with `WINCUA_OVERLAY=0`, and appear in `capture`/`ocr` by default so the agent can see and adjust them (set `WINCUA_ANNOT_IN_CAPTURE=0` to keep them out of captures). While annotations remain after activity ends, a **dim glow + "Press Esc to stop" banner stays on screen** instead of fading out; clearing the last annotation (or Escape) removes everything. Text labels are bare outlined text by default — `background=true`/`background_color=` adds a pill when readability needs it.
- Physical **Escape** kill switch ends control immediately (ignores injected `press_key("esc")`; hides the glow, cancels in-flight waits, wipes annotations, and returns `user_aborted` until quiet for `WINCUA_ABORT_RESET_SEC=10`; set `WINCUA_ESC_ABORT=0` to disable).
- Compatible with native Windows ARM64 (Python 3.12 via `uv`).

## Setup & Usage

```powershell
uv sync
uv run wincua
uv run pytest -v
```

### MCP Client Config

**Vibe (`~/.vibe/config.toml`):**

```toml
[[mcp_servers]]
name = "wincua"
transport = "stdio"
command = "uv"
args = ["--directory", "C:\\Users\\peter\\Work\\CUA", "run", "wincua"]
startup_timeout_sec = 30
tool_timeout_sec = 120
```

**Claude Desktop / JSON MCP config:**

```json
{
  "mcpServers": {
    "wincua": {
      "command": "uv",
      "args": ["--directory", "C:\\Users\\peter\\Work\\CUA", "run", "wincua"]
    }
  }
}
```

## Tools

| Tool | Purpose |
|---|---|
| `list_windows` | List visible, non-cloaked top-level windows with physical bounds and focus state; `min_width`/`min_height`/`include_minimized=False` filters cut the noise. |
| `focus_window` | Bring `hwnd` to foreground without un-maximizing it; warns if target is elevated (UIPI). |
| `capture` | Save visible desktop pixels (window/region/monitor) as PNG (`coord_space` defaults to `screen`; call `focus_window` if overlapped); optional downscaled inline JPEG. |
| `get_ui_tree` | Cached UIA tree walk with state, list/value text, `roles`/`automation_id_prefix`/`compact` filters, and per-snapshot handles (`stale_element_id` on reuse). |
| `ocr` | Offline `Windows.Media.Ocr` on visible desktop pixels returning lines, words, and bounding boxes; every line/word has `rect` (image-relative) and `screen_rect` (screen-absolute — use for targeting); `compact=True` drops word arrays, `max_lines=N` caps output. |
| `click` | `SendInput` click/drag (`coord_space` defaults to `screen` even with `hwnd`; pass `window` for relative coords; auto-scrolls or errors with `element_clipped`), or direct UIA action (`method="uia"`). |
| `move` | `SendInput` cursor move/hover without clicking (for hover submenus). |
| `scroll` | `SendInput` vertical/horizontal mouse wheel scrolling with `element_under_cursor` and `changed`/`visual_diff` diagnostics. |
| `type_text` | Paced `SendInput` typing (`delay_ms=8`, real VKs + Unicode fallback), `method="paste"` (Ctrl+V with clipboard restore), or `method="uia_set_value"`. |
| `press_key` | Single key or chord (`ctrl+a`, `shift+enter`, etc.) with scan codes and modifier cleanup. |
| `wait_settled` | Poll thumbnail frame diffs until changes stop for `quiet_ms` (returns `{settled: true, window_closed: true}` if hwnd is closed). |
| `annotate` | Draw on-screen annotations visible to the user: `box`/`circle` around a region or `element_id`, `highlight` marker (region fill or stroke), `pen` polyline with optional `arrow` (short final segments auto-extend to 40px so the head stays visible), `text` labels with `anchor` placement (`tl`…`br`, `above`/`below`/`left`/`right`; result returns the exact `label_bbox`) and optional pill `background`/`background_color`, plus `clear` (optionally `id=`)/`undo`/`list`. Click-through; visible in `capture`/`ocr` by default (`WINCUA_ANNOT_IN_CAPTURE=0` to exclude); cleared by physical Escape. |
| `run_steps` | Fail-fast, Escape-aware multi-step batch runner (`focus_window`, `wait_for_window`, semantic `click`, fuzzy `click_text`, `type_text`, `press_key`, `scroll_until`, `wait_for_text`, `launch` an app by path/name, `annotate`, `observe_after`). |

## Gemini Desktop App (HTTP Daemon, CLI Client & Tailscale Funnel)

Start the authenticated local Streamable HTTP daemon (outside any sandbox):

```powershell
uv run wincua --http --port 8765
# Optional: save captures into a folder mounted in Gemini Desktop
uv run wincua --http --port 8765 --capture-dir "C:\path\to\mounted\folder"
```

The server prints a random Bearer token (or set `$env:WINCUA_HTTP_TOKEN` beforehand).

**Option A — Local thin CLI client (no public tunnel):**

```powershell
$env:WINCUA_HTTP_TOKEN = "<printed-token>"
uv run wincua tools
uv run wincua call list_windows
uv run wincua call run_steps --file steps.json
```

**Option B — Connected Apps (Custom MCP app) with Hardened OAuth 2.1 + Tailscale Funnel:**

```powershell
# Terminal 1: expose local port 8765 over HTTPS
tailscale funnel 8765
# Terminal 2: start wincua with embedded OAuth 2.1 pairing
uv run wincua --public-url "https://<your-machine>.ts.net" --port 8765
```

- Prints a **256-bit one-time pairing secret** (never a 6-digit PIN).
- Pairing window auto-closes after **3 minutes** or **1 paired client**, and **locks permanently after 5 failed attempts** (restart `wincua` to unlock with a fresh secret).
- Enforces PKCE `S256`, rotating refresh tokens, joint access/refresh revocation, CSRF + `X-Frame-Options: DENY` headers, and a strict Google `redirect_uri` allowlist (`--allow-redirect-host` to add a host if needed).
- Tokens live in memory only — stopping `wincua` immediately revokes all access.

In Gemini Desktop App, open **Settings → Connectors → + Custom**, enter `https://<your-machine>.ts.net/mcp`, approve the OAuth page with the printed pairing secret, and stop both the tunnel and daemon when done (physical **Escape** aborts control immediately).

**Option C — System Tray App (no PowerShell window):**

```powershell
# Launch directly without a console window (pin or shortcut in shell:startup if desired)
.\.venv\Scripts\wincua-tray.exe
# Or via uv
uv run wincua-tray
```

Runs a zero-polling native Win32 tray icon that auto-detects your Tailscale hostname, manages `tailscale funnel --bg <port>` (reset on stop/quit), persists registered OAuth client IDs in `%LOCALAPPDATA%\wincua\oauth_clients.json` (tokens remain memory-only), and lets you copy/rotate the pairing secret from the tray menu. Logs go to `%LOCALAPPDATA%\wincua\tray.log` (secrets are never logged).

## Agent Skill / MCP Discovery

`wincua` ships an agent-agnostic operating guide at [src/wincua/skills/wincua/SKILL.md](src/wincua/skills/wincua/SKILL.md) and serves it over MCP in three ways so any client can consume it:

- **SEP-2640 Skills Extension (`io.modelcontextprotocol/skills`):** `skills/list`, `skills/get`, and `resources/read` on `skill://wincua/SKILL.md`.
- **Initialize instructions:** compact operating rules returned in `initialize.instructions`.
- **MCP Prompt:** `wincua-guide` via `prompts/list` and `prompts/get`.
