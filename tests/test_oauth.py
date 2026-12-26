"""End-to-end OAuth 2.1 security tests: PKCE S256, redirect allowlist, rotation, revocation, lockout, and expiry."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import uvicorn

from wincua.oauth import _digest
from wincua.http_server import build_oauth_http_app, call_http_tool, list_http_tools
from wincua.server import mcp


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIR_OPENER = urllib.request.build_opener(_NoRedirect)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with _NO_REDIR_OPENER.open(req, timeout=5) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _pkce_pair() -> tuple[str, str]:
    verifier = "v" * 48
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _start_server(app):
    port = _free_port()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    return server, t, port


def test_oauth_full_pkce_flow_rotation_and_revocation() -> None:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    app, provider = build_oauth_http_app(mcp, public_url=base, pair_ttl_s=60.0, max_attempts=5)
    assert provider.pairing_secret and len(provider.pairing_secret) >= 40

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

        # 1. Discovery metadata
        st, _, body = _req(f"{base}/.well-known/oauth-protected-resource/mcp")
        assert st == 200 and json.loads(body)["resource"] == f"{base}/mcp"
        st, _, body = _req(f"{base}/.well-known/oauth-authorization-server")
        as_meta = json.loads(body)
        assert st == 200 and as_meta["code_challenge_methods_supported"] == ["S256"]

        # 2. Unauthenticated /mcp returns 401 with RFC 9728 resource_metadata challenge
        st, hdrs, _ = _req(
            f"{base}/mcp",
            method="POST",
            data=b"{}",
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        assert st == 401 and "resource_metadata=" in hdrs.get("www-authenticate", "")

        # 3. Evil redirect_uri rejected at DCR
        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps({"client_name": "Evil", "redirect_uris": ["https://evil.example.com/cb"]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 400 and "invalid_redirect_uri" in body.decode()

        # 4. Valid loopback redirect_uri accepted
        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps(
                {
                    "client_name": "TestClient",
                    "redirect_uris": ["http://127.0.0.1/cb"],
                    "token_endpoint_auth_method": "none",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 201
        client_id = json.loads(body)["client_id"]

        # 5. /authorize redirects to /pair?id=...
        verifier, challenge = _pkce_pair()
        qs = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/cb",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "xyz123",
                "resource": f"{base}/mcp",
            }
        )
        st, hdrs, _ = _req(f"{base}/authorize?{qs}")
        assert st == 302 and hdrs["location"].startswith(f"{base}/pair?id=")
        pair_url = hdrs["location"]

        # 6. GET /pair includes security headers and CSRF token
        st, hdrs, body = _req(pair_url)
        assert st == 200
        assert hdrs.get("x-frame-options") == "DENY"
        assert "content-security-policy" in hdrs
        assert "frame-ancestors 'none'" in hdrs["content-security-policy"]
        assert "form-action" not in hdrs["content-security-policy"]
        assert hdrs.get("cache-control") == "no-store"
        html_text = body.decode()
        pid = re.search(r'name="id" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]
        csrf = re.search(r'name="csrf" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]

        # 7. POST /pair with high-entropy pairing secret redirects with code + state
        secret = provider.pairing_secret
        form = urllib.parse.urlencode({"id": pid, "csrf": csrf, "secret": secret}).encode()
        st, hdrs, _ = _req(
            f"{base}/pair",
            method="POST",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 303
        parsed_redir = urllib.parse.urlparse(hdrs["location"])
        q = urllib.parse.parse_qs(parsed_redir.query)
        assert q["state"] == ["xyz123"]
        code = q["code"][0]

        # 8. Token exchange succeeds and auto-closes pairing window
        tok_form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/cb",
                "code_verifier": verifier,
                "resource": f"{base}/mcp",
            }
        ).encode()
        st, _, body = _req(
            f"{base}/token",
            method="POST",
            data=tok_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 200, body.decode()
        toks = json.loads(body)
        at1, rt1 = toks["access_token"], toks["refresh_token"]
        assert provider.is_pairing_open is False
        st, _, _ = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps({"client_name": "Late", "redirect_uris": ["http://127.0.0.1/cb"]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 400

        # 9. /mcp works with OAuth access token
        tools = list_http_tools(f"{base}/mcp", at1)
        assert len(tools) == 16
        res_ok = call_http_tool(f"{base}/mcp", at1, "list_windows", {})
        assert res_ok["isError"] is False

        # 10. Refresh rotates both tokens and invalidates old ones
        ref_form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
            }
        ).encode()
        st, _, body = _req(
            f"{base}/token",
            method="POST",
            data=ref_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 200
        toks2 = json.loads(body)
        at2 = toks2["access_token"]
        assert at2 != at1
        st, _, _ = _req(
            f"{base}/mcp",
            method="POST",
            data=b"{}",
            headers={"Authorization": f"Bearer {at1}", "Content-Type": "application/json"},
        )
        assert st == 401
        st, _, _ = _req(
            f"{base}/token",
            method="POST",
            data=ref_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 400

        # 11. Revoke invalidates new access token
        rev_form = urllib.parse.urlencode({"token": at2, "client_id": client_id}).encode()
        st, _, _ = _req(
            f"{base}/revoke",
            method="POST",
            data=rev_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 200
        st, _, _ = _req(
            f"{base}/mcp",
            method="POST",
            data=b"{}",
            headers={"Authorization": f"Bearer {at2}", "Content-Type": "application/json"},
        )
        assert st == 401
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_oauth_lockout_after_max_attempts() -> None:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    app, provider = build_oauth_http_app(mcp, public_url=base, pair_ttl_s=60.0, max_attempts=3)
    real_secret = provider.pairing_secret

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

        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps(
                {
                    "client_name": "Brute",
                    "redirect_uris": ["http://127.0.0.1/cb"],
                    "token_endpoint_auth_method": "none",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 201
        client_id = json.loads(body)["client_id"]
        _, challenge = _pkce_pair()
        qs = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/cb",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        _, hdrs, _ = _req(f"{base}/authorize?{qs}")
        _, _, body = _req(hdrs["location"])
        html_text = body.decode()
        pid = re.search(r'name="id" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]
        csrf = re.search(r'name="csrf" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]

        for attempt in range(3):
            form = urllib.parse.urlencode({"id": pid, "csrf": csrf, "secret": "wrong"}).encode()
            st, _, _ = _req(
                f"{base}/pair",
                method="POST",
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == (403 if attempt < 2 else 423)

        assert provider.is_locked is True
        # Even the previously valid secret is rejected once locked
        form = urllib.parse.urlencode({"id": pid, "csrf": csrf, "secret": real_secret}).encode()
        st, _, _ = _req(
            f"{base}/pair",
            method="POST",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 423
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_oauth_pairing_window_expiry() -> None:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    app, provider = build_oauth_http_app(mcp, public_url=base, pair_ttl_s=0.05, max_attempts=3)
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
        time.sleep(0.1)
        assert provider.is_pairing_open is False
        st, _, _ = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps({"client_name": "Expired", "redirect_uris": ["http://127.0.0.1/cb"]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 400
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_oauth_accepts_gemini_six_redirect_uris() -> None:
    app, _ = build_oauth_http_app(mcp, public_url="https://example.ts.net", pair_ttl_s=60.0)
    server, thread, port = _start_server(app)
    base = f"http://127.0.0.1:{port}"
    gemini_uris = [
        "https://oauth-redirect.googleusercontent.com/r/test",
        "https://oauth-redirect.googleusercontent.com/a/test",
        "https://oauth-redirect-sandbox.googleusercontent.com/r/test",
        "https://oauth-redirect-sandbox.googleusercontent.com/a/test",
        "https://oauth-redirect-test.googleusercontent.com/r/test",
        "https://oauth-redirect-test.googleusercontent.com/a/test",
    ]
    try:
        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps(
                {
                    "client_name": "Gemini",
                    "redirect_uris": gemini_uris,
                    "token_endpoint_auth_method": "none",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 201, body.decode()

        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps(
                {
                    "client_name": "Evil",
                    "redirect_uris": ["https://evil.example.com/cb"],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 400 and "invalid_redirect_uri" in body.decode()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_oauth_expired_access_token_preserves_refresh_token() -> None:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    app, provider = build_oauth_http_app(mcp, public_url=base, pair_ttl_s=60.0)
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

        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps(
                {
                    "client_name": "ExpiryTest",
                    "redirect_uris": ["http://127.0.0.1/cb"],
                    "token_endpoint_auth_method": "none",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 201
        client_id = json.loads(body)["client_id"]

        verifier, challenge = _pkce_pair()
        qs = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/cb",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": f"{base}/mcp",
            }
        )
        _, hdrs, _ = _req(f"{base}/authorize?{qs}")
        _, _, body = _req(hdrs["location"])
        html_text = body.decode()
        pid = re.search(r'name="id" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]
        csrf = re.search(r'name="csrf" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]

        form = urllib.parse.urlencode({"id": pid, "csrf": csrf, "secret": provider.pairing_secret}).encode()
        st, hdrs, _ = _req(
            f"{base}/pair",
            method="POST",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 303
        code = urllib.parse.parse_qs(urllib.parse.urlparse(hdrs["location"]).query)["code"][0]

        tok_form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/cb",
                "code_verifier": verifier,
                "resource": f"{base}/mcp",
            }
        ).encode()
        st, _, body = _req(
            f"{base}/token",
            method="POST",
            data=tok_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 200, body.decode()
        toks = json.loads(body)
        at1, rt1 = toks["access_token"], toks["refresh_token"]

        # Expire access token only; refresh token must still work
        provider._access_tokens[_digest(at1)].expires_at = int(time.time()) - 1
        st, _, _ = _req(
            f"{base}/mcp",
            method="POST",
            data=b"{}",
            headers={"Authorization": f"Bearer {at1}", "Content-Type": "application/json"},
        )
        assert st == 401

        ref_form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
            }
        ).encode()
        st, _, body = _req(
            f"{base}/token",
            method="POST",
            data=ref_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 200, body.decode()
        at2 = json.loads(body)["access_token"]
        tools = list_http_tools(f"{base}/mcp", at2)
        assert len(tools) == 16
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_oauth_persists_clients_and_hashed_logins(tmp_path) -> None:
    import asyncio
    from wincua.oauth import HardenedOAuthProvider
    from mcp.shared.auth import OAuthClientInformationFull

    clients_file = tmp_path / "oauth_clients.json"
    p1 = HardenedOAuthProvider(
        issuer_url="https://example.ts.net",
        resource_server_url="https://example.ts.net/mcp",
        clients_path=clients_file,
        max_attempts=2,
    )
    client = OAuthClientInformationFull(
        client_id="client-persist-1",
        client_name="Gemini",
        redirect_uris=["https://oauth-redirect.googleusercontent.com/r/test"],
        token_endpoint_auth_method="none",
    )
    asyncio.run(p1.register_client(client))
    assert clients_file.exists()

    tok = p1._issue_tokens_locked("client-persist-1", [], "https://example.ts.net/mcp")
    raw_disk = clients_file.read_text(encoding="utf-8") + (tmp_path / "oauth_tokens.json").read_text(encoding="utf-8")
    assert tok.access_token not in raw_disk
    assert (tok.refresh_token or "") not in raw_disk

    # New provider instance reloads both the registration and the login
    p2 = HardenedOAuthProvider(
        issuer_url="https://example.ts.net",
        resource_server_url="https://example.ts.net/mcp",
        clients_path=clients_file,
        max_attempts=2,
    )
    loaded = asyncio.run(p2.get_client("client-persist-1"))
    assert loaded is not None and loaded.client_id == "client-persist-1"
    assert asyncio.run(p2.load_access_token(tok.access_token)) is not None

    # reopen_pairing unlocks and rotates secret without clearing existing active tokens
    p2._locked = True
    p2._failed_attempts = 2
    old_secret = p2.pairing_secret
    new_tok = p2._issue_tokens_locked("client-persist-1", [], "https://example.ts.net/mcp")
    new_secret = p2.reopen_pairing(pair_ttl_s=60.0)
    assert new_secret and new_secret != old_secret
    assert p2.is_locked is False
    assert p2.is_pairing_open is True
    assert p2.status_summary() == "Pairing open"
    assert asyncio.run(p2.load_access_token(new_tok.access_token)) is not None


def test_oauth_reopen_pairing_keeps_open_pair_page_valid() -> None:
    app, provider = build_oauth_http_app(mcp, public_url="http://127.0.0.1:0", pair_ttl_s=60.0)
    server, thread, port = _start_server(app)
    base = f"http://127.0.0.1:{port}"
    try:
        st, _, body = _req(
            f"{base}/register",
            method="POST",
            data=json.dumps(
                {
                    "client_name": "Gemini",
                    "redirect_uris": ["http://127.0.0.1/cb"],
                    "token_endpoint_auth_method": "none",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 201
        client_id = json.loads(body)["client_id"]

        _, challenge = _pkce_pair()
        qs = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1/cb",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        _, hdrs, _ = _req(f"{base}/authorize?{qs}")
        _, _, body = _req(hdrs["location"].replace("http://127.0.0.1:0", base))
        html_text = body.decode()
        pid = re.search(r'name="id" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]
        csrf = re.search(r'name="csrf" value="([^"]+)"', html_text).group(1)  # type: ignore[union-attr]

        # Reopening pairing while /pair is already open must keep pid/csrf valid
        new_secret = provider.reopen_pairing(pair_ttl_s=60.0)
        form = urllib.parse.urlencode({"id": pid, "csrf": csrf, "secret": new_secret}).encode()
        st, hdrs, _ = _req(
            f"{base}/pair",
            method="POST",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert st == 303
        q = urllib.parse.parse_qs(urllib.parse.urlparse(hdrs["location"]).query)
        assert "code" in q
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _pair_like_gemini(base: str, provider) -> tuple[dict[str, str], dict[str, str]]:
    """Register with a client secret, as Google does, and pair. Returns (credentials, tokens)."""
    form_type = {"Content-Type": "application/x-www-form-urlencoded"}
    st, _, body = _req(
        f"{base}/register",
        method="POST",
        data=json.dumps(
            {
                "client_name": "Google",
                "redirect_uris": ["http://127.0.0.1/cb"],
                "token_endpoint_auth_method": "client_secret_post",
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert st == 201, body.decode()
    creds = {k: json.loads(body)[k] for k in ("client_id", "client_secret")}
    verifier, challenge = _pkce_pair()
    qs = urllib.parse.urlencode(
        {
            "client_id": creds["client_id"],
            "redirect_uri": "http://127.0.0.1/cb",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    _, hdrs, _ = _req(f"{base}/authorize?{qs}")
    _, _, body = _req(hdrs["location"])
    fields = dict(re.findall(r'name="(id|csrf)" value="([^"]+)"', body.decode()))
    form = urllib.parse.urlencode({**fields, "secret": provider.pairing_secret}).encode()
    _, hdrs, _ = _req(f"{base}/pair", method="POST", data=form, headers=form_type)
    code = urllib.parse.parse_qs(urllib.parse.urlparse(hdrs["location"]).query)["code"][0]
    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "http://127.0.0.1/cb",
            "code_verifier": verifier,
            **creds,
        }
    ).encode()
    st, _, body = _req(f"{base}/token", method="POST", data=form, headers=form_type)
    assert st == 200, body.decode()
    return creds, json.loads(body)


def test_gemini_stays_paired_across_restarts_and_repeated_refreshes(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from wincua.tray import _ServerController

    port = _free_port()
    base = f"http://127.0.0.1:{port}"

    def controller() -> _ServerController:
        return _ServerController(public_url=base, port=port, manage_funnel=False, clients_path=tmp_path / "clients.json")

    def refresh(_: int = 0) -> tuple[int, dict[str, str]]:
        form = urllib.parse.urlencode(
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], **creds}
        ).encode()
        st, _, body = _req(
            f"{base}/token",
            method="POST",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        return st, json.loads(body)

    ctrl = controller()
    assert ctrl.start()[0]
    try:
        creds, tokens = _pair_like_gemini(base, ctrl.provider)
        assert ctrl.status_text() == "Paired"
    finally:
        ctrl.stop()

    ctrl = controller()
    assert ctrl.start()[0]
    try:
        assert ctrl.provider.has_login
        assert list_http_tools(f"{base}/mcp", tokens["access_token"])

        # Refreshes at once, or repeated after a lost reply, all succeed with the same refresh token.
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(refresh, range(4)))
        assert [st for st, _ in results] == [200] * 4
        assert {r["refresh_token"] for _, r in results} == {tokens["refresh_token"]}
        for access in [tokens["access_token"], *(r["access_token"] for _, r in results)]:
            assert list_http_tools(f"{base}/mcp", access)

        assert ctrl.provider.sign_out_all() == 1
        assert refresh()[0] == 400
    finally:
        ctrl.stop()

    ctrl = controller()
    assert ctrl.start()[0]
    try:
        assert not ctrl.provider.has_login
        assert refresh()[0] == 400
    finally:
        ctrl.stop()


def test_registering_again_keeps_the_login_in_use(tmp_path) -> None:
    import asyncio

    from mcp.shared.auth import OAuthClientInformationFull
    from wincua.oauth import HardenedOAuthProvider

    def register(name: str) -> None:
        asyncio.run(
            provider.register_client(
                OAuthClientInformationFull(
                    client_id=name, redirect_uris=["https://oauth-redirect.googleusercontent.com/r/test"]
                )
            )
        )

    provider = HardenedOAuthProvider(
        "https://example.ts.net", "https://example.ts.net/mcp", max_registrations=2, clients_path=tmp_path / "c.json"
    )
    register("in-use")
    token = provider._issue_tokens_locked("in-use", [], None)
    register("unused")
    register("new")
    assert set(provider._clients) == {"in-use", "new"}
    assert asyncio.run(provider.load_access_token(token.access_token)) is not None


def test_unreadable_saved_logins_do_not_stop_startup(tmp_path) -> None:
    from wincua.oauth import HardenedOAuthProvider

    (tmp_path / "oauth_tokens.json").write_text('{"refresh": 3', encoding="utf-8")
    provider = HardenedOAuthProvider(
        "https://example.ts.net", "https://example.ts.net/mcp", clients_path=tmp_path / "c.json"
    )
    assert not provider.has_login and provider.is_pairing_open
