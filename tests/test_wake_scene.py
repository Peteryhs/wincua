"""Headless tests for Wake choreography (motion, text, bar, scene)."""

from __future__ import annotations

import random

from wincua.wake.model import Monitor
from wincua.wake.scene import Scene


def _monitors() -> list[Monitor]:
    return [
        Monitor(0, 0, 1920, 1080, 1.0, (0, 0, 1920, 1032)),
        Monitor(-1920, 0, 1920, 1080, 1.5, (-1920, 0, 1920, 1032)),
    ]


def _random_event(rng: random.Random) -> dict:
    kind = rng.choice([
        "begin", "idle", "end", "hold", "stop", "quit", "intent",
        "press", "drag", "scroll", "type", "type_end", "keys",
        "look", "found", "wait", "say", "action", "mark", "unknown",
    ])
    if kind == "begin":
        return {"t": "begin", "mode": rng.choice(["control", "background", "bad", None])}
    if kind == "intent":
        return {
            "t": "intent",
            "kind": rng.choice(["click", "drag", "move", "scroll", "type"]),
            "x": rng.uniform(-1920, 1920),
            "y": rng.uniform(-200, 1200),
            "rect": rng.choice([None, [100, 100, 120, 40], [-500, 200, 80, 30], "bad"]),
            "travel_ms": rng.choice([0, 40, 120, 220, -10, 999]),
        }
    if kind == "press":
        return {
            "t": "press",
            "x": rng.uniform(-1920, 1920),
            "y": rng.uniform(0, 1080),
            "button": rng.choice(["left", "right", "middle", "weird"]),
            "clicks": rng.choice([1, 2, 0, 5]),
        }
    if kind == "drag":
        return {
            "t": "drag",
            "x": rng.uniform(0, 1920),
            "y": rng.uniform(0, 1080),
            "to_x": rng.uniform(0, 1920),
            "to_y": rng.uniform(0, 1080),
            "ms": rng.choice([0, 150, 400]),
        }
    if kind == "scroll":
        return {"t": "scroll", "x": 500, "y": 500, "dx": rng.choice([0, 1, -2]), "dy": rng.choice([0, 3, -3])}
    if kind == "type":
        return {"t": "type", "x": 400, "y": 400, "rect": [300, 380, 200, 36], "chars": rng.randint(0, 40), "ms": rng.randint(0, 1200)}
    if kind == "keys":
        return {"t": "keys", "keys": rng.choice([["Ctrl", "S"], [], ["Alt", "F4"]]), "repeat": rng.choice([1, 2])}
    if kind == "look":
        return {"t": "look", "kind": rng.choice(["capture", "ocr", "tree"]), "rect": [100, 100, 600, 400]}
    if kind == "found":
        return {"t": "found", "kind": rng.choice(["ocr", "tree"]), "rects": [[120 + i * 20, 140, 40, 18] for i in range(rng.randint(0, 20))]}
    if kind == "wait":
        return {"t": "wait", "on": rng.choice([True, False])}
    if kind == "say":
        return {"t": "say", "text": rng.choice([None, "", "Opening Notepad", "Working"])}
    if kind == "action":
        return {"t": "action", "text": rng.choice(["", 'Click "Save"', "Scroll down"]), "step": rng.choice([None, 1, 2]), "steps": rng.choice([None, 3])}
    if kind == "mark":
        return {"t": "mark", "rect": [200, 200, 100, 60], "color": [1.0, 0.2, 0.2]}
    return {"t": kind}


def test_fuzz_cursor_never_hidden_without_cursor() -> None:
    rng = random.Random(42)
    scene = Scene(_monitors(), cursor=(500.0, 500.0))
    now = 0.0
    for _ in range(3000):
        now += rng.choice([0.0, 0.008, 0.016, 0.05, 0.2, 1.0])
        if rng.random() < 0.12:
            scene.user_moved(rng.uniform(-1920, 1920), rng.uniform(0, 1080), now)
        elif rng.random() < 0.08:
            if rng.random() < 0.5:
                scene.set_porthole((1400, 700, 400, 300), (0, 0, 800, 600))
            else:
                scene.set_porthole(None, None)
        else:
            scene.handle(_random_event(rng), now)
        f = scene.frame(now)
        if scene.hides_cursor:
            # While typing into a known field, the line filling up along it stands in for the cursor.
            typing = scene._type is not None and scene._type.rect is not None
            shown = any(b.opacity > 0.05 for b in f.cursors) or (typing and f.glints)
            assert shown, f"hides_cursor True with no visible cursor at t={now}"
        nw = scene.next_wake(now)
        assert nw is None or (nw >= 0.0 and nw < 1e9)


def test_typing_into_a_field_leaves_its_text_uncovered() -> None:
    scene = Scene(_monitors(), cursor=(400.0, 400.0))
    scene.handle({"t": "begin", "mode": "control"}, 0.0)
    scene.handle({"t": "type", "x": 400, "y": 400, "rect": [300, 380, 200, 36], "chars": 20, "ms": 1000}, 2.0)
    half = scene.frame(2.5)
    assert not half.cursors
    line = min(half.glints, key=lambda g: g.rect[3])
    assert 90 < line.rect[2] < 110 and line.rect[1] > 400
    scene.handle({"t": "type_end"}, 3.0)
    assert scene.frame(3.4).cursors[0].opacity > 0.9

    # Without a known field, the beam is all there is to show.
    scene.handle({"t": "type", "x": 400, "y": 400, "rect": None, "chars": 20, "ms": 1000}, 4.0)
    assert scene.frame(4.5).cursors[0].caret > 0.9


def test_stop_clears_within_one_frame() -> None:
    scene = Scene(_monitors(), cursor=(600.0, 400.0))
    scene.handle({"t": "begin", "mode": "control"}, 0.0)
    scene.frame(0.1)
    assert scene.hides_cursor
    scene.handle({"t": "stop"}, 0.15)
    f = scene.frame(0.166)
    assert not scene.hides_cursor
    assert not f.cursors
    assert not f.trails
    assert not f.glints
    assert not f.edges
    assert len(f.waves) <= 1


def test_determinism_and_frame_rate_independence() -> None:
    def run(step: float) -> list[tuple[float, float, float]]:
        s = Scene(_monitors(), cursor=(200.0, 200.0))
        s.handle({"t": "begin", "mode": "control"}, 0.0)
        s.handle({"t": "intent", "kind": "click", "x": 900.0, "y": 500.0, "rect": [840, 480, 120, 40], "travel_ms": 200}, 0.5)
        t = 0.0
        out = []
        while t <= 1.2 + 1e-9:
            f = s.frame(t)
            if abs(round(t, 2) - t) < 1e-6 and abs((t * 10) - round(t * 10)) < 1e-6:
                b = f.cursors[0] if f.cursors else None
                out.append((round(b.x, 2) if b else -1.0, round(b.y, 2) if b else -1.0, round(b.opacity, 3) if b else 0.0))
            t = round(t + step, 6)
        return out

    assert run(1.0 / 60.0) == run(1.0 / 60.0)
    a = run(1.0 / 30.0)
    b = run(1.0 / 120.0)
    assert len(a) == len(b)
    for (ax, ay, ao), (bx, by, bo) in zip(a, b):
        assert abs(ax - bx) <= 0.5
        assert abs(ay - by) <= 0.5
        assert abs(ao - bo) <= 0.02


def test_interrupt_continuity_no_jump() -> None:
    s = Scene(_monitors(), cursor=(100.0, 100.0))
    s.handle({"t": "begin", "mode": "control"}, 0.0)
    s.frame(1.0)
    s.handle({"t": "intent", "kind": "click", "x": 900.0, "y": 600.0, "travel_ms": 200}, 1.0)
    f0 = s.frame(1.08)
    s.handle({"t": "intent", "kind": "click", "x": 200.0, "y": 700.0, "travel_ms": 180}, 1.08)
    f1 = s.frame(1.08)
    f2 = s.frame(1.08 + 1.0 / 120.0)
    p0 = (f0.cursors[0].x, f0.cursors[0].y)
    p1 = (f1.cursors[0].x, f1.cursors[0].y)
    p2 = (f2.cursors[0].x, f2.cursors[0].y)
    assert abs(p1[0] - p0[0]) < 1e-6 and abs(p1[1] - p0[1]) < 1e-6
    step_dist = ((p2[0] - p1[0]) ** 2 + (p2[1] - p1[1]) ** 2) ** 0.5
    assert step_dist < 80.0


def test_settles_to_none_and_stays_constant() -> None:
    events_list = [
        [{"t": "begin", "mode": "control"}, {"t": "end"}],
        [{"t": "begin", "mode": "control"}, {"t": "stop"}],
        [{"t": "begin", "mode": "control"}, {"t": "intent", "kind": "click", "x": 700, "y": 400, "rect": [660, 380, 80, 40], "travel_ms": 150}, {"t": "press", "x": 700, "y": 400, "button": "left", "clicks": 2}],
        [{"t": "begin", "mode": "control"}, {"t": "drag", "x": 300, "y": 300, "to_x": 600, "to_y": 500, "ms": 200}],
        [{"t": "begin", "mode": "control"}, {"t": "scroll", "x": 500, "y": 500, "dx": 0, "dy": -3}],
        [{"t": "begin", "mode": "control"}, {"t": "type", "rect": [300, 300, 200, 32], "chars": 12, "ms": 300}],
        [{"t": "begin", "mode": "control"}, {"t": "keys", "keys": ["Ctrl", "S"], "repeat": 1}],
        [{"t": "begin", "mode": "control"}, {"t": "look", "kind": "ocr", "rect": [100, 100, 400, 300]}, {"t": "found", "kind": "ocr", "rects": [[120, 120, 60, 20], [200, 120, 80, 20]]}],
        [{"t": "begin", "mode": "control"}, {"t": "wait", "on": True}],
        [{"t": "begin", "mode": "control"}, {"t": "mark", "rect": [200, 200, 100, 80], "color": [1.0, 0.4, 0.2]}],
    ]
    for seq in events_list:
        s = Scene(_monitors(), cursor=(400.0, 400.0))
        for ev in seq:
            s.handle(ev, 0.0)
        t = 0.0
        settled = False
        for _ in range(400):
            s.frame(t)
            nw = s.next_wake(t)
            if nw is None:
                settled = True
                break
            t += 0.2 if nw == 0.0 else max(0.2, nw + 0.01)
        assert settled, f"did not settle for {seq}"
        f_a = s.frame(t + 1.0)
        f_b = s.frame(t + 5.0)
        assert f_a == f_b


def test_end_and_stop_clear_everything() -> None:
    for term in ("end", "stop"):
        s = Scene(_monitors(), cursor=(500.0, 500.0))
        s.handle({"t": "begin", "mode": "control"}, 0.0)
        s.handle({"t": "action", "text": "Click Save"}, 0.1)
        s.handle({"t": "type", "rect": [200, 200, 180, 30], "chars": 10, "ms": 500}, 0.2)
        s.handle({"t": term}, 0.3)
        t = 0.3
        for _ in range(60):
            f = s.frame(t)
            t += 0.1
        assert f.empty, f"frame not empty after {term}: {f}"
        assert not s.hides_cursor


def test_travel_ms_bounds() -> None:
    from wincua.wake.motion import travel_ms

    assert travel_ms(0.0, 40.0) == 0
    assert travel_ms(10.0, 40.0) == 0
    assert travel_ms(15.0, 40.0, scale=2.0) == 0
    assert 0 < travel_ms(120.0, 40.0) <= 160
    assert travel_ms(5000.0, 16.0) == 160
    assert travel_ms(float("nan"), 40.0) == 0


def test_contrast_dark_and_light() -> None:
    from wincua.wake.motion import contrast_ratio
    from wincua.wake.text import theme_colors

    for dark in (True, False):
        t = theme_colors(dark)
        assert contrast_ratio(t.primary, t.panel) >= 7.0
        assert contrast_ratio(t.secondary, t.panel) >= 4.5


def test_reduced_motion_zero_bend_and_no_travel() -> None:
    s = Scene(_monitors(), reduced_motion=True, cursor=(100.0, 100.0))
    s.handle({"t": "begin", "mode": "control"}, 0.0)
    s.handle({"t": "intent", "kind": "click", "x": 1200.0, "y": 800.0, "rect": [1160, 780, 80, 40], "travel_ms": 200}, 0.05)
    f = s.frame(0.05)
    assert f.cursors[0].x == 1200.0 and f.cursors[0].y == 800.0
    assert not f.refracts
    assert not f.trails
    s.handle({"t": "press", "x": 1200.0, "y": 800.0, "button": "left", "clicks": 1}, 0.1)
    s.handle({"t": "look", "kind": "ocr", "rect": [200, 200, 600, 400]}, 0.1)
    f2 = s.frame(0.15)
    assert not f2.refracts and f2.cursors[0].lean == 0.0


def test_background_mode_porthole_only() -> None:
    s = Scene(_monitors(), cursor=(500.0, 500.0))
    s.handle({"t": "begin", "mode": "background"}, 0.0)
    s.handle({"t": "intent", "kind": "click", "x": 400.0, "y": 300.0, "rect": [360, 280, 80, 40], "travel_ms": 100}, 0.05)
    s.handle({"t": "action", "text": "Click OK"}, 0.05)
    assert s.frame(0.1).empty
    assert s.action_text == "Click OK"

    view = (1400.0, 700.0, 400.0, 300.0)
    src = (0.0, 0.0, 800.0, 600.0)
    s.set_porthole(view, src)
    f = s.frame(0.2)
    assert not f.empty
    assert not f.panels and not f.sprites
    assert not f.refracts
    for b in f.cursors:
        assert view[0] <= b.x <= view[0] + view[2]
        assert view[1] <= b.y <= view[1] + view[3]
    for e in f.edges:
        assert view[0] <= e.rect[0] and e.rect[0] + e.rect[2] <= view[0] + view[2]
        assert view[1] <= e.rect[1] and e.rect[1] + e.rect[3] <= view[1] + view[3]
    assert all(w.bend == 0.0 for w in f.waves)


def test_text_truncation_and_scripts() -> None:
    from wincua.wake.text import render_text_sprite, truncate_text

    p = r"C:\Users\peter\Documents\Projects\VeryLongFolderName\Subfolder\report_final_v2.docx"
    tp = truncate_text(p, 220.0, 14)
    assert "..." in tp and tp.startswith("C:\\") and tp.endswith(".docx")
    s = "This is a much longer status message than should fit in a narrow bar width"
    ts = truncate_text(s, 160.0, 14)
    assert ts.endswith("...")
    for sample in ("Cafe\u0301 na\u00efve", "\u4f60\u597d\u4e16\u754c", "\u05e9\u05dc\u05d5\u05dd", "Done \U0001f680"):
        img = render_text_sprite(sample, size_u=14.0, scale=1.5, weight=400, color=(1.0, 1.0, 1.0))
        assert img.width > 4 and img.height > 8


def test_background_cursor_is_drawn_inside_the_porthole() -> None:
    s = Scene([Monitor(0, 0, 1920, 1080)], cursor=(0, 0))
    s.handle({"t": "begin", "mode": "background"}, 0.0)
    s.set_porthole((1400.0, 700.0, 400.0, 300.0), (0.0, 0.0, 800.0, 600.0))
    s.handle({"t": "intent", "kind": "click", "x": 400, "y": 300, "rect": [360, 280, 80, 40], "travel_ms": 0}, 0.1)
    s.handle({"t": "press", "x": 400, "y": 300, "button": "left", "clicks": 1}, 0.1)
    f = s.frame(0.15)
    assert [(c.x, c.y) for c in f.cursors] == [(1600.0, 850.0)]
    assert not s.hides_cursor and not f.panels


def test_stop_message_survives_late_events_and_old_text_does_not_return() -> None:
    s = Scene([Monitor(0, 0, 1920, 1080)], cursor=(100, 100))
    s.handle({"t": "begin", "mode": "control"}, 0.0)
    s.handle({"t": "say", "text": "Saving the invoice"}, 0.0)
    s.handle({"t": "action", "text": "Click Save"}, 0.0)
    s.handle({"t": "stop"}, 1.0)
    s.handle({"t": "action", "text": None}, 1.1)
    s.handle({"t": "say", "text": "late"}, 1.1)
    assert s.action_text == "Stopped. You have control."
    s.frame(5.0)
    s.handle({"t": "begin", "mode": "control"}, 6.0)
    assert s.action_text == ""


APP = [200, 100, 800, 600]
BUTTONS = [[240 + i * 100, 140, 80, 32] for i in range(4)]


def _control_scene() -> Scene:
    s = Scene([Monitor(0, 0, 1920, 1080)], cursor=(1500, 800))
    s.handle({"t": "begin", "mode": "control"}, 0.0)
    s.frame(2.0)
    return s


def _box_edges(f):
    return [e for e in f.edges if e.rect[2] < 700]


def test_reading_again_never_adds_or_restarts_a_scan_mark() -> None:
    s = _control_scene()
    marks = []
    t = 2.0
    for _ in range(8):
        s.handle({"t": "look", "kind": "tree", "rect": APP}, t)
        for _ in range(6):
            t += 1 / 60
            f = s.frame(t)
            assert not f.waves
            marks.append([e for e in f.edges if e.corners])
    assert all(len(m) == 1 for m in marks)
    opacities = [m[0].opacity for m in marks]
    assert opacities == sorted(opacities), "a repeated scan must not dip or flash"
    assert marks[20][0].rect == marks[-1][0].rect or abs(marks[20][0].rect[0] - marks[-1][0].rect[0]) < 0.5


def test_found_controls_are_grey_and_only_the_chosen_one_turns_green() -> None:
    from wincua.wake.model import ACT, NEUTRAL

    s = _control_scene()
    s.handle({"t": "look", "kind": "tree", "rect": APP}, 2.0)
    s.handle({"t": "found", "kind": "tree", "rects": BUTTONS}, 2.1)
    assert {e.color for e in _box_edges(s.frame(2.6))} == {NEUTRAL}
    s.handle({"t": "intent", "kind": "click", "x": 280, "y": 156, "rect": BUTTONS[0], "travel_ms": 200}, 6.0)
    s.frame(6.1)
    edges = _box_edges(s.frame(6.35))
    assert [tuple(round(c, 3) for c in e.color) for e in edges] == [ACT]
    assert abs(edges[0].rect[0] - BUTTONS[0][0]) <= 4


def test_found_marks_cost_no_frames_while_they_wait() -> None:
    s = _control_scene()
    s.handle({"t": "found", "kind": "tree", "rects": BUTTONS}, 2.0)
    for t in (2.05, 2.1, 2.3, 2.9, 3.3):
        s.frame(t)
    assert (s.next_wake(3.5) or 0) > 5.0


def test_bar_steps_aside_only_when_something_is_close() -> None:
    s = Scene([Monitor(0, 0, 1920, 1080)], cursor=(960, 1040))
    s.handle({"t": "begin", "mode": "control"}, 0.0)
    assert s.frame(2.0).panels[0].rect[1] > 900, "the user's own pointer position does not move it"
    s.handle({"t": "intent", "kind": "click", "x": 960, "y": 1030, "rect": [900, 1015, 120, 30], "travel_ms": 0}, 2.0)
    s.frame(2.0)
    s.frame(2.2)
    assert s.frame(3.0).panels[0].rect[1] < 100
    s.handle({"t": "intent", "kind": "click", "x": 400, "y": 600, "rect": [380, 580, 60, 30], "travel_ms": 0}, 4.0)
    s.frame(4.2)
    assert s.frame(5.0).panels[0].rect[1] < 100, "it stays put until something comes close again"


def _settled(s: Scene, t: float):
    """The first frame at or after t that asks for no more frames right away."""
    f = s.frame(t)
    while s.next_wake(t) == 0:
        t += 1 / 60
        f = s.frame(t)
    return f, t


def _rgb(item) -> tuple[float, ...]:
    return tuple(round(c, 3) for c in item.color)


def test_blue_while_it_reads_and_green_as_soon_as_it_acts() -> None:
    from wincua.wake.model import ACT, SENSE

    s = _control_scene()
    f, t = _settled(s, 2.0)
    assert _rgb(f.rims[0]) == ACT and _rgb(f.cursors[0]) == ACT

    s.handle({"t": "look", "kind": "tree", "rect": APP}, t)
    s.handle({"t": "found", "kind": "tree", "rects": BUTTONS}, t + 0.1)
    f, t = _settled(s, t + 0.1)
    assert _rgb(f.rims[0]) == SENSE and _rgb(f.top_glints[0]) == SENSE

    s.handle({"t": "intent", "kind": "click", "x": 280, "y": 156, "rect": BUTTONS[0], "travel_ms": 100}, t)
    assert {g.color for g in s.frame(t + 0.12).glints if g.rect[2] < 100} >= {ACT}
    f, t = _settled(s, t + 0.1)
    assert _rgb(f.rims[0]) == ACT and _rgb(f.cursors[0]) == ACT


def test_a_screenshot_or_a_short_wait_does_not_change_the_colour() -> None:
    from wincua.wake.model import ACT

    s = _control_scene()
    s.handle({"t": "look", "kind": "capture", "rect": APP}, 3.0)
    s.handle({"t": "wait", "on": True}, 3.0)
    s.handle({"t": "wait", "on": False}, 3.2)
    for i in range(60):
        f = s.frame(3.0 + i / 60)
        assert f.cursors[0].color == ACT and f.rims[0].color == ACT


def test_changing_its_mind_runs_the_colour_back_without_a_jump() -> None:
    from wincua.wake.model import ACT

    s = _control_scene()
    s.handle({"t": "look", "kind": "ocr", "rect": APP}, 3.0)
    before = [s.frame(3.0 + i / 60).rims[0].radius for i in range(12)]
    s.handle({"t": "press", "x": 280, "y": 156, "button": "left", "clicks": 1}, 3.0 + 11 / 60)
    after = [s.frame(3.0 + i / 60).rims[0].radius for i in range(12, 22)]
    assert before[1:] == sorted(before[1:]) and after == sorted(after, reverse=True)
    assert abs(after[0] - before[-1]) < 200
    f, _ = _settled(s, 3.4)
    assert f.rims[0].color == ACT


def test_the_edge_glow_costs_nothing_at_rest() -> None:
    s = _control_scene()
    f, t = _settled(s, 2.0)
    assert f.rims and not f.refracts
    assert s.next_wake(t) is None
