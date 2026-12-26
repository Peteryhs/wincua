"""Shared fixtures."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest


@pytest.fixture(scope="session", autouse=True)
def _classic_ui_default() -> Iterator[None]:
    """Use the classic overlay in tests unless a test explicitly enables Wake."""
    previous = os.environ.get("WINCUA_UI")
    os.environ["WINCUA_UI"] = "classic"
    try:
        from wincua.wake.client import set_pace_check, set_presenter

        set_presenter(None)
        set_pace_check(None)
    except Exception:
        pass
    yield
    if previous is None:
        os.environ.pop("WINCUA_UI", None)
    else:
        os.environ["WINCUA_UI"] = previous


@pytest.fixture(scope="session", autouse=True)
def _isolated_capture_dir() -> Iterator[None]:
    """Keep test screenshots out of the real capture folder and delete them afterwards."""
    previous = os.environ.get("WINCUA_CAPTURE_DIR")
    with tempfile.TemporaryDirectory(prefix="wincua-tests-", ignore_cleanup_errors=True) as tmp:
        os.environ["WINCUA_CAPTURE_DIR"] = tmp
        yield
        if previous is None:
            os.environ.pop("WINCUA_CAPTURE_DIR", None)
        else:
            os.environ["WINCUA_CAPTURE_DIR"] = previous
