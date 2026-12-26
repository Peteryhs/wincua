"""Authenticated Streamable HTTP MCP server wrapper and thin stdlib CLI client."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.routing import Mount, Route

from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings


_MAX_DRAIN_BYTES = 1024 * 1024
_DRAIN_TIMEOUT_S = 5.0
_SESSION_IDLE_TIMEOUT_S = 24 * 3600.0


async def _drain_body(receive: Any) -> None:
    """Read a rejected request's body, up to a limit.

    Answering while the client is still sending makes the server close the socket with unread
    data, which reaches the client as a connection reset instead of the error response.
    """

    async def _read() -> None:
        seen = 0
        while seen < _MAX_DRAIN_BYTES:
            message = await receive()
            if message["type"] != "http.request":
                return
            seen += len(message.get("body", b""))
            if not message.get("more_body", False):
                return

    try:
        await asyncio.wait_for(_read(), timeout=_DRAIN_TIMEOUT_S)
    except TimeoutError:
        pass


async def _send_json_error(
    receive: Any,
    send: Any,
    status: int,
    message: str,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    await _drain_body(receive)
    body = json.dumps({"error": message}).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class BearerAuthASGI:
    """Pure ASGI middleware enforcing Bearer auth (and optional Host allowlist) without buffering."""

    def __init__(
        self,
        app: Any,
        token: str,
        allowed_hosts: list[str] | None = None,
    ) -> None:
        if not token:
            raise ValueError("HTTP Bearer token must be non-empty")
        self._app = app
        self._token = token
        self._allowed_hosts = (
            {h.strip().lower() for h in allowed_hosts if h.strip()}
            if allowed_hosts
            else None
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        if self._allowed_hosts is not None:
            raw_host = headers.get(b"host", b"").decode("latin-1").strip().lower()
            host_only = raw_host.split(":", 1)[0]
            if host_only not in self._allowed_hosts:
                await _send_json_error(receive, send, 421, "invalid_host")
                return

        auth = headers.get(b"authorization", b"").decode("latin-1").strip()
        if not auth.lower().startswith("bearer "):
            await _send_json_error(
                receive,
                send,
                401,
                "unauthorized",
                extra_headers=[(b"www-authenticate", b"Bearer")],
            )
            return

        supplied = auth[7:].strip()
        if not hmac.compare_digest(supplied, self._token):
            await _send_json_error(
                receive,
                send,
                401,
                "unauthorized",
                extra_headers=[(b"www-authenticate", b"Bearer")],
            )
            return

        await self._app(scope, receive, send)


class HostGuardASGI:
    """Rejects requests whose Host header is not in the allowlist (DNS rebinding guard)."""

    def __init__(self, app: Any, allowed_hosts: list[str] | None) -> None:
        self._app = app
        self._allowed_hosts = (
            {h.strip().lower() for h in allowed_hosts if h.strip()}
            if allowed_hosts
            else None
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and self._allowed_hosts is not None:
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            raw_host = headers.get(b"host", b"").decode("latin-1").strip().lower()
            host_only = raw_host.split(":", 1)[0]
            if host_only not in self._allowed_hosts:
                await _send_json_error(receive, send, 421, "invalid_host")
                return
        await self._app(scope, receive, send)


class OAuthResourceGateASGI:
    """Protects the MCP Streamable HTTP endpoint using an OAuth provider + RFC 9728 challenges."""

    def __init__(
        self,
        app: Any,
        provider: Any,
        resource_metadata_url: str,
        resource_server_url: str,
    ) -> None:
        self._app = app
        self._provider = provider
        self._resource_metadata_url = resource_metadata_url
        self._resource_server_url = resource_server_url.rstrip("/")

    async def _unauth(self, receive: Any, send: Any) -> None:
        challenge = f'Bearer resource_metadata="{self._resource_metadata_url}"'.encode("latin-1")
        await _send_json_error(
            receive,
            send,
            401,
            "unauthorized",
            extra_headers=[(b"www-authenticate", challenge)],
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth = headers.get(b"authorization", b"").decode("latin-1").strip()
        if not auth.lower().startswith("bearer "):
            await self._unauth(receive, send)
            return

        token_str = auth[7:].strip()
        tok = await self._provider.load_access_token(token_str)
        if tok is None:
            await self._unauth(receive, send)
            return
        if tok.expires_at is not None and int(time.time()) >= tok.expires_at:
            await self._unauth(receive, send)
            return
        if tok.resource and tok.resource.rstrip("/") != self._resource_server_url:
            await self._unauth(receive, send)
            return

        await self._app(scope, receive, send)


def default_clients_path() -> Path:
    """Default on-disk path for persisted OAuth client registrations; logins are saved beside it."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return base / "wincua" / "oauth_clients.json"


def build_oauth_http_app(
    mcp_server: Any,
    public_url: str,
    *,
    path: str = "/mcp",
    stateless: bool = False,
    pairing_secret: str | None = None,
    pair_ttl_s: float = 180.0,
    max_attempts: int = 5,
    extra_redirect_hosts: list[str] | None = None,
    static_cli_token: str | None = None,
    allowed_hosts: list[str] | None = None,
    clients_path: Path | None = None,
) -> tuple[HostGuardASGI, Any]:
    """Create a hardened OAuth 2.1 + Streamable HTTP ASGI app for public HTTPS tunnels."""
    from .oauth import HardenedOAuthProvider

    issuer_str = public_url.rstrip("/")
    resource_str = f"{issuer_str}{path}"
    issuer_url = AnyHttpUrl(issuer_str)
    resource_url = AnyHttpUrl(resource_str)

    provider = HardenedOAuthProvider(
        issuer_url=issuer_str,
        resource_server_url=resource_str,
        pairing_secret=pairing_secret,
        pair_ttl_s=pair_ttl_s,
        max_attempts=max_attempts,
        extra_redirect_hosts=extra_redirect_hosts,
        static_cli_token=static_cli_token,
        clients_path=clients_path,
    )

    inner = mcp_server.streamable_http_app(
        streamable_http_path=path,
        stateless_http=stateless,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    # The default of 30 minutes makes Gemini's next call fail after a short break.
    mcp_server.session_manager.session_idle_timeout = _SESSION_IDLE_TIMEOUT_S

    meta_url = str(build_resource_metadata_url(resource_url))
    protected_routes = create_protected_resource_routes(
        resource_url=resource_url,
        authorization_servers=[issuer_url],
        resource_name="wincua",
    )
    # Also serve at root /.well-known/oauth-protected-resource for clients that omit the path suffix.
    root_meta_route = Route(
        "/.well-known/oauth-protected-resource",
        endpoint=protected_routes[0].endpoint,
        methods=["GET", "OPTIONS"],
    )
    auth_routes = create_auth_routes(
        provider=provider,
        issuer_url=issuer_url,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    pair_routes = [
        Route("/pair", endpoint=provider.handle_pair_get, methods=["GET"]),
        Route("/pair", endpoint=provider.handle_pair_post, methods=["POST"]),
    ]
    mcp_mount = Mount(
        "/",
        app=OAuthResourceGateASGI(inner, provider, meta_url, resource_str),
    )

    combined = Starlette(
        routes=[*auth_routes, *protected_routes, root_meta_route, *pair_routes, mcp_mount],
        lifespan=inner.router.lifespan_context,
    )

    public_host = (urlparse(issuer_str).hostname or "").strip("[]").lower()
    hosts = [h for h in (public_host, "127.0.0.1", "localhost") if h]
    if allowed_hosts:
        hosts.extend(allowed_hosts)
    return HostGuardASGI(combined, allowed_hosts=hosts), provider


def run_oauth_http_server(
    mcp_server: Any,
    *,
    public_url: str,
    host: str = "127.0.0.1",
    port: int = 8765,
    path: str = "/mcp",
    stateless: bool = False,
    pair_ttl_s: float = 180.0,
    max_attempts: int = 5,
    extra_redirect_hosts: list[str] | None = None,
    static_cli_token: str | None = None,
    allowed_hosts: list[str] | None = None,
    clients_path: Path | None = None,
) -> None:
    """Run the hardened OAuth 2.1 Streamable HTTP server via uvicorn."""
    import uvicorn

    app, provider = build_oauth_http_app(
        mcp_server,
        public_url=public_url,
        path=path,
        stateless=stateless,
        pair_ttl_s=pair_ttl_s,
        max_attempts=max_attempts,
        extra_redirect_hosts=extra_redirect_hosts,
        static_cli_token=static_cli_token,
        allowed_hosts=allowed_hosts,
        clients_path=default_clients_path() if clients_path is None else clients_path,
    )
    print("=== wincua OAuth 2.1 Streamable HTTP server ===", file=sys.stderr)
    print(f"Public URL:     {public_url.rstrip('/')}{path}", file=sys.stderr)
    print(f"Local bind:     http://{host}:{port}{path}", file=sys.stderr)
    print(f"Pairing secret: {provider.pairing_secret}", file=sys.stderr)
    print(
        f"Security:       256-bit one-time secret | {round(pair_ttl_s)}s window | "
        f"{max_attempts}-attempt lockout | closes after 1 client",
        file=sys.stderr,
    )
    print(f"Tunnel hint:    tailscale funnel {port}", file=sys.stderr)
    print("Safety:         Press physical Escape to abort control; stop server/tunnel when done.", file=sys.stderr)
    uvicorn.run(app, host=host, port=port, log_level="warning")


def build_http_app(
    mcp_server: Any,
    token: str,
    *,
    path: str = "/mcp",
    stateless: bool = False,
    allowed_hosts: list[str] | None = None,
) -> BearerAuthASGI:
    """Create a Bearer-authenticated ASGI app serving mcp_server over Streamable HTTP."""
    if not token:
        raise ValueError("HTTP Bearer token must be non-empty")
    inner = mcp_server.streamable_http_app(
        streamable_http_path=path,
        stateless_http=stateless,
        # Auth is enforced by BearerAuthASGI; disable default localhost-only DNS rebinding check
        # so HTTPS tunnels (Tailscale Funnel, cloudflared, ngrok) work without false 421s.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerAuthASGI(inner, token=token, allowed_hosts=allowed_hosts)


def run_http_server(
    mcp_server: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    path: str = "/mcp",
    token: str | None = None,
    stateless: bool = False,
    allowed_hosts: list[str] | None = None,
) -> None:
    """Run the authenticated Streamable HTTP server via uvicorn."""
    import uvicorn

    actual_token = (token or "").strip() or secrets.token_urlsafe(32)
    app = build_http_app(
        mcp_server,
        token=actual_token,
        path=path,
        stateless=stateless,
        allowed_hosts=allowed_hosts,
    )
    url = f"http://{host}:{port}{path}"
    print("=== wincua Streamable HTTP server ===", file=sys.stderr)
    print(f"Endpoint:    {url}", file=sys.stderr)
    print(f"Token:       {actual_token}", file=sys.stderr)
    print(f"CLI usage:   $env:WINCUA_HTTP_TOKEN=\"{actual_token}\"; wincua call list_windows", file=sys.stderr)
    print(f"Tunnel hint: tailscale funnel {port}", file=sys.stderr)
    print("Safety:      Press physical Escape to abort control; stop server/tunnel when done.", file=sys.stderr)
    uvicorn.run(app, host=host, port=port, log_level="warning")


def _parse_mcp_http_response(raw_bytes: bytes, content_type: str) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if "text/event-stream" in content_type.lower():
        last_obj: dict[str, Any] = {}
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    last_obj = json.loads(payload)
        return last_obj
    return json.loads(text)


def _http_post_jsonrpc(
    url: str,
    token: str,
    message: dict[str, Any],
    *,
    session_id: str | None = None,
    timeout: float = 30.0,
) -> tuple[dict[str, Any], str | None]:
    body = json.dumps(message).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            new_sid = resp.headers.get("Mcp-Session-Id") or session_id
            return _parse_mcp_http_response(raw, ctype), new_sid
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not connect to wincua HTTP server at {url}: {exc.reason}") from exc


def _init_http_session(url: str, token: str, timeout: float = 30.0) -> str | None:
    if not token:
        raise ValueError("Missing Bearer token; set WINCUA_HTTP_TOKEN or pass --token")
    init_resp, session_id = _http_post_jsonrpc(
        url,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "wincua-cli", "version": "0.1.0"},
            },
        },
        timeout=timeout,
    )
    if "error" in init_resp:
        raise RuntimeError(f"MCP initialize error: {init_resp['error']}")
    _http_post_jsonrpc(
        url,
        token,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        session_id=session_id,
        timeout=timeout,
    )
    return session_id


def list_http_tools(url: str, token: str, timeout: float = 30.0) -> list[dict[str, Any]]:
    """List available MCP tools from a running wincua HTTP daemon."""
    session_id = _init_http_session(url, token, timeout=timeout)
    resp, _ = _http_post_jsonrpc(
        url,
        token,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        session_id=session_id,
        timeout=timeout,
    )
    if "error" in resp:
        raise RuntimeError(f"tools/list error: {resp['error']}")
    return list(resp.get("result", {}).get("tools", []))


def call_http_tool(
    url: str,
    token: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Call an MCP tool on a running wincua HTTP daemon and return its result payload."""
    session_id = _init_http_session(url, token, timeout=min(30.0, timeout))
    resp, _ = _http_post_jsonrpc(
        url,
        token,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
        session_id=session_id,
        timeout=timeout,
    )
    if "error" in resp:
        raise RuntimeError(f"tools/call error: {resp['error']}")
    return dict(resp.get("result", {}))
