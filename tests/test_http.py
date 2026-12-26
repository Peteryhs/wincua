"""Tests for the authenticated Streamable HTTP server and thin CLI client."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn

from wincua.http_server import build_http_app, call_http_tool, list_http_tools
from wincua.server import mcp


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _raw_post(url: str, body: dict, headers: dict[str, str]) -> int:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def test_build_http_app_requires_token() -> None:
    with pytest.raises(ValueError, match="token"):
        build_http_app(mcp, token="")


def test_streamable_http_auth_client_and_mcp_flow() -> None:
    port = _free_port()
    token = "test-secret-token-12345"
    url = f"http://127.0.0.1:{port}/mcp"

    app = build_http_app(mcp, token=token, allowed_hosts=["127.0.0.1", "localhost"])
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

        init_body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
        assert _raw_post(url, init_body, {}) == 401
        assert _raw_post(url, init_body, {"Authorization": "Bearer wrong"}) == 401
        assert (
            _raw_post(
                url,
                init_body,
                {"Authorization": f"Bearer {token}", "Host": "evil.example.com"},
            )
            == 421
        )

        tools = list_http_tools(url, token)
        tool_names = {t["name"] for t in tools}
        assert tool_names == {
            "list_windows",
            "focus_window",
            "background_mode",
            "capture",
            "get_ui_tree",
            "ocr",
            "find_color",
            "look",
            "click",
            "move",
            "scroll",
            "type_text",
            "press_key",
            "wait_settled",
            "annotate",
            "run_steps",
        }

        res_ok = call_http_tool(url, token, "list_windows", {})
        assert res_ok.get("isError") is False
        assert len(res_ok.get("content", [])) > 0

        res_err = call_http_tool(url, token, "scroll", {"delta_y": 0, "delta_x": 0})
        assert res_err.get("isError") is True
        assert "non-zero" in res_err["content"][0]["text"]
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
