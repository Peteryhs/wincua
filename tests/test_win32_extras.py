"""Tests for list_windows filters and launch_app target resolution (no real launches)."""

from __future__ import annotations

import os

from wincua.win32 import _resolve_app_path, list_windows


def test_list_windows_min_size_filter() -> None:
    all_windows = list_windows()
    huge = list_windows(min_width=100000, min_height=100000)
    assert huge == []
    assert len(all_windows) > 0  # sanity: the unfiltered call sees windows


def test_list_windows_exclude_minimized() -> None:
    windows = list_windows(include_minimized=False)
    for w in windows:
        assert w["is_minimized"] is False, f"minimized window leaked: {w['title']}"


def test_list_windows_filter_text() -> None:
    windows = list_windows(filter_text=" definitely-no-such-window-title-xyz ")
    assert windows == []


def test_resolve_app_path_known_apps() -> None:
    for name in ("notepad", "calc"):
        path = _resolve_app_path(name)
        assert path, f"could not resolve {name}"
        assert os.path.isfile(path), f"resolved path does not exist: {path}"
        assert path.lower().endswith(".exe")


def test_resolve_app_path_existing_path_passthrough() -> None:
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "calc.exe")
    assert _resolve_app_path(system32) == system32


def test_resolve_app_path_unknown_returns_raw() -> None:
    assert _resolve_app_path("definitely-not-an-app-xyz") == "definitely-not-an-app-xyz"
