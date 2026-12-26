"""UI Automation on its own thread: reads a window's controls, finds them, and acts on them."""

from __future__ import annotations

import ctypes.wintypes as wintypes
import difflib
import itertools
import queue
import threading
import time
from _ctypes import COMError
from collections.abc import Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable

from . import background as _background
from .wake import client as _wake
from .wake.model import MAX_FOUND as _MAX_FOUND
from .win32 import Rect, current_cancel_event, ensure_dpi_awareness, get_window_rect, user32

_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_CLSID_CUIAUTOMATION8 = "{E22AD333-B25F-460C-83D0-0581107395C9}"  # same, with settable timeouts
_CALL_TIMEOUT_MS = 5000
_MAX_HANDLES = 4000

_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

_INTERACTIVE_ROLES = {
    "Button",
    "Edit",
    "ComboBox",
    "CheckBox",
    "RadioButton",
    "Hyperlink",
    "MenuItem",
    "TabItem",
    "ListItem",
    "TreeItem",
    "Slider",
    "Document",
    "DataItem",
    "SplitButton",
    "Window",
}


class UIATimeoutError(RuntimeError):
    """UI Automation did not answer in time."""


class _TaskAbandoned(RuntimeError):
    """The caller gave up on this task, so it must not act on the UI any more."""


@dataclass
class _Task:
    fn: Callable[[], Any]
    future: Future[Any] = field(default_factory=Future)
    abandoned: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event | None = field(default_factory=current_cancel_event)


@dataclass
class _CachedHandle:
    element: Any
    hwnd: int
    runtime_id: tuple[int, ...] | None
    rect: Rect
    name: str
    role: str
    own_name: str = ""  # without the fallback to child text
    label: str = ""  # safe to show on screen: never the contents of a field


@dataclass
class _Node:
    """One element as read from the tree, before it is given an id."""

    element: Any
    role: str
    name: str
    own_name: str
    value: str
    automation_id: str
    class_name: str
    rect: Rect
    enabled: bool
    focused: bool
    offscreen: bool
    clipped: bool
    context: str  # name of the closest named ancestor
    rank: float = 0.0


@dataclass
class _Progress:
    truncated: bool = False
    timed_out: bool = False


@dataclass(frozen=True)
class _Filter:
    query: str | None = None
    roles: list[str] | None = None
    automation_id_prefix: str | None = None
    interactive_only: bool = True

    def rank(self, node: _Node) -> float | None:
        """How well node matches, 0 being best, or None if it does not."""
        prefix = self.automation_id_prefix
        if prefix and not node.automation_id.lower().startswith(prefix.lower()):
            return None
        rank = _match_rank(node, self.query.strip().lower()) if self.query else 0.0
        if rank is None:
            return None
        if self.roles:
            return rank if node.role.lower() in {r.strip().lower() for r in self.roles} else None
        if not self.interactive_only or node.role in _INTERACTIVE_ROLES or node.focused:
            return rank
        return rank if self.query and node.role in ("Text", "Pane") else None


def _match_rank(node: _Node, needle: str) -> float | None:
    name, auto_id = node.name.lower(), node.automation_id.lower()
    tiers = (
        needle in (name, name.partition("\t")[0]),  # menu items carry their shortcut after a tab
        auto_id == needle,
        name.startswith(needle),
        needle in name,
        needle in node.value.lower(),
        needle in auto_id,
        needle in node.role.lower() or needle in node.class_name.lower(),
    )
    if True not in tiers:
        return None
    return tiers.index(True) + (0.0 if node.role in _INTERACTIVE_ROLES else 0.5)


def _rect_from_uia(raw_rect: Any) -> Rect:
    left = int(raw_rect.left)
    top = int(raw_rect.top)
    right = int(raw_rect.right)
    bottom = int(raw_rect.bottom)
    return Rect(left, top, max(0, right - left), max(0, bottom - top))


def _cached(el: Any, attribute: str, default: Any) -> Any:
    try:
        value = getattr(el, attribute)
    except Exception:
        return default
    return default if value is None else value


def _role_of(el: Any) -> str:
    if _cached(el, "CachedClassName", "") == "Edit":
        return "Edit"  # multi-line edit boxes otherwise come back as Document
    role_id = int(_cached(el, "CachedControlType", 0))
    return _CONTROL_TYPE_NAMES.get(role_id, str(role_id))


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} characters)"


def _cached_children(el: Any) -> list[Any]:
    try:
        found = el.GetCachedChildren()
        return [found.GetElement(i) for i in range(found.Length)] if found else []
    except (COMError, ValueError):  # ValueError: comtypes got a null pointer, so there are none
        return []


def _cached_area(el: Any) -> int:
    try:
        rect = _rect_from_uia(el.CachedBoundingRectangle)
    except Exception:
        return 0
    return rect.width * rect.height


def _runtime_id_tuple(el: Any) -> tuple[int, ...] | None:
    try:
        rid = el.GetCachedPropertyValue(30000)  # UIA_RuntimeIdPropertyId
        if rid:
            return tuple(int(v) for v in rid)
    except Exception:
        pass
    return None


def _extract_state(el: Any, mod: Any) -> dict[str, Any]:
    """Read cached selection and toggle state when supported by the element."""
    state: dict[str, Any] = {}
    try:
        sel = el.GetCachedPropertyValueEx(mod.UIA_SelectionItemIsSelectedPropertyId, 1)
        if isinstance(sel, bool):
            state["is_selected"] = sel
    except Exception:
        pass
    try:
        tog = el.GetCachedPropertyValueEx(mod.UIA_ToggleToggleStatePropertyId, 1)
        if isinstance(tog, int) and not isinstance(tog, bool) and tog in (0, 1, 2):
            state["toggle_state"] = ("off", "on", "indeterminate")[tog]
            state["is_checked"] = tog == 1
    except Exception:
        pass
    return state


def _intersect_rect(a: Rect, b: Rect) -> Rect:
    left = max(a.x, b.x)
    top = max(a.y, b.y)
    right = min(a.right, b.right)
    bottom = min(a.bottom, b.bottom)
    return Rect(left, top, max(0, right - left), max(0, bottom - top))


def _cached_str_prop(el: Any, prop_id: int) -> str:
    try:
        val = el.GetCachedPropertyValueEx(prop_id, 1)
        if isinstance(val, str):
            return val.strip()
    except Exception:
        pass
    return ""


def _is_scroll_container(el: Any, mod: Any) -> bool:
    try:
        val = el.GetCachedPropertyValueEx(mod.UIA_IsScrollPatternAvailablePropertyId, 1)
        if isinstance(val, bool):
            return val
        if isinstance(val, int):
            return val != 0
    except Exception:
        pass
    return False


def _own_label(el: Any, mod: Any, value: str) -> str:
    """The element's real name, or "" where _node_text_and_value would fall back to its contents."""
    try:
        name = str(el.CachedName or "").strip()
    except Exception:
        name = ""
    name = name or _cached_str_prop(el, mod.UIA_LegacyIAccessibleNamePropertyId)
    return "" if name == value else name


def _node_text_and_value(el: Any, mod: Any) -> tuple[str, str]:
    try:
        name = str(el.CachedName or "").strip()
    except Exception:
        name = ""
    value = _cached_str_prop(el, mod.UIA_ValueValuePropertyId)
    if not name:
        name = (
            _cached_str_prop(el, mod.UIA_LegacyIAccessibleNamePropertyId)
            or value
            or _cached_str_prop(el, mod.UIA_LegacyIAccessibleValuePropertyId)
        )
    return name, value


def _collect_descendant_text(
    children: list[Any],
    children_of: Callable[[Any], list[Any]],
    mod: Any,
    max_parts: int = 8,
) -> str:
    parts: list[str] = []
    for child in children:
        if len(parts) >= max_parts:
            break
        text, _ = _node_text_and_value(child, mod)
        texts = [text] if text else [_node_text_and_value(g, mod)[0] for g in children_of(child)]
        parts += [t for t in dict.fromkeys(texts) if t and t not in parts]
    return " | ".join(parts[:max_parts])


_TEXT_FALLBACK_ROLES = {"ListItem", "TreeItem", "DataItem"}


def _is_clipped_or_offscreen(rect: Rect, clip_rect: Rect, is_offscreen: bool) -> bool:
    """Return True if an element is offscreen, zero-sized, or its center lies outside clip_rect."""
    if is_offscreen or rect.width <= 0 or rect.height <= 0:
        return True
    if clip_rect.width <= 0 or clip_rect.height <= 0:
        return True
    cx, cy = rect.center
    return not (clip_rect.x <= cx < clip_rect.right and clip_rect.y <= cy < clip_rect.bottom)


def _tell_twins_apart(nodes: list[_Node], described: list[dict[str, Any]]) -> None:
    """Add what each element is inside of, where role and name alone fit more than one."""
    places: dict[tuple[str, str], set[str]] = {}
    for node in nodes:
        places.setdefault((node.role, node.name), set()).add(node.context)
    for node, out in zip(nodes, described):
        if node.context and node.context != node.name and len(places[(node.role, node.name)]) > 1:
            out["in"] = node.context


def _distinct(nodes: Iterator[_Node]) -> list[_Node]:
    """Drop elements that are only another part of one already listed, like a link inside its row."""
    kept: list[_Node] = []
    for node in nodes:
        cx, cy = node.rect.center
        if not any(
            k.name == node.name and k.rect.x <= cx < k.rect.right and k.rect.y <= cy < k.rect.bottom
            for k in kept
        ):
            kept.append(node)
    return kept


def _one_line(element: dict[str, Any]) -> str:
    text = f"{element['id']} {element['role']} {element['name'][:60]!r}"
    if element.get("in"):
        text += f" in {element['in']!r}"
    return f"{text} at {element['at']}" if element.get("at") else text


def _not_found_message(wanted: _Filter, index: int, count: int, seen: list[_Node]) -> str:
    parts = [f"query={wanted.query!r}"] if wanted.query else []
    parts += [f"roles={wanted.roles!r}"] if wanted.roles else []
    parts += [f"automation_id_prefix={wanted.automation_id_prefix!r}"] if wanted.automation_id_prefix else []
    text = f"element_not_found: no element for {', '.join(parts)}"
    if count:
        return f"{text} at index {index}; only {count} matched"
    if wanted.query:
        names = {n.name.lower(): n for n in seen if n.name and n.role in _INTERACTIVE_ROLES}
        close = [names[key] for key in difflib.get_close_matches(wanted.query.lower(), names, n=4, cutoff=0.5)]
        if close:
            text += ". Closest: " + ", ".join(f"{n.role} {n.name[:60]!r}" for n in close)
    return text


_ROLE_PATTERN_ORDER: dict[str, tuple[str, ...]] = {
    "CheckBox": ("toggle", "invoke"),
    "RadioButton": ("select", "invoke", "toggle"),
    "TabItem": ("select", "invoke", "toggle"),
    "ListItem": ("select", "invoke", "toggle"),
    "TreeItem": ("select", "invoke", "toggle"),
    "DataItem": ("select", "invoke", "toggle"),
    "ComboBox": ("expand_collapse", "invoke"),
    "Edit": ("focus",),
    "Document": ("focus",),
}
_DEFAULT_PATTERN_ORDER: tuple[str, ...] = ("invoke", "select", "toggle", "expand_collapse")


class UIAWorker:
    """Single STA COM thread owning IUIAutomation and short-lived element handles."""

    def __init__(self) -> None:
        self._tasks: queue.Queue[_Task] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._handle_counter = itertools.count(1)
        # Only mutated on the STA worker thread:
        self._current: _Task | None = None
        self._uia: Any = None
        self._mod: Any = None
        self._cache_req: Any = None
        self._tree_reqs: dict[bool, Any] = {}  # keyed by whether off-screen elements are included
        self._children_req: Any = None
        self._walker: Any = None
        self._handles: dict[str, _CachedHandle] = {}
        self._ids: dict[tuple[int, tuple[int, ...]], str] = {}  # (hwnd, runtime id) -> element id

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._run, name="wincua-uia-sta", daemon=True)
            t.start()
            self._thread = t

    def _init_com(self) -> None:
        import comtypes
        import comtypes.client

        ensure_dpi_awareness()
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        mod = comtypes.client.GetModule("UIAutomationCore.dll")
        try:
            uia = comtypes.client.CreateObject(_CLSID_CUIAUTOMATION8, interface=mod.IUIAutomation2)
            uia.TransactionTimeout = _CALL_TIMEOUT_MS
        except (COMError, OSError, AttributeError):
            uia = comtypes.client.CreateObject(_CLSID_CUIAUTOMATION, interface=mod.IUIAutomation)

        def _request(scope: int, view: Any = None) -> Any:
            req = uia.CreateCacheRequest()
            for prop_id in (
                mod.UIA_NamePropertyId,
                mod.UIA_ControlTypePropertyId,
                mod.UIA_AutomationIdPropertyId,
                mod.UIA_BoundingRectanglePropertyId,
                mod.UIA_IsEnabledPropertyId,
                mod.UIA_IsOffscreenPropertyId,
                mod.UIA_HasKeyboardFocusPropertyId,
                mod.UIA_ClassNamePropertyId,
                mod.UIA_RuntimeIdPropertyId,
                mod.UIA_SelectionItemIsSelectedPropertyId,
                mod.UIA_ToggleToggleStatePropertyId,
                mod.UIA_ValueValuePropertyId,
                mod.UIA_LegacyIAccessibleNamePropertyId,
                mod.UIA_LegacyIAccessibleValuePropertyId,
                mod.UIA_IsScrollPatternAvailablePropertyId,
            ):
                req.AddProperty(prop_id)
            req.TreeScope = scope
            if view is not None:
                req.TreeFilter = view
            return req

        # Apps skip off-screen elements themselves, which on a long page is nearly all of them.
        on_screen = uia.CreateAndCondition(
            uia.ControlViewCondition, uia.CreatePropertyCondition(mod.UIA_IsOffscreenPropertyId, False)
        )
        self._tree_reqs = {
            False: _request(mod.TreeScope_Subtree, on_screen),
            True: _request(mod.TreeScope_Subtree, uia.ControlViewCondition),
        }
        self._children_req = _request(
            mod.TreeScope_Element | mod.TreeScope_Children, uia.ControlViewCondition
        )

        self._mod = mod
        self._uia = uia
        self._cache_req = _request(mod.TreeScope_Element)
        self._walker = uia.ControlViewWalker

    def _run(self) -> None:
        import comtypes

        try:
            self._init_com()
        except Exception as exc:
            # Fail queued tasks immediately if COM init fails
            while True:
                task = self._tasks.get()
                if task.future.set_running_or_notify_cancel():
                    task.future.set_exception(exc)

        try:
            while True:
                task = self._tasks.get()
                if not task.future.set_running_or_notify_cancel():
                    continue
                self._current = task
                try:
                    task.future.set_result(task.fn())
                except Exception as exc:
                    task.future.set_exception(exc)
        finally:
            comtypes.CoUninitialize()

    def submit(self, fn: Callable[[], Any], timeout: float | None = None) -> Any:
        self._ensure_started()
        task = _Task(fn)
        self._tasks.put(task)
        try:
            return task.future.result(timeout=timeout)
        except TimeoutError as exc:
            if task.future.done() and not task.future.cancelled():
                return task.future.result()
            task.abandoned.set()
            if task.future.cancel():
                detail = "it was cancelled before it started, so nothing happened"
            else:
                detail = "it had already started and may still take effect, so re-observe before retrying"
            raise UIATimeoutError(
                f"uia_timeout: the app did not respond to UI Automation within {timeout}s; {detail}"
            ) from exc

    def _check_live(self) -> None:
        """Call right before changing the UI: stops tasks whose caller timed out or was cancelled."""
        task = self._current
        if task is None:
            return
        if task.abandoned.is_set() or (task.cancel_event is not None and task.cancel_event.is_set()):
            raise _TaskAbandoned("input_cancelled: the UI action was cancelled before it ran")

    def _store_handle(self, handle: _CachedHandle, taken: set[str]) -> str:
        """Give an element its id. An element seen before keeps the id it had."""
        key = (handle.hwnd, handle.runtime_id) if handle.runtime_id else None
        eid = self._ids.get(key) if key else None
        if eid is None or eid in taken:  # some apps give several elements the same runtime id
            eid = f"e{next(self._handle_counter)}"
            if key:
                self._ids[key] = eid
        taken.add(eid)
        self._handles.pop(eid, None)
        self._handles[eid] = handle  # last, so the least recently seen are dropped first
        while len(self._handles) > _MAX_HANDLES:
            self._forget_handle(next(iter(self._handles)))
        return eid

    def _forget_handle(self, eid: str) -> None:
        handle = self._handles.pop(eid, None)
        if handle is not None and handle.runtime_id:
            key = (handle.hwnd, handle.runtime_id)
            if self._ids.get(key) == eid:
                del self._ids[key]

    def _set_call_timeout(self, ms: float) -> None:
        try:
            self._uia.TransactionTimeout = max(200, int(ms))
        except (COMError, AttributeError):
            pass

    def _fetch(
        self, hwnd: int, offscreen: bool, deadline: float
    ) -> tuple[Any, Callable[[Any], list[Any]]]:
        """Return the root and how to get an element's children.

        The whole tree normally comes in one cross-process call. An app too slow for that is read
        level by level instead, so that a timeout still leaves something to show.
        """
        if user32.IsHungAppWindow(hwnd):
            raise UIATimeoutError("uia_timeout: the app is not responding; nothing was read")
        self._set_call_timeout((deadline - time.monotonic()) * 600)
        try:
            return self._uia.ElementFromHandleBuildCache(hwnd, self._tree_reqs[offscreen]), _cached_children
        except COMError:
            pass
        finally:
            self._set_call_timeout(_CALL_TIMEOUT_MS)

        def _live_children(el: Any) -> list[Any]:
            try:
                return _cached_children(el.BuildUpdatedCache(self._children_req))
            except (COMError, ValueError):
                return []

        return self._uia.ElementFromHandleBuildCache(hwnd, self._cache_req), _live_children

    def _read_node(self, el: Any, clip: Rect, context: str) -> _Node:
        name, value = _node_text_and_value(el, self._mod)
        try:
            rect = _rect_from_uia(el.CachedBoundingRectangle)
        except Exception:
            rect = Rect(0, 0, 0, 0)
        offscreen = bool(_cached(el, "CachedIsOffscreen", False))
        return _Node(
            element=el,
            role=_role_of(el),
            name=name,
            own_name=name,
            value=value,
            automation_id=str(_cached(el, "CachedAutomationId", "")),
            class_name=str(_cached(el, "CachedClassName", "")),
            rect=rect,
            enabled=bool(_cached(el, "CachedIsEnabled", True)),
            focused=bool(_cached(el, "CachedHasKeyboardFocus", False)),
            offscreen=offscreen,
            clipped=_is_clipped_or_offscreen(rect, clip, offscreen),
            context=context,
        )

    def _walk(
        self,
        hwnd: int,
        progress: _Progress,
        *,
        offscreen: bool = False,
        max_depth: int = 28,
        timeout_ms: int = 4000,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[_Node]:
        """Yield a window's elements top-down. Runs on the UIA thread."""
        if cancel_event and cancel_event.is_set():
            progress.truncated = True
            return
        deadline = time.monotonic() + max(0.1, timeout_ms / 1000.0)
        root, children_of = self._fetch(hwnd, offscreen, deadline)
        stack: list[tuple[Any, int, Rect, str]] = [(root, 0, get_window_rect(hwnd), "")]
        while stack:
            if cancel_event and cancel_event.is_set():
                progress.truncated = True
                return
            if time.monotonic() >= deadline:
                progress.timed_out = progress.truncated = True
                return
            el, depth, clip, context = stack.pop()
            node = self._read_node(el, clip, context)
            children = children_of(el) if depth < max_depth else []
            if not node.name and node.role in _TEXT_FALLBACK_ROLES and children:
                node.name = _collect_descendant_text(children, children_of, self._mod)
            has_area = node.rect.width > 0 and node.rect.height > 0
            if offscreen or (has_area and not node.offscreen):
                yield node
            if children:
                if has_area and _is_scroll_container(el, self._mod):
                    clip = _intersect_rect(clip, node.rect)
                if depth > 0 and node.name:
                    context = node.name[:60]
                stack.extend((child, depth + 1, clip, context) for child in reversed(children))

    def _describe(self, node: _Node, hwnd: int, taken: set[str], win_rect: Rect, compact: bool) -> dict[str, Any]:
        """Give node an id and turn it into what the agent sees."""
        rect = node.rect
        eid = self._store_handle(
            _CachedHandle(
                element=node.element,
                hwnd=hwnd,
                runtime_id=_runtime_id_tuple(node.element),
                rect=rect,
                name=node.name,
                role=node.role,
                own_name=node.own_name,
                label=_own_label(node.element, self._mod, node.value),
            ),
            taken,
        )
        name, value = node.name, node.value
        if compact:
            name, value = _shorten(name, 200), _shorten(value, 600)
        out: dict[str, Any] = {"id": eid, "role": node.role, "name": name}
        if not compact:
            out["automation_id"] = node.automation_id
            out["enabled"] = node.enabled
            out["focused"] = node.focused
            out["rect"] = Rect(rect.x - win_rect.x, rect.y - win_rect.y, rect.width, rect.height).to_dict()
            out["screen_rect"] = rect.to_dict()
        if node.value and node.value != node.name:
            out["value"] = value
        out.update(_extract_state(node.element, self._mod))
        if compact:
            if node.focused:
                out["focused"] = True
            if not node.enabled:
                out["enabled"] = False
            if rect.width > 0 and rect.height > 0:
                out["at"] = list(rect.center)
        if node.offscreen:
            out["offscreen"] = True
        elif node.clipped:
            out["clipped"] = True
        return out

    def get_ui_tree(
        self,
        hwnd: int,
        query: str | None = None,
        interactive_only: bool = True,
        roles: list[str] | None = None,
        automation_id_prefix: str | None = None,
        compact: bool = False,
        max_nodes: int = 200,
        max_depth: int = 28,
        timeout_ms: int = 4000,
        offscreen: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        found_rects: list[list[float]] = []

        def _work() -> dict:
            if not user32.IsWindow(hwnd):
                raise ValueError(f"Invalid window handle: {hwnd}")
            wanted = _Filter(query, roles, automation_id_prefix, interactive_only)
            progress = _Progress()
            nodes: list[_Node] = []
            for node in self._walk(
                hwnd, progress, offscreen=offscreen, max_depth=max_depth, timeout_ms=timeout_ms,
                cancel_event=cancel_event,
            ):
                rank = wanted.rank(node)
                if rank is None:
                    continue
                node.rank = rank
                nodes.append(node)
                if len(nodes) >= max_nodes:
                    progress.truncated = True
                    break
            nodes.sort(key=lambda n: n.rank)  # best match first; without a query the order stays
            win_rect = get_window_rect(hwnd)
            taken: set[str] = set()
            elements = [self._describe(n, int(hwnd), taken, win_rect, compact) for n in nodes]
            _tell_twins_apart(nodes, elements)
            found_rects.extend(
                [float(n.rect.x), float(n.rect.y), float(n.rect.width), float(n.rect.height)]
                for n in nodes[:_MAX_FOUND] if not n.offscreen
            )
            return {
                "hwnd": int(hwnd),
                "window_rect": win_rect.to_dict(),
                "node_count": len(elements),
                "truncated": progress.truncated,
                "timed_out": progress.timed_out,
                "elements": elements,
            }

        # Shown from the calling thread, where _wake.quiet() applies.
        if _wake.is_listening():
            if _background.is_enabled():
                _wake.present("watch", hwnd=int(hwnd))
            app = _wake.friendly_app_name(hwnd)
            _wake.emit_action(f"Inspect controls in {app}" if app else "Inspect controls")
            try:
                _wake.present("look", kind="tree", rect=_wake.rect_to_list(get_window_rect(int(hwnd))))
            except (OSError, ValueError):
                pass
        result = self.submit(_work, timeout=max(2.0, timeout_ms / 1000.0 + 3.0))
        if found_rects:
            found_rects.sort(key=lambda r: (r[1], r[0]))
            _wake.present("found", kind="tree", rects=found_rects)
        return result

    def find_element(
        self,
        hwnd: int,
        query: str | None = None,
        roles: list[str] | None = None,
        automation_id_prefix: str | None = None,
        index: int | None = None,
        *,
        strict: bool = True,
        unclipped: bool = False,
        max_depth: int = 28,
        timeout_ms: int = 4000,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Return the best match for a selector, looking on screen first and then beyond it.

        strict refuses to choose when several elements match equally well and no index was given.
        """
        wanted = _Filter(query, roles, automation_id_prefix)

        def _work() -> dict[str, Any]:
            if not user32.IsWindow(hwnd):
                raise ValueError(f"Invalid window handle: {hwnd}")
            seen: list[_Node] = []
            matches: list[_Node] = []
            for offscreen in (False,) if unclipped else (False, True):
                nodes = list(self._walk(
                    hwnd, _Progress(), offscreen=offscreen, max_depth=max_depth, timeout_ms=timeout_ms,
                    cancel_event=cancel_event,
                ))
                seen = seen or nodes
                for node in nodes:
                    rank = wanted.rank(node)
                    if rank is not None and not (unclipped and node.clipped):
                        node.rank = rank
                        matches.append(node)
                if matches:
                    break
            matches.sort(key=lambda n: n.rank)
            wanted_index = index or 0
            if not 0 <= wanted_index < len(matches):
                raise ValueError(_not_found_message(wanted, wanted_index, len(matches), seen))
            taken: set[str] = set()
            win_rect = get_window_rect(hwnd)
            if strict and index is None and query:
                best = _distinct(n for n in matches if n.rank == matches[0].rank)
                on_screen = [n for n in best if not n.clipped]
                best = on_screen if len(on_screen) == 1 else best
                if len(best) > 1:
                    options = [self._describe(n, int(hwnd), taken, win_rect, True) for n in best[:8]]
                    _tell_twins_apart(best[:8], options)
                    raise ValueError(
                        f"ambiguous_element: {len(best)} elements match {query!r} equally well: "
                        + "; ".join(_one_line(o) for o in options)
                        + ". Use one of these ids, or pass index (0-based)."
                    )
                chosen = best[0]
            else:
                chosen = matches[wanted_index]
            return {**self._describe(chosen, int(hwnd), taken, win_rect, True), "hwnd": int(hwnd)}

        return self.submit(_work, timeout=max(2.0, 2 * timeout_ms / 1000.0 + 3.0))

    def _compute_live_viewport(self, el: Any, win_rect: Rect) -> Rect:
        viewport = win_rect
        cur = el
        for _ in range(12):
            try:
                anc = self._walker.GetParentElementBuildCache(cur, self._cache_req)
            except Exception:
                break
            if not anc:
                break
            if _is_scroll_container(anc, self._mod):
                try:
                    anc_rect = _rect_from_uia(anc.CachedBoundingRectangle)
                    if anc_rect.width > 0 and anc_rect.height > 0:
                        viewport = _intersect_rect(viewport, anc_rect)
                except Exception:
                    pass
            cur = anc
        return viewport

    def _refresh_handle(
        self,
        element_id: str,
        scroll_into_view: bool = False,
        require_visible: bool = True,
    ) -> tuple[_CachedHandle, Rect, bool]:
        handle = self._handles.get(element_id)
        if handle is None:
            raise ValueError(
                f"stale_element_id: '{element_id}' is stale or unknown; call get_ui_tree again"
            )
        if not user32.IsWindow(handle.hwnd):
            self._forget_handle(element_id)
            raise ValueError(
                f"stale_element_id: window for '{element_id}' no longer exists; call list_windows/get_ui_tree"
            )
        try:
            updated = handle.element.BuildUpdatedCache(self._cache_req)
            rect = _rect_from_uia(updated.CachedBoundingRectangle)
            is_offscreen = bool(updated.CachedIsOffscreen)
        except Exception as exc:
            self._forget_handle(element_id)
            raise ValueError(
                f"stale_element_id: '{element_id}' is no longer valid; call get_ui_tree again"
            ) from exc

        new_rid = _runtime_id_tuple(updated)
        if handle.runtime_id and new_rid and new_rid != handle.runtime_id:
            self._forget_handle(element_id)
            raise ValueError(
                f"stale_element_id: '{element_id}' identity changed; call get_ui_tree again"
            )
        if handle.role in _TEXT_FALLBACK_ROLES and handle.own_name:
            # Long lists reuse the same row for another item while scrolling.
            shown, _ = _node_text_and_value(updated, self._mod)
            if shown and shown != handle.own_name:
                self._forget_handle(element_id)
                raise ValueError(
                    f"stale_element_id: '{element_id}' was {handle.own_name!r} but now shows {shown!r}; "
                    "call get_ui_tree again"
                )

        scrolled = False
        if require_visible:
            win_rect = get_window_rect(handle.hwnd)
            viewport = self._compute_live_viewport(updated, win_rect)
            if _is_clipped_or_offscreen(rect, viewport, is_offscreen) and scroll_into_view:
                try:
                    sp = updated.GetCurrentPattern(self._mod.UIA_ScrollItemPatternId)
                    if sp:
                        sip = sp.QueryInterface(self._mod.IUIAutomationScrollItemPattern)
                        self._check_live()
                        sip.ScrollIntoView()
                        scrolled = True
                        time.sleep(0.06)
                        updated = updated.BuildUpdatedCache(self._cache_req)
                        rect = _rect_from_uia(updated.CachedBoundingRectangle)
                        is_offscreen = bool(updated.CachedIsOffscreen)
                        win_rect = get_window_rect(handle.hwnd)
                        viewport = self._compute_live_viewport(updated, win_rect)
                except _TaskAbandoned:
                    raise
                except Exception:
                    pass

            if _is_clipped_or_offscreen(rect, viewport, is_offscreen):
                raise ValueError(
                    f"element_clipped: '{element_id}' ({handle.role} {handle.name!r}) is outside "
                    f"visible viewport {viewport.to_dict()} (rect={rect.to_dict()}); "
                    f"scroll the viewport or use click(element_id='{element_id}', method='uia')"
                )

        handle.element = updated
        handle.rect = rect
        return handle, rect, scrolled

    def resolve_element(self, element_id: str, scroll_into_view: bool = True) -> dict:
        def _work() -> dict:
            handle, rect, scrolled = self._refresh_handle(
                element_id, scroll_into_view=scroll_into_view, require_visible=True
            )
            cx, cy = rect.center
            info: dict[str, Any] = {
                "id": element_id,
                "hwnd": handle.hwnd,
                "role": handle.role,
                "name": handle.name,
                "rect": rect.to_dict(),
                "center": {"x": cx, "y": cy},
                "scrolled_into_view": scrolled,
            }
            info.update(_extract_state(handle.element, self._mod))
            return info

        return self.submit(_work, timeout=5.0)

    def element_state(self, element_id: str) -> dict[str, Any]:
        """Current selected/checked state, or {} if it has none or is gone."""
        def _work() -> dict[str, Any]:
            handle, _, _ = self._refresh_handle(element_id, require_visible=False)
            return _extract_state(handle.element, self._mod)

        try:
            return self.submit(_work, timeout=1.0)
        except (ValueError, UIATimeoutError):
            return {}

    def _try_pattern(self, el: Any, pattern_name: str) -> bool:
        mod = self._mod
        try:
            if pattern_name == "select":
                pat = el.GetCurrentPattern(mod.UIA_SelectionItemPatternId)
                if not pat:
                    return False
                item = pat.QueryInterface(mod.IUIAutomationSelectionItemPattern)
                self._check_live()
                item.Select()
                return True
            if pattern_name == "toggle":
                pat = el.GetCurrentPattern(mod.UIA_TogglePatternId)
                if not pat:
                    return False
                toggle = pat.QueryInterface(mod.IUIAutomationTogglePattern)
                self._check_live()
                toggle.Toggle()
                return True
            if pattern_name == "invoke":
                pat = el.GetCurrentPattern(mod.UIA_InvokePatternId)
                if not pat:
                    return False
                invoke = pat.QueryInterface(mod.IUIAutomationInvokePattern)
                self._check_live()
                invoke.Invoke()
                return True
            if pattern_name == "expand_collapse":
                pat = el.GetCurrentPattern(mod.UIA_ExpandCollapsePatternId)
                if not pat:
                    return False
                ec = pat.QueryInterface(mod.IUIAutomationExpandCollapsePattern)
                collapsed = ec.CurrentExpandCollapseState == 0
                self._check_live()
                if collapsed:
                    ec.Expand()
                else:
                    ec.Collapse()
                return True
            if pattern_name == "focus":
                self._check_live()
                el.SetFocus()
                return True
        except _TaskAbandoned:
            raise
        except Exception:
            return False
        return False

    def element_hwnd(self, element_id: str) -> int | None:
        handle = self._handles.get(element_id)
        return handle.hwnd if handle is not None else None

    def element_label(self, element_id: str) -> str:
        handle = self._handles.get(element_id)
        return handle.label if handle is not None else ""

    def _scroll_pattern(self, el: Any, delta_y: int, delta_x: int) -> Any:
        """Return el's scroll pattern if it can scroll in the requested direction(s)."""
        try:
            raw = el.GetCurrentPattern(self._mod.UIA_ScrollPatternId)
            if not raw:
                return None
            pattern = raw.QueryInterface(self._mod.IUIAutomationScrollPattern)
            if delta_y and not pattern.CurrentVerticallyScrollable:
                return None
            if delta_x and not pattern.CurrentHorizontallyScrollable:
                return None
            return pattern
        except Exception:
            return None

    def scroll_element(
        self, hwnd: int | None, element_id: str | None, delta_y: int, delta_x: int
    ) -> dict:
        """Scroll through UIA: element_id's nearest scrollable ancestor, or hwnd's largest one."""
        def _work() -> dict:
            pattern = None
            scroll_rect: Rect | None = None
            if element_id is not None:
                handle, rect, _ = self._refresh_handle(element_id, require_visible=False)
                scroll_rect = rect
                target = handle.hwnd
                el = handle.element
                for _ in range(40):
                    pattern = self._scroll_pattern(el, delta_y, delta_x)
                    if pattern is not None:
                        break
                    el = self._walker.GetParentElementBuildCache(el, self._cache_req)
                    if not el:
                        break
            else:
                if hwnd is None or not user32.IsWindow(hwnd):
                    raise ValueError(f"Invalid window handle: {hwnd}")
                target = int(hwnd)
                try:
                    scroll_rect = get_window_rect(target)
                except Exception:
                    scroll_rect = None
                root = self._uia.ElementFromHandleBuildCache(target, self._cache_req)
                scrollable = self._uia.CreatePropertyCondition(
                    self._mod.UIA_IsScrollPatternAvailablePropertyId, True
                )
                found = root.FindAllBuildCache(
                    self._mod.TreeScope_Subtree, scrollable, self._cache_req
                )
                candidates = [found.GetElement(i) for i in range(found.Length)]
                candidates.sort(key=_cached_area, reverse=True)
                for el in candidates:
                    pattern = self._scroll_pattern(el, delta_y, delta_x)
                    if pattern is not None:
                        break
            if pattern is None:
                raise ValueError("not_scrollable: nothing here scrolls that way through UI Automation")

            def _position() -> tuple[float, float]:
                return (
                    round(float(pattern.CurrentVerticalScrollPercent), 3),
                    round(float(pattern.CurrentHorizontalScrollPercent), 3),
                )

            before = _position()
            small_back, none, small_forward = 1, 2, 4  # UIA ScrollAmount values
            # One wheel notch is three lines by default.
            for _ in range(min(abs(delta_y), 50) * 3):
                self._check_live()
                pattern.Scroll(none, small_back if delta_y > 0 else small_forward)
            for _ in range(min(abs(delta_x), 50) * 3):
                self._check_live()
                pattern.Scroll(small_forward if delta_x > 0 else small_back, none)
            time.sleep(0.15)
            after = _position()
            res: dict[str, Any] = {
                "hwnd": target,
                "method": "uia",
                "changed": after != before,
                "vertical_percent": after[0],
                "horizontal_percent": after[1],
            }
            if scroll_rect is not None:
                res["rect"] = scroll_rect.to_dict()
            return res

        return self.submit(_work, timeout=8.0)

    def invoke_element(self, element_id: str, allow_focus: bool = True) -> dict:
        """Invoke a UIA action pattern directly (works even on clipped/off-screen elements)."""
        def _work() -> dict:
            handle, rect, _ = self._refresh_handle(
                element_id, scroll_into_view=False, require_visible=False
            )
            order = _ROLE_PATTERN_ORDER.get(handle.role, _DEFAULT_PATTERN_ORDER)
            used: str | None = None
            for pname in order:
                if pname == "focus" and not allow_focus:
                    continue
                if self._try_pattern(handle.element, pname):
                    used = pname
                    break
            if used is None:
                raise ValueError(
                    f"Element '{element_id}' ({handle.role}) supports no UIA action pattern "
                    "(Invoke/Select/Toggle/ExpandCollapse)"
                )

            result: dict[str, Any] = {
                "id": element_id,
                "hwnd": handle.hwnd,
                "method": "uia",
                "pattern_used": used,
                "role": handle.role,
                "name": handle.name,
                "rect": rect.to_dict(),
            }
            # Best-effort refresh — invoking a button may close the dialog immediately.
            try:
                updated = handle.element.BuildUpdatedCache(self._cache_req)
                handle.element = updated
                result.update(_extract_state(updated, self._mod))
            except Exception:
                pass
            return result

        return self.submit(_work, timeout=5.0)

    def element_from_point(self, x: int, y: int) -> dict | None:
        """Return lightweight UIA element metadata under physical screen (x, y)."""
        def _work() -> dict | None:
            try:
                el = self._uia.ElementFromPointBuildCache(
                    wintypes.POINT(int(x), int(y)), self._cache_req
                )
                if not el:
                    return None
                return {
                    "role": _role_of(el),
                    "name": str(el.CachedName or ""),
                    "automation_id": str(el.CachedAutomationId or ""),
                    "class_name": str(el.CachedClassName or ""),
                    "rect": _rect_from_uia(el.CachedBoundingRectangle).to_dict(),
                }
            except Exception:
                return None

        try:
            return self.submit(_work, timeout=2.0)
        except UIATimeoutError:
            return None

    def set_element_value(self, element_id: str, value: str, replace: bool = True) -> dict:
        """Set the whole value. replace=False refuses if the field already holds text."""
        def _work() -> dict:
            handle, rect, _ = self._refresh_handle(
                element_id, scroll_into_view=False, require_visible=False
            )
            pattern = handle.element.GetCurrentPattern(self._mod.UIA_ValuePatternId)
            if not pattern:
                raise ValueError(f"Element '{element_id}' does not support ValuePattern")
            vp = pattern.QueryInterface(self._mod.IUIAutomationValuePattern)
            if not replace and str(vp.CurrentValue or "").strip():
                raise ValueError(
                    "field_not_empty: this would replace the field's existing text; "
                    "pass select_all=True if that is intended"
                )
            self._check_live()
            vp.SetValue(value)
            return {
                "id": element_id,
                "hwnd": handle.hwnd,
                "method": "uia_set_value",
                "rect": rect.to_dict(),
            }

        return self.submit(_work, timeout=5.0)


_worker = UIAWorker()


def get_ui_tree(
    hwnd: int,
    query: str | None = None,
    interactive_only: bool = True,
    roles: list[str] | None = None,
    automation_id_prefix: str | None = None,
    compact: bool = False,
    max_nodes: int = 200,
    max_depth: int = 28,
    timeout_ms: int = 4000,
    offscreen: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict:
    return _worker.get_ui_tree(
        hwnd=hwnd,
        query=query,
        interactive_only=interactive_only,
        roles=roles,
        automation_id_prefix=automation_id_prefix,
        compact=compact,
        max_nodes=max_nodes,
        max_depth=max_depth,
        timeout_ms=timeout_ms,
        offscreen=offscreen,
        cancel_event=cancel_event,
    )


def find_element(hwnd: int, query: str | None = None, **options: Any) -> dict[str, Any]:
    return _worker.find_element(hwnd, query, **options)


def resolve_element(element_id: str, scroll_into_view: bool = True) -> dict:
    return _worker.resolve_element(element_id, scroll_into_view=scroll_into_view)


def element_state(element_id: str) -> dict[str, Any]:
    return _worker.element_state(element_id)


def element_hwnd(element_id: str) -> int | None:
    return _worker.element_hwnd(element_id)


def element_label(element_id: str) -> str:
    """The element's name for on-screen text; "" when it only has contents to go by."""
    return _worker.element_label(element_id)


def scroll_element(hwnd: int | None, element_id: str | None, delta_y: int, delta_x: int) -> dict:
    return _worker.scroll_element(hwnd, element_id, delta_y, delta_x)


def invoke_element(element_id: str, allow_focus: bool = True) -> dict:
    return _worker.invoke_element(element_id, allow_focus=allow_focus)


def element_from_point(x: int, y: int) -> dict | None:
    return _worker.element_from_point(x, y)


def set_element_value(element_id: str, value: str, replace: bool = True) -> dict:
    return _worker.set_element_value(element_id, value, replace=replace)
