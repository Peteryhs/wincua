"""Unit tests for the zero-polling Win32 system tray host."""

from __future__ import annotations

import socket
import urllib.request

from wincua.tray import _ServerController, _create_circle_icon, user32


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_create_circle_icon_lifecycle() -> None:
    hicon = _create_circle_icon(34, 197, 94)
    assert hicon
    assert user32.DestroyIcon(hicon)


def test_server_controller_start_reopen_stop_restart(tmp_path) -> None:
    port = _free_port()
    ctrl = _ServerController(
        public_url=f"http://127.0.0.1:{port}",
        host="127.0.0.1",
        port=port,
        manage_funnel=False,
        clients_path=tmp_path / "clients.json",
    )
    assert ctrl.status_text() == "Stopped"

    ok, msg = ctrl.start()
    assert ok, msg
    assert ctrl.is_running
    assert ctrl.status_text() == "Pairing open"

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource",
            timeout=5,
        ) as resp:
            assert resp.status == 200

        old_secret = ctrl.provider.pairing_secret
        new_secret = ctrl.reopen_pairing()
        assert new_secret and new_secret != old_secret
        assert ctrl.provider.is_pairing_open is True
    finally:
        ctrl.stop()

    assert not ctrl.is_running
    assert ctrl.status_text() == "Stopped"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            raise AssertionError("Port should be closed after stop()")
    except OSError:
        pass

    # Restart cleanly on the same port
    ok, msg = ctrl.start()
    try:
        assert ok, msg
        assert ctrl.is_running
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource",
            timeout=5,
        ) as resp:
            assert resp.status == 200
    finally:
        ctrl.stop()


def test_server_controller_starts_with_none_stdio(tmp_path) -> None:
    import sys

    port = _free_port()
    ctrl = _ServerController(
        public_url=f"http://127.0.0.1:{port}",
        host="127.0.0.1",
        port=port,
        manage_funnel=False,
        clients_path=tmp_path / "clients.json",
    )
    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        sys.stdout = None
        sys.stderr = None
        ok, msg = ctrl.start()
        assert ok, msg
        assert ctrl.is_running
    finally:
        ctrl.stop()
        sys.stdout, sys.stderr = orig_out, orig_err
