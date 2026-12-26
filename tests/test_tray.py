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


def _fake_tailscale(monkeypatch, tmp_path, script: str) -> None:
    import subprocess
    import sys

    from wincua import tray

    code = tmp_path / "tailscale.py"
    code.write_text(script, encoding="utf-8")
    popen = subprocess.Popen
    monkeypatch.setattr(tray, "_tailscale_exe", lambda: "tailscale")

    def _popen(cmd, *args, **kwargs):
        return popen([sys.executable, str(code), *cmd[1:]] if cmd[0] == "tailscale" else cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _popen)


def test_funnel_opens_approval_page_and_keeps_waiting(monkeypatch, tmp_path) -> None:
    from wincua import tray

    opened: list[str] = []
    monkeypatch.setattr(tray.webbrowser, "open", opened.append)
    _fake_tailscale(
        monkeypatch,
        tmp_path,
        "import time\nprint('To enable, visit:\\n\\n   https://login.tailscale.com/f/funnel?node=abc\\n', flush=True)\ntime.sleep(60)",
    )
    ok, msg, pending = tray.start_tailscale_funnel(1234)
    try:
        assert not ok and "Approve" in msg
        assert opened == ["https://login.tailscale.com/f/funnel?node=abc"]
        assert pending is not None and pending.poll() is None
    finally:
        if pending is not None:
            pending.kill()


def test_funnel_success_and_failure(monkeypatch, tmp_path) -> None:
    from wincua import tray

    _fake_tailscale(monkeypatch, tmp_path, "print('Available on the internet: https://pc.example.ts.net')")
    assert tray.start_tailscale_funnel(1234)[0] is True
    _fake_tailscale(monkeypatch, tmp_path, "import sys\nprint('not signed in', file=sys.stderr)\nsys.exit(1)")
    assert tray.start_tailscale_funnel(1234) == (False, "not signed in", None)


def test_start_waits_for_tailscale_to_be_connected(monkeypatch, tmp_path) -> None:
    from wincua import tray

    status = "import json\nprint(json.dumps({'BackendState': '%s', 'Self': {'DNSName': 'pc.example.ts.net.'}}))"
    _fake_tailscale(monkeypatch, tmp_path, status % "Stopped")
    ctrl = _ServerController(public_url=None, port=_free_port(), clients_path=tmp_path / "clients.json")
    ok, msg = ctrl.start()
    assert not ok and "Tailscale isn't connected" in msg and not ctrl.is_running

    _fake_tailscale(monkeypatch, tmp_path, status % "Running")
    monkeypatch.setattr(tray, "start_tailscale_funnel", lambda port: (True, "", None))
    monkeypatch.setattr(tray, "stop_tailscale_funnel", lambda: None)
    try:
        assert ctrl.start() == (True, "Running")
        assert ctrl.mcp_url == "https://pc.example.ts.net/mcp"
    finally:
        ctrl.stop()


def test_quit_only_closes_a_tray_from_the_same_folder(monkeypatch) -> None:
    import os

    from wincua import tray

    posted: list[int] = []
    windows = {None: 10, 10: 20, 20: 0}
    paths = {1: r"C:\\Here\\pythonw.exe", 2: r"C:\\Elsewhere\\pythonw.exe"}
    assert os.path.isabs(tray._get_process_path(os.getpid()))
    assert os.getpid() in tray._process_parents()

    def owner(hwnd, pid) -> int:
        pid._obj.value = hwnd // 10
        return 1

    class _User32:
        FindWindowExW = staticmethod(lambda parent, after, cls, title: windows[after])
        GetWindowThreadProcessId = staticmethod(owner)
        PostMessageW = staticmethod(lambda hwnd, *args: posted.append(hwnd))

    monkeypatch.setattr(tray, "user32", _User32)
    monkeypatch.setattr(tray.sys, "executable", r"C:\\Here\\python.exe")
    monkeypatch.setattr(tray, "_get_process_path", lambda pid: paths.get(pid, ""))
    monkeypatch.setattr(tray, "is_process_running", lambda pid: False)
    tray.close_running_tray()
    assert posted == [10]
