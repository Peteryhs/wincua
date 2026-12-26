# Wake: how the agent shows itself

A wake is the trace something leaves when it moves through water. That is the whole idea: **your screen is a still surface, and the agent moves through it.**

## Brainstorm

| Idea | Verdict |
|---|---|
| Better glow border, nicer cursor | Same thing with more polish. It says "something is on", never what or where. Added later, once its colour could say whether the agent is acting or only looking. |
| Mascot or orb that flies around | Covers content, says nothing true, gets old in a day. |
| Particle effects | Decoration. Costs battery, explains nothing. |
| **The desktop itself reacts** | **Chosen, for arrival, release, and stop only.** The overlay is invisible to screen capture, so the live desktop can be fed back in and bent. Used on every action it was too much. |
| **Show what the agent sees** | **Chosen.** Words found by OCR and controls found by UI Automation are marked where they really are. |
| **Show what it is about to do** | **Chosen.** The target is outlined before the click lands, so you can still press Esc. |
| **A window into background work** | **Chosen.** In background mode a small live view shows the covered app being operated while you keep working. |
| Sound | Not now. Unasked-for audio is annoying. |

## Rules

1. **Waves are for control changing hands:** arrival, release, stop. Everything in between is flat, small, and quick. The one thing that bends in between is the glass at the screen edge, while its colour changes.
2. **Every effect carries a fact:** where, what, how far along, or who is in control. If it carries none, it is cut.
3. **Green acts, blue looks.** Deep green `#0B8853` is the agent: its pointer, the control it chose, progress, and the glow at the screen edge. The pointer, the glow, and the dot in the bar turn blue `#1B6DE6` while it only reads or waits, so blue means nothing is being clicked or typed. Both are about equally bright, so only the hue moves. What it finds is grey, and only the one it picks turns green.
4. **Still when nothing happens.** No endless pulsing. A static screen costs no rendering.
5. **Your hand always wins.** Touch the mouse and the normal pointer is back at once.
6. **Never in the way.** Click-through, never takes focus, never in a screenshot. The one exception is the porthole, which has a real Stop button.
7. **Failure is boring.** If the GPU path fails for any reason, the old overlay takes over and the tools keep working.
8. **Reduced motion** (Windows "Animation effects" off) means no displacement and no travel: fades only.

Reading this as: an overlay for a person watching their own PC being operated, calm enough to work next to. ENERGY 2, RHYTHM 2, MOTION 3.

## What the user sees

All sizes are in `u` (1u = 1 px at 100% scaling). Times are targets; tune by eye, not by more effects.

| Moment | What happens | Fact it carries |
|---|---|---|
| **Arrival** | One wave leaves the pointer and crosses the whole screen in 900 ms. Where it reaches the edges it leaves a green glow (46u deep) that bends the desktop like glass and then comes to rest. The pointer becomes a solid green arrow with a white rim. The bar rises. | The agent has control, and it starts here |
| **Resume** (under 90 s since last use) | No big wave. Pointer, edge, and bar fade in over 200 ms. | Same session continues |
| **Travel** | The arrow glides on a slight arc in at most 160 ms, with a solid tapered trail. The trail is computed from the path, not from past frames, so it has no kinks. | Where it is going |
| **Target** | A green outline tightens around the control and a faint tint fills it. If it was already outlined in grey, that outline turns green. | What will be clicked |
| **Press** | The arrow dips, and a small ring (26u) spreads from its tip in 380 ms. Double-click: two rings. Right-click: hollow ring. | It clicked, here |
| **Drag** | A line runs from the start to the pointer and is pulled in on release. | What moved where |
| **Scroll** | The arrow becomes a small wheel with a dot moving in the scroll direction. | Direction |
| **Type** | The pointer makes way so the text stays readable. A line fills along the bottom of the field in step with the characters sent. Without a known field, the pointer is a thin beam. | How much is left |
| **Look** | Four grey corner marks settle on the window. Looking again keeps them where they are; they never restart or stack. | Where it is looking |
| **Found** | Words get a faint grey fill, controls a thin grey outline, which dims after 0.8 s. | What it can see |
| **Blue** | While it reads, chooses from what it found, or waits for more than 0.35 s, blue runs around the edge glow from the pointer outwards in 620 ms, bending the glass as it passes. It stays for at least 1 s, unless the agent acts: then green runs back at once. A plain screenshot does not change the colour. | Nothing is being clicked or typed |
| **Wait** | A small ring turns next to the arrow (30 fps). | It is waiting, not stuck |
| **Release** | The edge light and a wave run *inward* and meet at the pointer in 600 ms. | Control is yours, and your pointer is here |
| **Stop (Esc)** | Next frame: every effect is dropped and the normal pointer is back. One fast 240 ms wave. The bar reads "Stopped. You have control." for 1.4 s. | It heard you |
| **Background** | Nothing on the desktop. A porthole in the bottom-right shows the covered window live, with the pointer and outline drawn inside it, the current action, and a Stop button. | What it is doing behind your windows |

### Status bar

Bottom centre, 20u above the work area. It moves to the top when the target or pointer comes near it. One line in an opaque capsule, 40u high, so its contrast never depends on the wallpaper. Follows the Windows light or dark app theme. Font: Segoe UI Variable, because it has to be instantly readable and belongs to the system.

- Left: a dot, green or blue like the pointer. During `run_steps` it is a ring that fills clockwise, one part per finished step.
- Bold, optional: what the agent says it is doing (`tell_user`).
- Grey: the real action, from real data, such as `Click "Save" in Notepad`. Never invented, never the typed text. Without a headline it is shown in bold.
- Right: `Esc to stop`, or `Esc to clear` when only annotations are left.
- Widths snap to steps of 32u so the capsule does not twitch. No em dashes in any text.

### Annotations

Drawn by `annotations.py` and shown by `overlay.py`, not by the wake process, because they have to appear in captures.

- Same green, same font, same capsule as the bar, so they read as the same voice.
- The marked control itself stays uncovered: outlines sit just outside it, highlights are light.
- A label goes below, above, right, or left of its target, whichever covers the least: other marks, targets of the same call, and what the app shows there all count.
- Marks belong to a window. They move with it, hide when their target is covered, and go when it closes.

## Architecture

```
MCP server process                         wake process (python -m wincua.wake)
  tools / actions / steps                    runtime.py   pump, raw input, stdin, cursor hiding
  overlay.py  Esc hook, abort, annotations     scene.py   events -> animation state -> Frame
  wake/client.py  -- JSON lines, stdin -->     renderer.py + wake.hlsl   Frame -> D3D11 / DirectComposition
                 <-- JSON lines, stdout --     porthole.py   live thumbnail window
```

A separate process, because Python work in the server would make animation stutter, and because a graphics crash must never take the tools down. If the server dies, stdin closes, and the wake process restores the pointer and exits.

`src/wincua/wake/model.py` is the contract between the parts. Change it only by agreement.

### Files and owners

| Owner | Files |
|---|---|
| Engine | `wake/gpu.py`, `wake/renderer.py`, `wake/wake.hlsl`, `tests/test_wake_renderer.py` |
| Choreography | `wake/motion.py`, `wake/scene.py`, `wake/text.py`, `wake/demo.py`, `tests/test_wake_scene.py` |
| Runtime | `wake/runtime.py`, `wake/porthole.py`, `wake/__main__.py`, `tests/test_wake_runtime.py` |
| Integration | `wake/client.py`, edits to `server.py`, `actions.py`, `steps.py`, `overlay.py`, `capture.py`, `ocr.py`, `uia.py`, `tray.py`, `tests/test_wake_client.py`, existing tests, README, SKILL.md |

### Settings

| Variable | Values |
|---|---|
| `WINCUA_UI` | `wake` (default), `classic` (old glow). `WINCUA_OVERLAY=0` still turns everything off. |
| `WINCUA_PACE` | `natural` (default: wait for the pointer to arrive, at most 160 ms), `fast` (never wait) |
| `WINCUA_PORTHOLE` | `1` (default), `0` |

### Budgets

- Nothing animating: no frames drawn, under 0.5% CPU.
- Animating: under 3 ms of CPU per frame, 120 fps on the development machine (Adreno X1-85, 2880x1800).
- Desktop duplication runs only while something refracts. The edge glow bends the desktop only during arrival, release, and a change of colour; at rest it is light alone.
- A tool call never blocks on the wake process, whatever state it is in.
