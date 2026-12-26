"""The contract between the parts of Wake: events in, frames out.

Every coordinate is a physical pixel on the virtual desktop, the same space the tools use.
Colours are straight (not premultiplied) RGB floats in 0..1. This module imports nothing heavy.

Events are one JSON object per line. "t" is the type; unknown types and keys are ignored.

Server -> wake:
  begin     mode: "control" | "background". A tool call started. Repeats freely.
  idle      No tool is running, but the session is still open.
  end       Session over: release control.
  hold      Session over, but annotations remain: keep only the status bar.
  stop      The user pressed Escape: drop everything now.
  intent    kind: "click" | "drag" | "move" | "scroll" | "type". Sent before acting.
            x, y; rect (target, or null); travel_ms (how long the cursor has to get there).
  press     x, y, button: "left" | "right" | "middle", clicks. The click happened.
  drag      x, y, to_x, to_y, ms. The button is down and moving for ms.
  scroll    x, y, dx, dy (wheel notches, same signs as the scroll tool).
  type      rect or null, x, y, chars, ms. Typing starts and should take ms.
  type_end  Typing finished or failed.
  keys      keys: ["Ctrl", "S"], repeat.
  look      kind: "capture" | "ocr" | "tree", rect. Reading starts.
  found     kind: "ocr" | "tree", rects: [[x, y, w, h], ...] (at most MAX_FOUND).
  wait      on: true | false. Waiting for the screen or for text.
  say       text (headline from tell_user, or null to clear).
  action    text (line 2), step, steps (1-based progress, or null outside run_steps).
  mark      rect, color: [r, g, b]. An annotation was drawn there.
  watch     hwnd or null. The window being worked on in background mode.
  quit      Exit.

Wake -> server:
  ready     The first window exists and events are being handled.
  stop      The Stop button in the porthole was pressed.
  failed    reason. Wake is about to exit; use the classic overlay.
"""

from __future__ import annotations

from dataclasses import dataclass, field

ACT = (0.043, 0.533, 0.325)  # the agent, and the one thing it chose
SENSE = (0.106, 0.427, 0.902)  # the agent while it only looks or waits; as bright as ACT, so only the hue moves
NEUTRAL = (0.56, 0.56, 0.58)  # everything it is only looking at; shows on white and on black
MAX_FOUND = 160
RESUME_WINDOW_S = 90.0

RectF = tuple[float, float, float, float]  # x, y, width, height


@dataclass(frozen=True, slots=True)
class Monitor:
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0  # 1.0 at 100% display scaling
    work: tuple[int, int, int, int] | None = None  # work area: x, y, width, height


@dataclass(slots=True)
class Wave:
    """A travelling ring around (x, y) that bends the desktop under it."""

    x: float
    y: float
    radius: float
    width: float  # thickness of the band
    bend: float  # peak displacement in px; 0 = light only
    light: float  # 0..1 brightness of the crest
    color: tuple[float, float, float] = ACT


EVERYWHERE = 1e6


@dataclass(slots=True)
class Rim:
    """A band of glass along the edges of one monitor, lit from the screen edge inwards.

    A circle around (x, y) divides it: inside, the rim has `color`; outside, `outer` at `outer_light`.
    That is how light and colour spread from the agent's pointer and run back to it.
    """

    rect: RectF
    depth: float  # px from the screen edge to where the light ends
    light: float  # 0..1
    color: tuple[float, float, float] = ACT
    bend: float = 0.0  # px the desktop is pulled in at the screen edge; 0 = light only
    x: float = 0.0
    y: float = 0.0
    radius: float = EVERYWHERE
    feather: float = 1.0  # px over which the circle's border blends
    outer: tuple[float, float, float] = ACT
    outer_light: float = 0.0
    ripple: float = 0.0  # extra bend where the circle's border crosses the rim


@dataclass(slots=True)
class Cursor:
    """The agent's pointer: a solid arrow whose tip (x, y) is the exact hot spot.

    Shapes blend: `caret` and `wheel` go from 0 (arrow) to 1.
    """

    x: float
    y: float
    size: float  # height of the arrow in px
    opacity: float = 1.0
    lean: float = 0.0  # radians around the tip
    press: float = 0.0  # 1 = button down
    caret: float = 0.0  # typing: a vertical bar on the hot spot
    wheel: float = 0.0  # scrolling: a pill with a dot running along it
    wheel_angle: float = 1.5708
    wheel_pos: float = 0.0  # -1..1, where the dot is
    busy: float = 0.0  # waiting: a small ring beside the arrow
    spin: float = 0.0  # rotation of that ring, radians
    color: tuple[float, float, float] = ACT


@dataclass(slots=True)
class Edge:
    """The outline of a rounded rectangle.

    `progress` 0..1 is how much of it is drawn, growing both ways from `start`
    (0..1 clockwise from the top-left corner).
    """

    rect: RectF
    radius: float
    thickness: float
    progress: float = 1.0
    start: float = 0.0
    opacity: float = 1.0
    bloom: float = 0.0  # px of soft light outside the line
    color: tuple[float, float, float] = ACT
    corners: float = 0.0  # if set, draw only this many px either side of each corner


@dataclass(slots=True)
class Glint:
    """A flat rounded patch: the fill of a chosen control, a typing progress bar, a dot."""

    rect: RectF
    radius: float
    opacity: float
    color: tuple[float, float, float] = NEUTRAL


@dataclass(slots=True)
class Trail:
    """A solid ribbon, `width` wide at the last point.

    `tail` is the width and opacity left at the first point: 0 = tapers away, 1 = even.
    """

    points: list[tuple[float, float]]
    width: float
    opacity: float = 1.0
    tail: float = 0.0
    color: tuple[float, float, float] = ACT


@dataclass(slots=True)
class Panel:
    """An opaque surface with a hairline border and a soft shadow."""

    rect: RectF
    radius: float
    opacity: float
    fill: tuple[float, float, float]
    border: tuple[float, float, float, float]  # r, g, b, strength


@dataclass(slots=True)
class Sprite:
    """An uploaded image. `image` is a key that was handed to Renderer.set_image."""

    image: str
    rect: RectF
    opacity: float = 1.0


@dataclass(slots=True)
class Frame:
    """Everything visible at one instant. Drawn in the order of these fields."""

    waves: list[Wave] = field(default_factory=list)
    rims: list[Rim] = field(default_factory=list)
    trails: list[Trail] = field(default_factory=list)
    glints: list[Glint] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    panels: list[Panel] = field(default_factory=list)
    top_glints: list[Glint] = field(default_factory=list)  # above panels
    top_edges: list[Edge] = field(default_factory=list)  # above panels
    sprites: list[Sprite] = field(default_factory=list)
    cursors: list[Cursor] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (
            self.waves or self.rims or self.trails or self.glints or self.edges or self.panels
            or self.top_glints or self.top_edges or self.sprites or self.cursors
        )

    @property
    def refracts(self) -> bool:
        """True if drawing this needs the live desktop."""
        return any(w.bend for w in self.waves) or any(r.bend or r.ripple for r in self.rims)


# Interfaces, with the exact signatures the other parts call.
#
# renderer.py
#   class Renderer:
#       def __init__(self, monitors: list[Monitor], *, hidden_from_capture: bool = True) -> None
#           Creates one click-through, non-activating, topmost window per monitor. Raises on failure.
#       def set_image(self, key: str, image: PIL.Image.Image | None) -> None   (None frees it)
#       def draw(self, frame: Frame) -> None      Draws and presents; hides windows when frame.empty.
#       def wait_for_vsync(self, timeout_ms: int = 50) -> None
#       def close(self) -> None
#   def render_offscreen(frame: Frame, backdrop: PIL.Image.Image, images: dict[str, PIL.Image.Image],
#                        origin: tuple[int, int] = (0, 0)) -> PIL.Image.Image
#       The same shaders over a still picture, composited the way the desktop would show it.
#       Used by tests and for judging the look; touches no window.
#
# scene.py
#   class Scene:
#       def __init__(self, monitors: list[Monitor], *, reduced_motion: bool = False,
#                    dark: bool = True, cursor: tuple[float, float] = (0, 0)) -> None
#       def handle(self, event: dict, now: float) -> None
#       def user_moved(self, x: float, y: float, now: float) -> None     Physical mouse movement.
#       def set_porthole(self, view: RectF | None, source: RectF | None) -> None
#           Where the porthole's picture is on screen, and the window rect it shows. While set,
#           background-mode effects are mapped from source into view, at bend 0.
#       def frame(self, now: float) -> Frame
#       def next_wake(self, now: float) -> float | None
#           0 = animating, draw every vsync. A positive number = seconds until something changes.
#           None = nothing will change until the next event.
#       hides_cursor: bool                        True while the agent's cursor stands in for the pointer.
#       action_text: str                          Current line 2, for the porthole.
#       def take_images(self) -> dict[str, PIL.Image.Image | None]        New or freed images.
#
# motion.py  (pure functions, also imported by the server, so no Pillow or ctypes)
#   def travel_ms(distance: float, target_size: float, scale: float = 1.0) -> int      0..160
#
# client.py
#   class WakeClient:
#       def start(self) -> bool
#       def send(self, event_type: str, **fields) -> None        Never blocks, never raises.
#       alive: bool
#       on_stop: Callable[[], None] | None
#       on_failed: Callable[[], None] | None
#       def close(self) -> None
