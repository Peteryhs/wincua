"""Hardened OAuth 2.1 provider with persistent logins, high-entropy one-time pairing and lockout."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

logger = logging.getLogger("wincua.oauth")

DEFAULT_GOOGLE_REDIRECT_HOSTS = frozenset(
    {
        "vertexaisearch.cloud.google.com",
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "oauth-redirect-test.googleusercontent.com",
        "gemini.google.com",
        "accounts.google.com",
    }
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ACCESS_TOKEN_TTL_S = 3600
_REFRESH_TOKEN_TTL_S = 90 * 86400  # restarts on every refresh
_AUTH_CODE_TTL_S = 60
_PENDING_TTL_S = 180
_MAX_PENDING = 10

_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@dataclass
class _PendingAuth:
    client_id: str
    client_name: str
    params: AuthorizationParams
    csrf_token: str
    expires_at: float


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    return host.strip("[]").lower() in _LOOPBACK_HOSTS


def _render_pair_page(
    *,
    pending_id: str,
    csrf_token: str,
    client_name: str,
    redirect_uri: str,
    error_msg: str | None = None,
) -> str:
    safe_client = html.escape(client_name or "Unknown client", quote=True)
    safe_redirect = html.escape(redirect_uri, quote=True)
    safe_pid = html.escape(pending_id, quote=True)
    safe_csrf = html.escape(csrf_token, quote=True)
    err_html = (
        f'<p style="color:#b91c1c;font-weight:600">{html.escape(error_msg)}</p>'
        if error_msg
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize wincua</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh; margin: 0; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 24px; max-width: 440px; width: 92%; }}
  h1 {{ margin: 0 0 8px; font-size: 20px; }}
  p {{ margin: 8px 0; font-size: 14px; color: #cbd5e1; word-break: break-all; }}
  input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; margin: 12px 0; font-family: monospace; }}
  button {{ width: 100%; padding: 10px 14px; border-radius: 8px; border: 0; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; }}
  button:hover {{ background: #1d4ed8; }}
</style>
</head>
<body>
  <div class="card">
    <h1>Authorize wincua</h1>
    <p><strong>Client:</strong> {safe_client}</p>
    <p><strong>Redirect:</strong> {safe_redirect}</p>
    {err_html}
    <form method="post" action="/pair">
      <input type="hidden" name="id" value="{safe_pid}">
      <input type="hidden" name="csrf" value="{safe_csrf}">
      <label for="secret" style="font-size:13px;">One-time pairing secret from your wincua terminal:</label>
      <input id="secret" name="secret" type="password" autocomplete="off" required autofocus>
      <button type="submit">Approve access</button>
    </form>
  </div>
</body>
</html>"""


class HardenedOAuthProvider:
    """OAuth 2.1 AS provider with 256-bit pairing secret, TTL, and lockout."""

    def __init__(
        self,
        issuer_url: str,
        resource_server_url: str,
        *,
        pairing_secret: str | None = None,
        pair_ttl_s: float = 180.0,
        max_attempts: int = 5,
        max_paired_clients: int = 1,
        max_registrations: int = 5,
        extra_redirect_hosts: list[str] | None = None,
        static_cli_token: str | None = None,
        clients_path: Path | None = None,
    ) -> None:
        self.issuer_url = AnyHttpUrl(issuer_url.rstrip("/"))
        self.issuer_base = str(self.issuer_url).rstrip("/")
        self.resource_server_url = AnyHttpUrl(resource_server_url)
        self.resource_url_str = str(self.resource_server_url)
        self.pair_ttl_s = max(0.01, float(pair_ttl_s))
        self.max_attempts = max(1, int(max_attempts))
        self.max_paired_clients = max(1, int(max_paired_clients))
        self.max_registrations = max(1, int(max_registrations))
        self._static_cli_token = (static_cli_token or "").strip() or None

        self._allow_loopback = _is_loopback_host(self.issuer_url.host)
        allowed = set(DEFAULT_GOOGLE_REDIRECT_HOSTS)
        if self._allow_loopback:
            allowed.update(_LOOPBACK_HOSTS)
        if extra_redirect_hosts:
            allowed.update(h.strip().lower() for h in extra_redirect_hosts if h.strip())
        self.allowed_redirect_hosts = frozenset(allowed)

        self._lock = threading.Lock()
        self._pairing_secret: str | None = (
            pairing_secret.strip() if pairing_secret and pairing_secret.strip() else secrets.token_urlsafe(32)
        )
        self._pair_deadline = time.monotonic() + self.pair_ttl_s
        self._failed_attempts = 0
        self._locked = False
        self._pairing_closed = False
        self._paired_count = 0

        self._clients_path: Path | None = Path(clients_path) if clients_path is not None else None
        self._tokens_path = self._clients_path.with_name("oauth_tokens.json") if self._clients_path else None
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, _PendingAuth] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        # Tokens are only kept as SHA-256 digests, so neither memory nor disk holds a usable one.
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}
        self._access_to_refresh: dict[str, str] = {}
        with self._lock:
            self._load_clients_locked()
            self._load_tokens_locked()

    def _load_clients_locked(self) -> None:
        if self._clients_path is None or not self._clients_path.exists():
            return
        try:
            raw = json.loads(self._clients_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load persisted OAuth clients from %s: %s", self._clients_path, exc)
            return
        if not isinstance(raw, list):
            logger.warning("Ignoring malformed OAuth clients file %s (expected JSON list).", self._clients_path)
            return
        loaded = 0
        for item in raw:
            try:
                client = OAuthClientInformationFull.model_validate(item)
                if not client.client_id:
                    continue
                for uri in client.redirect_uris or []:
                    self._validate_redirect_uri(str(uri))
                self._clients[client.client_id] = client
                loaded += 1
            except Exception as exc:
                logger.warning("Skipping persisted OAuth client entry: %s", exc)
        if loaded:
            logger.info("Loaded %d persisted OAuth client(s) from %s.", loaded, self._clients_path)

    def _save_clients_locked(self) -> None:
        if self._clients_path is None:
            return
        self._write_json(self._clients_path, [c.model_dump(mode="json") for c in self._clients.values()])

    @staticmethod
    def _write_json(path: Path, payload: Any) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("Failed to save %s: %s", path, exc)

    def _load_tokens_locked(self) -> None:
        if self._tokens_path is None or not self._tokens_path.exists():
            return
        try:
            raw = json.loads(self._tokens_path.read_text(encoding="utf-8"))
            refresh = {k: RefreshToken.model_validate(v) for k, v in raw["refresh"].items()}
            access = {k: AccessToken.model_validate(v) for k, v in raw["access"].items()}
            links = {str(k): str(v) for k, v in raw["links"].items()}
        except Exception as exc:
            logger.warning("Ignoring unreadable saved logins in %s: %s", self._tokens_path, exc)
            return
        self._refresh_tokens = refresh
        self._access_tokens = {k: v for k, v in access.items() if links.get(k) in refresh}
        self._access_to_refresh = {k: links[k] for k in self._access_tokens}
        self._purge_expired_tokens_locked()
        if self._refresh_tokens:
            logger.info("Restored %d saved login(s).", len(self._refresh_tokens))

    def _save_tokens_locked(self) -> None:
        if self._tokens_path is None:
            return
        self._write_json(
            self._tokens_path,
            {
                "refresh": {k: v.model_dump(mode="json") for k, v in self._refresh_tokens.items()},
                "access": {k: v.model_dump(mode="json") for k, v in self._access_tokens.items()},
                "links": self._access_to_refresh,
            },
        )

    def _purge_expired_tokens_locked(self) -> None:
        now = int(time.time())
        for key in [k for k, v in self._refresh_tokens.items() if v.expires_at is not None and now >= v.expires_at]:
            self._revoke_locked(key)
        for key in [k for k, v in self._access_tokens.items() if v.expires_at is not None and now >= v.expires_at]:
            del self._access_tokens[key]
            self._access_to_refresh.pop(key, None)

    @property
    def has_login(self) -> bool:
        with self._lock:
            self._purge_expired_tokens_locked()
            return bool(self._refresh_tokens)

    def sign_out_all(self) -> int:
        """Revoke every login; clients have to pair again."""
        with self._lock:
            count = len(self._refresh_tokens)
            self._refresh_tokens.clear()
            self._access_tokens.clear()
            self._access_to_refresh.clear()
            self._auth_codes.clear()
            self._save_tokens_locked()
            logger.info("Signed out %d login(s).", count)
            return count

    def reopen_pairing(self, *, pair_ttl_s: float | None = None) -> str:
        """Unlock/reopen pairing with a fresh 256-bit secret without revoking active tokens."""
        ttl = self.pair_ttl_s if pair_ttl_s is None else max(0.01, float(pair_ttl_s))
        with self._lock:
            self._pairing_secret = secrets.token_urlsafe(32)
            self._pair_deadline = time.monotonic() + ttl
            self._failed_attempts = 0
            self._locked = False
            self._pairing_closed = False
            self._paired_count = 0
            # Keep already-open /pair tabs valid so users can grab a new secret without losing the page.
            for p in self._pending.values():
                p.expires_at = self._pair_deadline
            logger.info("Pairing window reopened for %.0fs (%d pending kept).", ttl, len(self._pending))
            return self._pairing_secret

    def status_summary(self) -> str:
        """Short human-readable status for the tray UI."""
        with self._lock:
            if self._locked:
                return "Locked"
            if self._pairing_open_locked():
                return "Pairing open"
            self._purge_expired_tokens_locked()
            if self._refresh_tokens:
                return "Paired"
            return "Window closed"

    @property
    def pairing_secret(self) -> str | None:
        return self._pairing_secret

    @property
    def is_locked(self) -> bool:
        return self._locked

    @property
    def is_pairing_open(self) -> bool:
        with self._lock:
            return self._pairing_open_locked()

    def _pairing_open_locked(self) -> bool:
        if self._locked or self._pairing_closed or self._pairing_secret is None:
            return False
        if time.monotonic() >= self._pair_deadline:
            self._pairing_closed = True
            self._pairing_secret = None
            self._pending.clear()
            return False
        return True

    def _validate_redirect_uri(self, uri: str) -> None:
        parsed = urlparse(uri)
        host = (parsed.hostname or "").strip("[]").lower()
        scheme = parsed.scheme.lower()
        if not host:
            raise ValueError(f"Missing host in redirect_uri: {uri!r}")
        if scheme == "http" and not (self._allow_loopback and host in _LOOPBACK_HOSTS):
            logger.warning("Rejected non-HTTPS redirect_uri: %s", uri)
            raise ValueError(f"redirect_uri must use HTTPS: {uri!r}")
        if scheme not in ("https", "http"):
            logger.warning("Rejected redirect_uri scheme: %s", uri)
            raise ValueError(f"Unsupported redirect_uri scheme: {uri!r}")
        if host not in self.allowed_redirect_hosts:
            logger.warning("Rejected non-allowlisted redirect_uri host=%s (%s)", host, uri)
            raise ValueError(
                f"redirect_uri host '{host}' is not allowlisted; pass --allow-redirect-host {host} if expected"
            )

    def _purge_expired_pending_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._pending.items() if now >= v.expires_at]
        for k in expired:
            del self._pending[k]

    def _revoke_locked(self, key: str) -> None:
        """Revoke a whole login, given the digest of any of its tokens."""
        refresh_key = self._access_to_refresh.get(key, key)
        self._refresh_tokens.pop(refresh_key, None)
        for access_key in [k for k, v in self._access_to_refresh.items() if v == refresh_key]:
            self._access_to_refresh.pop(access_key, None)
            self._access_tokens.pop(access_key, None)

    def _issue_tokens_locked(
        self, client_id: str, scopes: list[str], resource: str | None, *, refresh_token: str | None = None
    ) -> OAuthToken:
        """Issue an access token, with a new refresh token unless an existing one is being extended."""
        self._purge_expired_tokens_locked()
        now_i = int(time.time())
        at_str = secrets.token_urlsafe(32)
        rt_str = refresh_token or secrets.token_urlsafe(32)
        at_key, rt_key = _digest(at_str), _digest(rt_str)
        bound_resource = resource or self.resource_url_str
        self._access_tokens[at_key] = AccessToken(
            token="",
            client_id=client_id,
            scopes=scopes,
            expires_at=now_i + _ACCESS_TOKEN_TTL_S,
            resource=bound_resource,
        )
        existing = self._refresh_tokens.get(rt_key)
        self._refresh_tokens[rt_key] = RefreshToken(
            token="",
            client_id=client_id,
            scopes=existing.scopes if existing else scopes,
            expires_at=now_i + _REFRESH_TOKEN_TTL_S,
            resource=bound_resource,
        )
        self._access_to_refresh[at_key] = rt_key
        self._save_tokens_locked()
        return OAuthToken(
            access_token=at_str,
            token_type="Bearer",
            expires_in=_ACCESS_TOKEN_TTL_S,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=rt_str,
        )

    def _last_login_locked(self, client_id: str) -> int:
        return max((t.expires_at or 0 for t in self._refresh_tokens.values() if t.client_id == client_id), default=0)

    # --- OAuthAuthorizationServerProvider methods ---

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._lock:
            if not self._pairing_open_locked():
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="Pairing window is closed or locked",
                )
            if len(self._clients) >= self.max_registrations and client_info.client_id not in self._clients:
                # Unused registrations go first, so pairing again never drops a login still in use.
                oldest = min(self._clients, key=self._last_login_locked)
                del self._clients[oldest]
                for key in [k for k, v in self._refresh_tokens.items() if v.client_id == oldest]:
                    self._revoke_locked(key)
                self._save_tokens_locked()
                logger.info("Evicted OAuth client %s to stay within max_registrations=%d.", oldest, self.max_registrations)
            for uri in client_info.redirect_uris or []:
                try:
                    self._validate_redirect_uri(str(uri))
                except ValueError as exc:
                    raise RegistrationError(
                        error="invalid_redirect_uri",
                        error_description=str(exc),
                    ) from exc
            if not client_info.client_id:
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="client_id missing",
                )
            self._clients[client_info.client_id] = client_info
            self._save_clients_locked()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        try:
            self._validate_redirect_uri(str(params.redirect_uri))
        except ValueError as exc:
            raise AuthorizeError(error="invalid_request", error_description=str(exc)) from exc

        with self._lock:
            if not self._pairing_open_locked():
                logger.warning(
                    "Rejected /authorize: pairing window is closed or locked (choose New Pairing Secret in the tray, or restart wincua)."
                )
                raise AuthorizeError(
                    error="access_denied",
                    error_description="Pairing window is closed or locked",
                )
            self._purge_expired_pending_locked()
            if len(self._pending) >= _MAX_PENDING:
                raise AuthorizeError(
                    error="temporarily_unavailable",
                    error_description="Too many pending authorization requests",
                )
            pending_id = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(32)
            self._pending[pending_id] = _PendingAuth(
                client_id=client.client_id or "",
                client_name=client.client_name or client.client_id or "Unknown client",
                params=params,
                csrf_token=csrf,
                expires_at=time.monotonic() + _PENDING_TTL_S,
            )
            logger.info("Created pending /pair request for client=%s (%d pending).", client.client_id, len(self._pending))
        return f"{self.issuer_base}/pair?id={pending_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            ac = self._auth_codes.get(authorization_code)
            if ac is None or ac.client_id != client.client_id:
                return None
            if time.time() >= ac.expires_at:
                self._auth_codes.pop(authorization_code, None)
                return None
            return ac

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:
            stored = self._auth_codes.pop(authorization_code.code, None)
            if stored is None or stored.client_id != client.client_id:
                raise TokenError(error="invalid_grant", error_description="Invalid authorization code")
            if time.time() >= stored.expires_at:
                raise TokenError(error="invalid_grant", error_description="Authorization code expired")

            token = self._issue_tokens_locked(
                client_id=stored.client_id,
                scopes=stored.scopes,
                resource=stored.resource,
            )
            self._paired_count += 1
            if self._paired_count >= self.max_paired_clients:
                self._pairing_closed = True
                self._pairing_secret = None
                self._pending.clear()
                logger.info("OAuth pairing complete (%d client); pairing window closed.", self._paired_count)
            return token

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with self._lock:
            self._purge_expired_tokens_locked()
            rt = self._refresh_tokens.get(_digest(refresh_token))
            if rt is None or rt.client_id != client.client_id:
                logger.warning("Refresh rejected for client=%s: unknown, expired or revoked token.", client.client_id)
                return None
            return rt.model_copy(update={"token": refresh_token})

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        with self._lock:
            stored = self._refresh_tokens.get(_digest(refresh_token.token))
            if stored is None or stored.client_id != client.client_id:
                raise TokenError(error="invalid_grant", error_description="Invalid refresh token")
            # Google asks for the same refresh token back with a later expiry: with rotation, a lost reply
            # or two refreshes at once unlinks the account. Clients without a secret still rotate (OAuth 2.1).
            keep = bool(client.client_secret)
            if not keep:
                self._revoke_locked(_digest(refresh_token.token))
            logger.info("Refreshed login for client=%s.", client.client_id)
            return self._issue_tokens_locked(
                client_id=stored.client_id,
                scopes=scopes if scopes else stored.scopes,
                resource=stored.resource,
                refresh_token=refresh_token.token if keep else None,
            )

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self._static_cli_token and hmac.compare_digest(token, self._static_cli_token):
            return AccessToken(
                token=token,
                client_id="local-cli",
                scopes=[],
                resource=self.resource_url_str,
            )
        with self._lock:
            at = self._access_tokens.get(_digest(token))
            if at is None or (at.expires_at is not None and int(time.time()) >= at.expires_at):
                return None
            return at.model_copy(update={"token": token})

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            self._revoke_locked(_digest(token.token))
            self._save_tokens_locked()

    async def exchange_identity_assertion(
        self,
        client: OAuthClientInformationFull,
        params: Any,
    ) -> OAuthToken:
        raise TokenError(
            error="unsupported_grant_type",
            error_description="The JWT bearer grant is not supported by this authorization server",
        )

    # --- Pairing approval routes (/pair) ---

    async def handle_pair_get(self, request: Request) -> Response:
        pending_id = request.query_params.get("id", "")
        with self._lock:
            if self._locked:
                return Response("Pairing is locked.", status_code=423, headers=_SECURITY_HEADERS)
            if not self._pairing_open_locked():
                return Response("Pairing window is closed.", status_code=403, headers=_SECURITY_HEADERS)
            self._purge_expired_pending_locked()
            pending = self._pending.get(pending_id)
            if pending is None:
                logger.warning("GET /pair rejected: missing or expired pending request.")
                return Response(
                    "Invalid or expired pairing request. Close this tab and click Next/Reconnect in Gemini to start a fresh pairing page.",
                    status_code=400,
                    headers=_SECURITY_HEADERS,
                )
            page = _render_pair_page(
                pending_id=pending_id,
                csrf_token=pending.csrf_token,
                client_name=pending.client_name,
                redirect_uri=str(pending.params.redirect_uri),
            )
        return HTMLResponse(page, status_code=200, headers=_SECURITY_HEADERS)

    async def handle_pair_post(self, request: Request) -> Response:
        form = await request.form()
        pending_id = str(form.get("id", ""))
        csrf = str(form.get("csrf", ""))
        submitted = str(form.get("secret", "")).strip()

        with self._lock:
            if self._locked:
                return Response(
                    "Pairing is permanently locked after too many failed attempts. Restart wincua to generate a new secret.",
                    status_code=423,
                    headers=_SECURITY_HEADERS,
                )
            if not self._pairing_open_locked():
                return Response("Pairing window is closed.", status_code=403, headers=_SECURITY_HEADERS)
            self._purge_expired_pending_locked()
            pending = self._pending.get(pending_id)
            if pending is None:
                logger.warning("POST /pair rejected: missing or expired pending request.")
                return Response(
                    "Invalid or expired pairing request. Close this tab and click Next/Reconnect in Gemini to start a fresh pairing page.",
                    status_code=400,
                    headers=_SECURITY_HEADERS,
                )
            if not hmac.compare_digest(csrf, pending.csrf_token):
                logger.warning("POST /pair rejected: invalid CSRF token.")
                return Response("Invalid CSRF token.", status_code=403, headers=_SECURITY_HEADERS)

            expected = self._pairing_secret or ""
            if not expected or not hmac.compare_digest(submitted, expected):
                self._failed_attempts += 1
                remaining = max(0, self.max_attempts - self._failed_attempts)
                logger.warning("POST /pair rejected: bad secret (%d attempt(s) remaining).", remaining)
                if self._failed_attempts >= self.max_attempts:
                    self._locked = True
                    self._pairing_secret = None
                    self._pending.clear()
                    logger.warning(
                        "Pairing LOCKED permanently after %d failed attempts.",
                        self._failed_attempts,
                    )
                    return Response(
                        "Pairing is permanently locked after too many failed attempts. Restart wincua to generate a new secret.",
                        status_code=423,
                        headers=_SECURITY_HEADERS,
                    )
                page = _render_pair_page(
                    pending_id=pending_id,
                    csrf_token=pending.csrf_token,
                    client_name=pending.client_name,
                    redirect_uri=str(pending.params.redirect_uri),
                    error_msg=f"Invalid pairing secret ({remaining} attempt(s) remaining).",
                )
                return HTMLResponse(page, status_code=403, headers=_SECURITY_HEADERS)

            # Secret verified: issue single-use authorization code
            self._pending.pop(pending_id, None)
            logger.info("POST /pair approved for client=%s; redirecting with auth code.", pending.client_id)
            code = secrets.token_urlsafe(32)
            self._auth_codes[code] = AuthorizationCode(
                code=code,
                scopes=list(pending.params.scopes or []),
                expires_at=time.time() + _AUTH_CODE_TTL_S,
                client_id=pending.client_id,
                code_challenge=pending.params.code_challenge,
                redirect_uri=pending.params.redirect_uri,
                redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
                resource=pending.params.resource or self.resource_url_str,
            )
            redirect_url = construct_redirect_uri(
                str(pending.params.redirect_uri),
                code=code,
                state=pending.params.state,
            )

        return RedirectResponse(redirect_url, status_code=303, headers=_SECURITY_HEADERS)
