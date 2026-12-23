"""Dedicated-STA UI Automation worker with IUIAutomationCacheRequest and handle validation."""

from __future__ import annotations

import ctypes.wintypes as wintypes
import itertools
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable

from .win32 import Rect, ensure_dpi_awareness, get_window_rect, user32

_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_MAX_HANDLES = 2000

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


@dataclass
class _CachedHandle:
    element: Any
    hwnd: int
    generation: int
    runtime_id: tuple[int, ...] | None
    rect: Rect
    name: str
    role: str


def _rect_from_uia(raw_rect: Any) -> Rect:
    left = int(raw_rect.left)
    top = int(raw_rect.top)
    right = int(raw_rect.right)
    bottom = int(raw_rect.bottom)
    return Rect(left, top, max(0, right - left), max(0, bottom - top))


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
    walker: Any,
    cache_req: Any,
    mod: Any,
    max_parts: int = 8,
) -> str:
    parts: list[str] = []
    seen: set[str] = set()

    def _add(txt: str) -> None:
        if txt and txt not in seen and len(parts) < max_parts:
            seen.add(txt)
            parts.append(txt)

    for ch in children:
        if len(parts) >= max_parts:
            break
        txt, _ = _node_text_and_value(ch, mod)
        if txt:
            _add(txt)
            continue
        try:
            gch = walker.GetFirstChildElementBuildCache(ch, cache_req)
            while gch and len(parts) < max_parts:
                gtxt, _ = _node_text_and_value(gch, mod)
                _add(gtxt)
                gch = walker.GetNextSiblingElementBuildCache(gch, cache_req)
        except Exception:
            pass
    return " | ".join(parts)


_TEXT_FALLBACK_ROLES = {"ListItem", "TreeItem", "DataItem"}


def _is_clipped_or_offscreen(rect: Rect, clip_rect: Rect, is_offscreen: bool) -> bool:
    """Return True if an element is offscreen, zero-sized, or its center lies outside clip_rect."""
    if is_offscreen or rect.width <= 0 or rect.height <= 0:
        return True
    if clip_rect.width <= 0 or clip_rect.height <= 0:
        return True
    cx, cy = rect.center
    return not (clip_rect.x <= cx < clip_rect.right and clip_rect.y <= cy < clip_rect.bottom)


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
        self._tasks: queue.Queue[tuple[Callable[[], Any], Future[Any]]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._handle_counter = itertools.count(1)
        # Only mutated on the STA worker thread:
        self._uia: Any = None
        self._mod: Any = None
        self._cache_req: Any = None
        self._walker: Any = None
        self._handles: dict[str, _CachedHandle] = {}
        self._window_gen: dict[int, int] = {}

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
        uia = comtypes.client.CreateObject(
            _CLSID_CUIAUTOMATION, interface=mod.IUIAutomation
        )
        cache_req = uia.CreateCacheRequest()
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
            cache_req.AddProperty(prop_id)
        cache_req.TreeScope = mod.TreeScope_Element
        walker = uia.ControlViewWalker

        self._mod = mod
        self._uia = uia
        self._cache_req = cache_req
        self._walker = walker

    def _run(self) -> None:
        import comtypes

        try:
            self._init_com()
        except Exception as exc:
            # Fail queued tasks immediately if COM init fails
            while True:
                fn, fut = self._tasks.get()
                if not fut.done():
                    fut.set_exception(exc)

        try:
            while True:
                fn, fut = self._tasks.get()
                if fut.done():
                    continue
                try:
                    fut.set_result(fn())
                except Exception as exc:
                    fut.set_exception(exc)
        finally:
            comtypes.CoUninitialize()

    def submit(self, fn: Callable[[], Any], timeout: float | None = None) -> Any:
        self._ensure_started()
        fut: Future[Any] = Future()
        self._tasks.put((fn, fut))
        return fut.result(timeout=timeout)

    def _store_handle(self, handle: _CachedHandle) -> str:
        eid = f"e{next(self._handle_counter)}"
        self._handles[eid] = handle
        while len(self._handles) > _MAX_HANDLES:
            oldest = next(iter(self._handles))
            del self._handles[oldest]
        return eid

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
        cancel_event: threading.Event | None = None,
    ) -> dict:
        def _work() -> dict:
            if not user32.IsWindow(hwnd):
                raise ValueError(f"Invalid window handle: {hwnd}")
            hwnd_i = int(hwnd)
            # Invalidate all handles from prior snapshots of this window.
            gen = self._window_gen.get(hwnd_i, 0) + 1
            self._window_gen[hwnd_i] = gen
            for k in [k for k, h in self._handles.items() if h.hwnd == hwnd_i]:
                del self._handles[k]

            win_rect = get_window_rect(hwnd_i)
            root = self._uia.ElementFromHandleBuildCache(hwnd_i, self._cache_req)
            deadline = time.monotonic() + max(0.1, timeout_ms / 1000.0)
            needle = query.lower() if query else None
            role_filter = {r.strip().lower() for r in roles if r.strip()} if roles else None
            id_prefix = automation_id_prefix.lower() if automation_id_prefix else None

            elements: list[dict] = []
            truncated = False
            timed_out = False

            # Iterative DFS stack: (element, depth, clip_rect)
            stack: list[tuple[Any, int, Rect]] = [(root, 0, win_rect)]
            while stack:
                if cancel_event and cancel_event.is_set():
                    truncated = True
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    truncated = True
                    break

                el, depth, clip_rect = stack.pop()
                name, value = _node_text_and_value(el, self._mod)
                try:
                    ct_id = int(el.CachedControlType)
                except Exception:
                    ct_id = 0
                role = _CONTROL_TYPE_NAMES.get(ct_id, str(ct_id))
                try:
                    auto_id = str(el.CachedAutomationId or "")
                except Exception:
                    auto_id = ""
                try:
                    class_name = str(el.CachedClassName or "")
                except Exception:
                    class_name = ""
                try:
                    is_enabled = bool(el.CachedIsEnabled)
                except Exception:
                    is_enabled = True
                try:
                    is_offscreen = bool(el.CachedIsOffscreen)
                except Exception:
                    is_offscreen = False
                try:
                    focused = bool(el.CachedHasKeyboardFocus)
                except Exception:
                    focused = False
                try:
                    rect = _rect_from_uia(el.CachedBoundingRectangle)
                except Exception:
                    rect = Rect(0, 0, 0, 0)

                children: list[Any] = []
                if depth < max_depth:
                    try:
                        child = self._walker.GetFirstChildElementBuildCache(
                            el, self._cache_req
                        )
                        while child:
                            if time.monotonic() >= deadline or (
                                cancel_event and cancel_event.is_set()
                            ):
                                timed_out = time.monotonic() >= deadline
                                truncated = True
                                break
                            children.append(child)
                            child = self._walker.GetNextSiblingElementBuildCache(
                                child, self._cache_req
                            )
                    except Exception:
                        pass

                if not name and role in _TEXT_FALLBACK_ROLES and children:
                    name = _collect_descendant_text(
                        children, self._walker, self._cache_req, self._mod
                    )

                matches_query = (
                    needle is None
                    or needle in name.lower()
                    or needle in value.lower()
                    or needle in auto_id.lower()
                    or needle in role.lower()
                    or needle in class_name.lower()
                )
                matches_prefix = id_prefix is None or auto_id.lower().startswith(id_prefix)
                if role_filter is not None:
                    role_ok = role.lower() in role_filter
                else:
                    role_ok = (
                        not interactive_only
                        or role in _INTERACTIVE_ROLES
                        or focused
                        or (needle is not None and role in ("Text", "Pane") and matches_query)
                    )
                visible_rect = rect.width > 0 and rect.height > 0 and not is_offscreen

                if role_ok and matches_query and matches_prefix and visible_rect:
                    eid = self._store_handle(
                        _CachedHandle(
                            element=el,
                            hwnd=hwnd_i,
                            generation=gen,
                            runtime_id=_runtime_id_tuple(el),
                            rect=rect,
                            name=name,
                            role=role,
                        )
                    )
                    state = _extract_state(el, self._mod)
                    clipped = _is_clipped_or_offscreen(rect, clip_rect, is_offscreen)
                    if compact:
                        node: dict[str, Any] = {
                            "id": eid,
                            "role": role,
                            "name": name,
                        }
                        if value and value != name:
                            node["value"] = value
                        node.update(state)
                        if focused:
                            node["focused"] = True
                        if not is_enabled:
                            node["enabled"] = False
                        if clipped:
                            node["clipped"] = True
                    else:
                        rel_rect = Rect(
                            rect.x - win_rect.x,
                            rect.y - win_rect.y,
                            rect.width,
                            rect.height,
                        )
                        node = {
                            "id": eid,
                            "role": role,
                            "name": name,
                            "automation_id": auto_id,
                            "enabled": is_enabled,
                            "focused": focused,
                            "rect": rel_rect.to_dict(),
                            "screen_rect": rect.to_dict(),
                        }
                        if value and value != name:
                            node["value"] = value
                        node.update(state)
                        if clipped:
                            node["clipped"] = True
                    elements.append(node)
                    if len(elements) >= max_nodes:
                        truncated = True
                        break

                if children:
                    child_clip = (
                        _intersect_rect(clip_rect, rect)
                        if _is_scroll_container(el, self._mod) and rect.width > 0 and rect.height > 0
                        else clip_rect
                    )
                    for ch in reversed(children):
                        stack.append((ch, depth + 1, child_clip))

            return {
                "hwnd": hwnd_i,
                "generation": gen,
                "window_rect": win_rect.to_dict(),
                "node_count": len(elements),
                "truncated": truncated,
                "timed_out": timed_out,
                "elements": elements,
            }

        return self.submit(_work, timeout=max(2.0, timeout_ms / 1000.0 + 3.0))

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
        if handle.generation != self._window_gen.get(handle.hwnd):
            self._handles.pop(element_id, None)
            raise ValueError(
                f"stale_element_id: '{element_id}' is from an older snapshot; call get_ui_tree again"
            )
        if not user32.IsWindow(handle.hwnd):
            self._handles.pop(element_id, None)
            raise ValueError(
                f"stale_element_id: window for '{element_id}' no longer exists; call list_windows/get_ui_tree"
            )
        try:
            updated = handle.element.BuildUpdatedCache(self._cache_req)
            rect = _rect_from_uia(updated.CachedBoundingRectangle)
            is_offscreen = bool(updated.CachedIsOffscreen)
        except Exception as exc:
            self._handles.pop(element_id, None)
            raise ValueError(
                f"stale_element_id: '{element_id}' is no longer valid; call get_ui_tree again"
            ) from exc

        new_rid = _runtime_id_tuple(updated)
        if handle.runtime_id and new_rid and new_rid != handle.runtime_id:
            self._handles.pop(element_id, None)
            raise ValueError(
                f"stale_element_id: '{element_id}' identity changed; call get_ui_tree again"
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
                        sip.ScrollIntoView()
                        scrolled = True
                        time.sleep(0.06)
                        updated = updated.BuildUpdatedCache(self._cache_req)
                        rect = _rect_from_uia(updated.CachedBoundingRectangle)
                        is_offscreen = bool(updated.CachedIsOffscreen)
                        win_rect = get_window_rect(handle.hwnd)
                        viewport = self._compute_live_viewport(updated, win_rect)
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

    def _try_pattern(self, el: Any, pattern_name: str) -> bool:
        mod = self._mod
        try:
            if pattern_name == "select":
                pat = el.GetCurrentPattern(mod.UIA_SelectionItemPatternId)
                if not pat:
                    return False
                pat.QueryInterface(mod.IUIAutomationSelectionItemPattern).Select()
                return True
            if pattern_name == "toggle":
                pat = el.GetCurrentPattern(mod.UIA_TogglePatternId)
                if not pat:
                    return False
                pat.QueryInterface(mod.IUIAutomationTogglePattern).Toggle()
                return True
            if pattern_name == "invoke":
                pat = el.GetCurrentPattern(mod.UIA_InvokePatternId)
                if not pat:
                    return False
                pat.QueryInterface(mod.IUIAutomationInvokePattern).Invoke()
                return True
            if pattern_name == "expand_collapse":
                pat = el.GetCurrentPattern(mod.UIA_ExpandCollapsePatternId)
                if not pat:
                    return False
                ec = pat.QueryInterface(mod.IUIAutomationExpandCollapsePattern)
                if ec.CurrentExpandCollapseState == 0:  # Collapsed
                    ec.Expand()
                else:
                    ec.Collapse()
                return True
            if pattern_name == "focus":
                el.SetFocus()
                return True
        except Exception:
            return False
        return False

    def invoke_element(self, element_id: str) -> dict:
        """Invoke a UIA action pattern directly (works even on clipped/off-screen elements)."""
        def _work() -> dict:
            handle, _rect, _ = self._refresh_handle(
                element_id, scroll_into_view=False, require_visible=False
            )
            order = _ROLE_PATTERN_ORDER.get(handle.role, _DEFAULT_PATTERN_ORDER)
            used: str | None = None
            for pname in order:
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
                ct_id = int(el.CachedControlType)
                return {
                    "role": _CONTROL_TYPE_NAMES.get(ct_id, str(ct_id)),
                    "name": str(el.CachedName or ""),
                    "automation_id": str(el.CachedAutomationId or ""),
                    "class_name": str(el.CachedClassName or ""),
                    "rect": _rect_from_uia(el.CachedBoundingRectangle).to_dict(),
                }
            except Exception:
                return None

        return self.submit(_work, timeout=2.0)

    def set_element_value(self, element_id: str, value: str) -> dict:
        def _work() -> dict:
            handle, rect, _ = self._refresh_handle(
                element_id, scroll_into_view=False, require_visible=False
            )
            pattern = handle.element.GetCurrentPattern(self._mod.UIA_ValuePatternId)
            if not pattern:
                raise ValueError(f"Element '{element_id}' does not support ValuePattern")
            vp = pattern.QueryInterface(self._mod.IUIAutomationValuePattern)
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
        cancel_event=cancel_event,
    )


def resolve_element(element_id: str, scroll_into_view: bool = True) -> dict:
    return _worker.resolve_element(element_id, scroll_into_view=scroll_into_view)


def invoke_element(element_id: str) -> dict:
    return _worker.invoke_element(element_id)


def element_from_point(x: int, y: int) -> dict | None:
    return _worker.element_from_point(x, y)


def set_element_value(element_id: str, value: str) -> dict:
    return _worker.set_element_value(element_id, value)
