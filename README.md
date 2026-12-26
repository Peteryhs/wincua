# wincua

Fast, reliable Windows Computer-Use MCP server (stdio transport) built with Python + `uv`.

- Per-Monitor V2 DPI aware (physical pixels end-to-end across mixed-DPI displays).
- `SendInput`-first input with `MapVirtualKeyW(MAPVK_VK_TO_VSC_EX)` scan codes, extended-key flags, guaranteed modifier cleanup, and UIPI elevation warnings.
- Dedicated STA UI Automation worker with `IUIAutomationCacheRequest` and element ids (`e1`, `e2`, ...) that stay valid until the element disappears.
- Offline `Windows.Media.Ocr` (WinRT) text + bounding boxes.
- File-backed screenshots by default (optional downscaled inline JPEG) so large base64 payloads don't overflow MCP client sandboxes. Captures in the temp folder use 256 colours to save space and are deleted once no tool has been called for 2 minutes (`WINCUA_CAPTURE_KEEP_MINUTES`, `0` keeps them), and when wincua exits; leftovers from a killed session go at the next start. Inline captures leave no file. A custom `--capture-dir` keeps full-colour files and is never cleaned up.
- **Covered windows**: `capture`, `ocr`, and `wait_settled` with an `hwnd` read a covered window directly, without bringing it forward. Minimized windows have no picture. Browsers and Electron apps stop updating while *fully* covered; leaving a strip visible avoids that.
- **Background mode** (`background_mode` tool, or `--background` / `WINCUA_BACKGROUND=1` to lock it on): keep using the PC while the agent works. See [below](#background-mode).
- Input is withheld with `focus_failed` when the target window can't be brought to the front, instead of landing in another app.
- **Wake on-screen presence** (default): a separate process puts a soft glow around the screen and shows a green pointer moving to each target, outlines the control before it is clicked, marks in grey what the agent can read, and names the real action in a bar at the bottom. Pointer and glow are green while the agent acts and turn blue while it only reads or waits. In background mode it shows a live preview window with a Stop button instead. It never takes focus, stays out of screenshots, and gives your real pointer back as soon as you move the mouse. If Wake cannot start or crashes, wincua falls back to the classic blue overlay automatically.
- **Classic overlay**: set `WINCUA_UI=classic` for the older Win32 blue border glow and cursor glow. Set `WINCUA_OVERLAY=0` to turn off all visual overlays except annotations and the Escape kill switch. `WINCUA_OVERLAY_IDLE_SEC=8` tunes the idle hold time.
- **Screen annotations** (`annotate` tool): the agent can point things out on your screen with outlines, arrows, highlights, and numbered labels, by naming the control. Labels go where they cover the least. Marks let clicks through, follow their window, hide while it is covered, and stay until the agent clears them or you press **Escape**. They work even with `WINCUA_OVERLAY=0` and appear in captures so the agent can check them (`WINCUA_ANNOT_IN_CAPTURE=0` keeps them out).
- **Acting by name**: `click`, `type_text`, `move`, `scroll`, and `annotate` take `query="Save"` with an `hwnd`, without reading the window first. If several controls fit, the agent gets the candidates instead of a guess; text that exists only as pixels is found with OCR.
- Physical **Escape** kill switch ends control immediately (ignores injected `press_key("esc")`; drops visuals, stops typing, drags, and key repeats mid-way, cancels in-flight waits, wipes annotations, and returns `user_aborted` until quiet for `WINCUA_ABORT_RESET_SEC=10`; set `WINCUA_ESC_ABORT=0` to disable).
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

## Wake Settings

| Variable | Values |
|---|---|
| `WINCUA_UI` | `wake` (default), `classic` (old blue glow). `WINCUA_OVERLAY=0` still turns all overlays off except annotations and the Escape hook. |
| `WINCUA_PACE` | `natural` (default: wait for the pointer to arrive, at most 160 ms), `fast` (never wait). |
| `WINCUA_PORTHOLE` | `1` (default: show a live preview window with a Stop button in background mode), `0`. |
| `WINCUA_CURSOR_HIDE` | `1` (default: hide the normal pointer while the agent has control), `0` (keep it visible). Applies to both overlays. |

For a tour with moving clips, open [docs/wake-demo.html](docs/wake-demo.html) in a browser. To preview Wake on your own screen without an agent:

```powershell
uv run python -m wincua.wake.demo
```

To switch back to the classic blue border glow, set `WINCUA_UI=classic` before starting `wincua` or `wincua-tray`.

## Tools

| Tool | Purpose |
|---|---|
| `list_windows` | List visible, non-cloaked top-level windows with physical bounds and focus state; `min_width`/`min_height`/`include_minimized=False` filters cut the noise. |
| `focus_window` | Bring `hwnd` to foreground without un-maximizing it; warns if target is elevated (UIPI). |
| `background_mode` | Turn background mode on or off, or report whether it is on. |
| `capture` | Save a window, region, or monitor as PNG (`coord_space` defaults to `screen`), or return a downscaled inline JPEG. `source`: `auto` reads a covered `hwnd` directly, `screen` always reads visible pixels, `window` always reads the window itself. |
| `get_ui_tree` | List a window's controls with id, role, name, state, and position, on screen only unless `offscreen=True`. Filters: `query` (best match first), `roles`, `automation_id_prefix`. `compact=False` adds rects and automation ids. |
| `ocr` | Offline `Windows.Media.Ocr` (same `source` option as `capture`). Returns lines with `screen_rect` for targeting; `compact=False` adds words and picture-relative rects, `max_lines=N` caps output. |
| `look` | Describe a window in words for agents that can't see pictures: its text, boards of tiles as a text map, icons, and shapes, each with an id to click. Looking again lists what changed. |
| `find_color` | Find areas of one colour (a name such as `red`, or `#rrggbb`) and return where to click each. |
| `click` | Click, double-click, right-click, or drag at a target given by `query`, `element_id`, or `x`/`y` (screen-absolute unless `coord_space="window"`). `checked=True/False` sets a checkbox or radio button. Reports `now_in_front` and the new state. `method="uia"` activates a control without the mouse. |
| `move` | `SendInput` cursor move/hover without clicking (for hover submenus). |
| `scroll` | `SendInput` vertical/horizontal mouse wheel scrolling with `element_under_cursor` and `changed`/`visual_diff` diagnostics. |
| `type_text` | Paced `SendInput` typing (`delay_ms=8`, real VKs + Unicode fallback), `method="paste"` (Ctrl+V, then restores the previous clipboard including images and files; `clipboard_restored` reports whether everything came back), or `method="uia_set_value"`. |
| `press_key` | Single key or chord (`ctrl+a`, `shift+enter`, etc.) with scan codes and modifier cleanup. |
| `wait_settled` | Poll full-resolution frame diffs until changes stop for `quiet_ms`, ignoring a blinking text caret; on timeout `last_change_rect` shows what was still moving (returns `{settled: true, window_closed: true}` if hwnd is closed). |
| `annotate` | Mark things on the user's screen: `box`, `circle`, `highlight`, `arrow`, `pen`, `text`, each with an optional label (`text`) and `number`. `items` marks several at once; `update`, `clear`, `undo`, and `list` manage them. |
| `run_steps` | Fail-fast, Escape-aware multi-step batch runner (`focus_window`, `wait_for_window`, semantic `click`, fuzzy `click_text`, `type_text`, `press_key`, `scroll_until`, `wait_for_text`, `launch` an app by path/name, `annotate`, `observe_after`). |

## Background mode

Windows has one mouse pointer and one keyboard focus, so normal control and your own work collide. In background mode the agent acts through UI Automation instead, and any mouse or keyboard input is refused with `background_unavailable`.

| Works | Does not work |
|---|---|
| Reading windows, including covered ones | Clicking by coordinates or by OCR text |
| Clicking buttons, checkboxes, tabs, and list items | Right-click, double-click, drag, hover |
| Filling in a text field (sets the whole value) | Key presses and shortcuts, including Enter |
| Scrolling, waiting, launching apps | Apps that expose no UI Automation elements |

- There is no glow, and plain Escape stays yours. Stop the agent with **Ctrl+Alt+Esc**.
- Browsers activate themselves when a page element is used. wincua hands focus back within about 10 ms each time, but a key pressed at that instant can still go to the browser.
- Keep a strip of a browser or Electron window visible, or its page suspends and cannot be read. Starting Edge or Chrome with `--disable-backgrounding-occluded-windows` also avoids this.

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
- Enforces PKCE `S256`, joint access/refresh revocation, CSRF + `X-Frame-Options: DENY` headers, and a strict Google `redirect_uri` allowlist (`--allow-redirect-host` to add a host if needed).
- Logins survive restarts, and last until 90 days without use. Only SHA-256 hashes of the tokens are saved, in `%LOCALAPPDATA%\wincua\oauth_tokens.json`. Stopping `wincua` blocks access but does not sign Gemini out: use **Sign Out Gemini** in the tray, or stop `wincua` and delete that file.
- Gemini keeps the same refresh token, as Google requires; clients registered without a secret get a new one on each refresh.

In Gemini Desktop App, open **Settings → Connectors → + Custom**, enter `https://<your-machine>.ts.net/mcp`, approve the OAuth page with the printed pairing secret, and stop both the tunnel and daemon when done (physical **Escape** aborts control immediately).

**Option C — System Tray App (no PowerShell window):**

```powershell
# Launch directly without a console window (pin or shortcut in shell:startup if desired)
.\.venv\Scripts\wincua-tray.exe
# Or via uv
uv run wincua-tray
```

Runs a zero-polling native Win32 tray icon that auto-detects your Tailscale hostname, manages `tailscale funnel --bg <port>` (reset on stop/quit), persists registered OAuth client IDs in `%LOCALAPPDATA%\wincua\oauth_clients.json` and hashed logins beside it, and lets you copy/rotate the pairing secret or sign Gemini out from the tray menu. Logs go to `%LOCALAPPDATA%\wincua\tray.log` (secrets are never logged).

**Option D — Installer for another x64 PC:**

```powershell
.\packaging\build.ps1   # needs uv; writes dist\wincua-setup-x64.exe
```

The installer contains its own x64 Python and every dependency, so the other PC only needs Windows 10 version 2004 or later and a signed-in Tailscale. It needs no administrator rights, adds a Start menu shortcut, and can start wincua at sign-in.

1. Copy `wincua-setup-x64.exe` over and run it. It is unsigned, so SmartScreen may need **More info → Run anyway**.
2. Leave **Start wincua now** ticked. If a Tailscale page opens, approve Funnel there; a tailnet admin may have to do it.
3. Right-click the tray icon, choose **Copy MCP URL**, and add it in Gemini under **Settings → Connectors → + Custom**.
4. When the pairing page opens, choose **New Pairing Secret** in the tray and paste it in.

Running a newer installer upgrades in place and keeps Gemini paired. Uninstalling removes the saved logins.

## Agent Skill / MCP Discovery

`wincua` ships an agent-agnostic operating guide at [src/wincua/skills/wincua/SKILL.md](src/wincua/skills/wincua/SKILL.md) and serves it over MCP in three ways so any client can consume it:

- **SEP-2640 Skills Extension (`io.modelcontextprotocol/skills`):** `skills/list`, `skills/get`, and `resources/read` on `skill://wincua/SKILL.md`.
- **Initialize instructions:** compact operating rules returned in `initialize.instructions`.
- **MCP Prompt:** `wincua-guide` via `prompts/list` and `prompts/get`.
