"""The board's HTTP app (FastAPI behind configurable multi-mode auth) and flotilla serve."""

import asyncio
import hmac
import html
import logging
import os
import re
import secrets
import signal
import socket
import sys
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx2
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from flotilla import R
from flotilla.api import router
from flotilla.api.watches import HOOK_PATH
from flotilla.infra.host import serve_pid_path, unlink_pid_file, write_pid_file
from flotilla.infra.timing import seconds
from flotilla.log import LogConflict, import_jsonl
from flotilla.safety.auth import (
    OIDC_TX_COOKIE,
    PUBLIC_PWA_PATHS,
    SESSION_COOKIE,
    AuthConfig,
    AuthConfigError,
    OIDCAuthError,
    OIDCClient,
    OIDCProviderUnavailable,
    _matches,
    auth_config_from_env,
    build_authorize_url,
    check_allowlists,
    check_basic,
    check_password,
    is_public_auth_path,
    is_trusted_peer,
    load_or_create_cookie_secret,
    parse_trusted_proxies,
    passwd_fingerprint,
    pkce_challenge,
    sanitize_next,
    sign_cookie,
    validate_cookie_secret,
    verify_cookie,
)
from flotilla.server import Config, make_state

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
ASSET_CACHE = "private, max-age=31536000, immutable"
GZIP_MINIMUM = 1024
NO_STORE = {"Cache-Control": "no-store"}
# How long a request with wrong credentials waits for its 401.
LOGIN_WAIT_SECONDS = seconds("FLOTILLA_LOGIN_WAIT_SECONDS", 1)


class TrustedProxyMiddleware:
    """Capture the direct TCP peer IP before delegating to uvicorn's ProxyHeadersMiddleware."""

    def __init__(self, app: ASGIApp, trusted_hosts: str) -> None:
        self.app = app
        self._proxy_headers = ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            scope.setdefault("state", {})["direct_peer_host"] = (
                client[0] if client else None
            )
        await self._proxy_headers(scope, receive, send)


def access_logger(path: Path) -> logging.Logger:
    """Return the logger of state/access.log: one line per request, rotated at 5 MB with 3 old files kept."""
    logger = logging.getLogger("flotilla.access")
    target = str(path.resolve())
    rotating = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
    if any(h.baseFilename == target for h in rotating):
        return logger
    for handler in rotating:
        logger.removeHandler(handler)
        handler.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(target, maxBytes=5 * 2**20, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _watch_hook(request: Request) -> bool:
    """Identify the bearer-authenticated route exempt from both browser checks."""
    return (
        request.method == "POST" and HOOK_PATH.fullmatch(request.url.path) is not None
    )


async def require_same_origin(request: Request) -> None:
    """Reject unsafe /api requests whose Origin does not match the request Host and scheme."""
    if _watch_hook(request):
        return
    if request.method not in SAFE_METHODS and not _matches_origin(request):
        raise HTTPException(403, "cross-origin request")


def _auth_page(title: str, content: str, *, login: bool) -> str:
    """Share the two standalone pages' layout, theme and stylesheet."""

    def rule(selector, declarations, indent=""):
        body = declarations.replace("; ", ";\n" + indent + "  ")
        return f"{indent}{selector} {{\n{indent}  {body};\n{indent}}}\n"

    light = (
        "color-scheme: light dark; --bg: #f6f7f9; --card: #ffffff; --border: #d8dee6; "
        "--text: #111827; --muted: #4b5563; --accent: #2563eb"
    )
    dark = "--bg: #0f1117; --card: #161b22; --border: #30363d; --text: #e6edf3; --muted: #8b949e; --accent: #3b82f6"
    if login:
        light += "; --accent-hover: #1d4ed8; --input-bg: #ffffff; --err-bg: #fef2f2; --err-border: #fecaca; --err-text: #991b1b"
        dark += "; --accent-hover: #2563eb; --input-bg: #0d1117; --err-bg: #2d1417; --err-border: #7f1d1d; --err-text: #fca5a5"
    css = (
        rule(":root", light)
        + "@media (prefers-color-scheme: dark) {\n"
        + rule(":root", dark, "  ")
    )
    css += "}\n"
    if login:
        css += "* { box-sizing: border-box; }\n"
    css += rule(
        "body",
        "margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 1.5rem; "
        'font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; '
        "background: var(--bg); color: var(--text)",
    )
    css += rule(
        "main",
        "width: 100%; max-width: 22rem; background: var(--card); border: 1px solid var(--border); "
        "border-radius: 12px; padding: 1.75rem; "
        + (
            "box-shadow: 0 8px 24px rgba(0, 0, 0, 0.08)"
            if login
            else "text-align: center"
        ),
    )
    if login:
        css += rule("h1", "margin: 0 0 0.35rem; font-size: 1.25rem; font-weight: 600")
        css += rule(
            "p.sub", "margin: 0 0 1.25rem; font-size: 0.875rem; color: var(--muted)"
        )
        css += rule(
            "label",
            "display: block; font-size: 0.875rem; font-weight: 500; margin-bottom: 0.35rem",
        )
        css += rule(
            'input[type="text"], input[type="password"]',
            "width: 100%; padding: 0.6rem 0.75rem; margin-bottom: 1rem; font-size: 0.95rem; "
            "color: var(--text); background: var(--input-bg); border: 1px solid var(--border); border-radius: 8px",
        )
        css += rule(
            "button",
            "width: 100%; padding: 0.65rem 1rem; font-size: 0.95rem; font-weight: 600; "
            "color: #ffffff; background: var(--accent); border: none; border-radius: 8px; cursor: pointer",
        )
        css += "button:hover { background: var(--accent-hover); }\n"
        css += rule(
            ".error",
            "margin: 0 0 1rem; padding: 0.6rem 0.75rem; font-size: 0.875rem; color: var(--err-text); "
            "background: var(--err-bg); border: 1px solid var(--err-border); border-radius: 8px",
        )
    else:
        css += "h1 { margin: 0 0 0.5rem; font-size: 1.25rem; }\n"
        css += "p { margin: 0 0 1.25rem; font-size: 0.9rem; color: var(--muted); }\n"
        css += rule(
            "a",
            "display: inline-block; padding: 0.6rem 1.1rem; color: #ffffff; background: var(--accent); "
            "border-radius: 8px; text-decoration: none; font-weight: 600",
        )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Flotilla</title>
<style>
{css}</style>
</head>
<body>
<main>
{content}</main>
</body>
</html>
"""


def _render_login_html(
    next_path: str, *, username: str = "flotilla", error: str | None = None
) -> str:
    error_block = (
        f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    )
    return _auth_page(
        "Sign in",
        f"""  <h1>Flotilla</h1>
  <p class="sub">Sign in to continue</p>
  {error_block}
  <form method="post" action="/auth/login">
    <input type="hidden" name="next" value="{html.escape(next_path)}">
    <label for="username">Username</label>
    <input id="username" name="username" type="text" value="{html.escape(username)}" autocomplete="username" required>
    <label for="password">Password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    <button type="submit">Sign in</button>
  </form>
""",
        login=True,
    )


def _render_logged_out_html() -> str:
    return _auth_page(
        "Signed out",
        """  <h1>Signed out</h1>
  <p>You have been signed out of Flotilla.</p>
  <a href="/auth/login">Sign in again</a>
""",
        login=False,
    )


def _public_pwa_file(dist: Path, path: str) -> Path | None:
    """Return the resolved top-level PWA metadata/icon file under dist, or None."""
    if path not in PUBLIC_PWA_PATHS:
        return None
    root = dist.resolve()
    target = root / path.lstrip("/")
    file = target.resolve()
    return file if file == target and file.is_file() else None


def _detail(message: str, status: int = 401) -> JSONResponse:
    return JSONResponse({"detail": message}, status, headers=NO_STORE)


def _fetch(request: Request, field: str) -> str:
    return request.headers.get("sec-fetch-" + field, "").strip().lower()


def _document(request: Request) -> bool:
    return (
        _fetch(request, "mode") == "navigate" and _fetch(request, "dest") == "document"
    )


def _content_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _unauthorized(request: Request, mode: str) -> Response:
    """Challenge Basic clients, redirect browser navigations and give API clients a login URL."""
    challenge = {"WWW-Authenticate": 'Basic realm="flotilla"'}
    if mode == "basic":
        return PlainTextResponse("unauthorized", 401, headers={**challenge, **NO_STORE})
    if mode == "proxy":
        return _detail("Authentication required")

    path = request.url.path
    page = request.method in ("GET", "HEAD") and not (
        path in ("/api", "/assets", "/auth")
        or path.startswith(("/api/", "/assets/", "/auth/"))
    )
    target = (
        sanitize_next(f"{path}?{request.url.query}" if request.url.query else path)
        if page
        else "/"
    )
    login_url = f"/auth/login?next={quote(target, safe='')}"
    accept = request.headers.get("accept", "").lower()
    fetch_mode = _fetch(request, "mode")
    if (
        page
        and "authorization" not in request.headers
        and (_document(request) or (not fetch_mode and "text/html" in accept))
    ):
        return RedirectResponse(
            login_url,
            307,
            headers={**NO_STORE, "Vary": "Accept, Sec-Fetch-Mode, Sec-Fetch-Dest"},
        )
    headers = dict(NO_STORE)
    if (
        mode == "local"
        and not fetch_mode
        and not any(
            token in accept
            for token in ("text/html", "application/json", "text/event-stream")
        )
    ):
        headers.update(challenge)
    return JSONResponse(
        {"detail": "Authentication required", "login_url": login_url},
        401,
        headers=headers,
    )


def _wants_html_redirect(request: Request) -> bool:
    if _content_type(request) in (
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    ):
        return True
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept and "application/json" not in accept


def _check_fetch_metadata(request: Request) -> JSONResponse | None:
    site = _fetch(request, "site")
    if (
        site == "cross-site"
        and request.method in ("GET", "HEAD")
        and _document(request)
    ):
        return None
    if site == "cross-site" or (
        site == "same-site" and request.method not in SAFE_METHODS
    ):
        return _detail("Cross-origin requests are not allowed", 403)
    return None


def _matches_origin(request: Request) -> bool:
    return same_origin(
        request.headers.get("origin"),
        request.headers.get("host"),
        scheme=request.url.scheme,
    )


def _check_csrf(request: Request, *, login: bool = False) -> JSONResponse | None:
    """Only login allows a missing Origin. Both reject same-site and cross-site requests."""
    if _fetch(request, "site") in ("cross-site", "same-site"):
        return _detail("cross-origin request", 403)
    if not (login and "origin" not in request.headers) and not _matches_origin(request):
        return _detail("cross-origin request", 403)
    return None


def create_app(
    passwd: Path | None,
    dist: Path,
    *,
    auth: AuthConfig | None = None,
    log_dir: Path | None = None,
    forwarded_allow_ips: str | None = None,
    http_client: httpx2.AsyncClient | None = None,
) -> FastAPI:
    """Return the app: /auth/*, the API under /api, and the built frontend, behind configured auth."""
    auth = auth or AuthConfig(
        mode="local",
        passwd=passwd,
        state_dir=passwd.parent if passwd else log_dir,
        forwarded_allow_ips=forwarded_allow_ips,
    )
    passwd_path = auth.passwd or passwd
    state_dir = auth.state_dir or (passwd_path.parent if passwd_path else log_dir)
    if forwarded_allow_ips is None:
        forwarded_allow_ips = auth.forwarded_allow_ips
    effective_forwarded = (forwarded_allow_ips or "").strip()
    trusted_proxies = None
    if auth.mode == "proxy" or effective_forwarded:
        trusted_proxies = parse_trusted_proxies(effective_forwarded)

    cookie_mode = auth.mode in ("local", "oidc")
    proxy_logout = auth.mode == "proxy" and bool(auth.proxy_logout_url)
    cookie_secret = None
    if auth.mode == "oidc":
        for field in ("metadata_url", "client_id", "cookie_secret"):
            if not getattr(auth, field):
                raise AuthConfigError(f"{field} is required in oidc mode")
    if cookie_mode:
        if auth.cookie_secret is not None:
            cookie_secret = validate_cookie_secret(auth.cookie_secret)
        elif state_dir is not None:
            cookie_secret = load_or_create_cookie_secret(state_dir)
        else:
            cookie_secret = secrets.token_hex(32)

    def session(payload, now):
        """Stamp both fresh and renewed sessions with the configured lifetime."""
        return {**payload, "iat": now, "exp": now + auth.expires_sec}

    def cookie_secure(request: Request) -> bool:
        if auth.https_only is not None:
            return auth.https_only
        if auth.public_url and auth.public_url.lower().startswith("https://"):
            return True
        return request.url.scheme == "https"

    def write_cookie(
        response: Response, request: Request, payload: dict | None = None, *, tx=False
    ) -> Response:
        """Sign a session or OIDC transaction, or expire it with the same path and flags."""
        assert cookie_secret is not None
        lifetime = 600 if tx else auth.expires_sec
        response.set_cookie(
            OIDC_TX_COOKIE if tx else SESSION_COOKIE,
            sign_cookie(payload, cookie_secret) if payload is not None else "",
            max_age=lifetime if payload is not None else 0,
            path="/auth" if tx else "/",
            httponly=True,
            samesite="lax",
            secure=cookie_secure(request),
        )
        return response

    def auth_response(url, *, as_json, **body):
        """Return a non-cacheable JSON result or a browser redirect after POST."""
        if as_json:
            return JSONResponse(body, headers=NO_STORE)
        return RedirectResponse(url, 303, headers=NO_STORE)

    def missing_password():
        return PlainTextResponse("set a password with flotilla passwd", 503)

    def read_passwd() -> str | None:
        if passwd_path is None:
            return None
        try:
            return passwd_path.read_text()
        except FileNotFoundError:
            return None

    def authenticated(user, via, *, email=None, groups=None, renewed=None):
        """Return the public account fields and any authorized cookie renewal."""
        identity = {"user": user, "email": email, "groups": groups or [], "via": via}
        return "ok", identity, renewed

    async def resolve_identity(
        request: Request,
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        """Resolve credentials in precedence order and renew only authorized cookies."""
        missing = ("unauthenticated", None, None)
        forbidden = ("forbidden", None, None)
        if auth.mode == "proxy":
            assert trusted_proxies is not None
            peer = request.scope.get("state", {}).get("direct_peer_host")
            if not is_trusted_peer(peer, trusted_proxies):
                return missing
            user = request.headers.get(auth.proxy_user_header, "").strip()
            if not user:
                return missing
            raw = (
                request.headers.get(auth.proxy_groups_header, "")
                if auth.proxy_groups_header
                else ""
            )
            groups = [g.strip() for g in re.split(r"[|,]", raw) if g.strip()]
            if not check_allowlists(
                auth, username=user, email=user if "@" in user else None, groups=groups
            ):
                return forbidden
            return authenticated(user, "proxy", groups=groups)

        if auth.mode in ("basic", "local"):
            stored = read_passwd()
            if stored is None:
                return "missing_passwd", None, None
            header = request.headers.get("authorization")
            if header is not None:
                if await asyncio.to_thread(check_basic, header, stored):
                    return authenticated("flotilla", "basic")
                await asyncio.sleep(LOGIN_WAIT_SECONDS)
                return missing
            if auth.mode == "basic":
                return missing

        assert cookie_secret is not None
        payload = verify_cookie(request.cookies.get(SESSION_COOKIE), cookie_secret)
        if payload is None or payload.get("mode") != auth.mode:
            return missing
        if auth.mode == "local":
            pw = payload.get("pw")
            if not isinstance(pw, str) or not hmac.compare_digest(
                pw, passwd_fingerprint(stored)
            ):
                return missing
            user, email, groups = str(payload.get("user") or "flotilla"), None, []
        else:
            groups = [
                g
                for g in (payload.get("groups") or ())
                if isinstance(g, str) and g.strip()
            ]
            email = payload.get("email")
            if not check_allowlists(
                auth,
                username=payload.get("username") or payload.get("user"),
                email=email,
                sub=payload.get("sub"),
                groups=groups,
            ):
                return forbidden
            user = str(payload.get("user") or payload.get("sub") or "")
        now = time.time()
        renewed = None
        if payload["exp"] - now < 0.7 * auth.expires_sec:
            renewed = session(payload, now)
        return authenticated(
            user, "cookie", email=email, groups=groups, renewed=renewed
        )

    app = FastAPI(lifespan=R.lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.auth = auth

    # Compress before call_next wraps even small responses in a streaming body.
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM, compresslevel=1)

    # Authentication, Fetch Metadata CSRF check, sliding cookie renewal.
    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if is_public_auth_path(path, auth.mode) and (
            path != "/auth/logout" or cookie_mode or proxy_logout
        ):
            return await call_next(request)
        if (
            request.method in ("GET", "HEAD")
            and _public_pwa_file(dist, path) is not None
        ):
            return await call_next(request)
        if _watch_hook(request):
            if auth.mode in ("local", "basic") and read_passwd() is None:
                return missing_password()
            return await call_next(request)

        status, identity, renewed = await resolve_identity(request)
        if status == "missing_passwd":
            return missing_password()
        if status == "forbidden":
            return _detail("Forbidden", 403)
        if status != "ok" or identity is None:
            return _unauthorized(request, auth.mode)

        csrf_error = _check_fetch_metadata(request)
        if csrf_error is not None:
            return csrf_error

        response = await call_next(request)
        if renewed is not None:
            write_cookie(response, request, renewed)
        return response

    # Access logging (outside auth middleware so 401/403/503 and /auth/* are logged).
    access_dir = log_dir or (passwd_path.parent if passwd_path is not None else dist)
    access = access_logger(access_dir / "access.log")

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        """Write one line per request to state/access.log, except API GETs that succeed within a second (the polls)."""
        start = time.monotonic()
        status = 500
        inspecting = request.url.path.rstrip("/").endswith("/inspector")
        try:
            response = await call_next(request)
            status = response.status_code
            if inspecting:
                response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            ms = (time.monotonic() - start) * 1000
            path = request.url.path
            if not inspecting and not (
                request.method == "GET"
                and path.startswith("/api/")
                and status in (200, 304)
                and ms < 1000
            ):
                hide_query = (
                    path == "/api/secret-requests"
                    or path.startswith("/api/secret-requests/")
                    or HOOK_PATH.fullmatch(path.rstrip("/")) is not None
                )
                query = (
                    f"?{request.url.query}"
                    if not hide_query and request.url.query
                    else ""
                )
                agent = (request.headers.get("user-agent") or "-").split(" ")[0]
                client = request.client.host if request.client else "-"
                access.info(
                    f"{client} {request.method} {path}{query} {status} {ms:.0f}ms {agent}"
                )

    # Outermost (when forwarded_allow_ips is configured): TrustedProxyMiddleware.
    if effective_forwarded:
        app.add_middleware(TrustedProxyMiddleware, trusted_hosts=effective_forwarded)

    # ---- /auth/* routes ----

    @app.get("/auth/me", include_in_schema=False)
    async def auth_me(request: Request) -> JSONResponse:
        status, identity, renewed = await resolve_identity(request)
        account = identity or {"user": None, "email": None, "groups": []}
        logout = auth.proxy_logout_url if identity and auth.mode == "proxy" else None
        if account.pop("via", None) == "cookie":
            logout = "/auth/logout"
        body = {
            "authenticated": status == "ok",
            "mode": auth.mode,
            **account,
            "login_url": "/auth/login" if cookie_mode else None,
            "logout_url": logout,
        }
        resp = JSONResponse(body, headers=NO_STORE)
        if renewed is not None:
            write_cookie(resp, request, renewed)
        return resp

    if auth.mode == "local":

        @app.get("/auth/login", include_in_schema=False)
        async def local_login_get(request: Request) -> Response:
            if read_passwd() is None:
                return missing_password()
            next_path = sanitize_next(request.query_params.get("next"))
            return HTMLResponse(_render_login_html(next_path), headers=NO_STORE)

        @app.post("/auth/login", include_in_schema=False)
        async def local_login_post(request: Request) -> Response:
            stored = read_passwd()
            if stored is None:
                return missing_password()
            csrf_error = _check_csrf(request, login=True)
            if csrf_error is not None:
                return csrf_error
            ct = _content_type(request)
            is_json = ct == "application/json"
            if is_json:
                try:
                    data = await request.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    return _detail("Invalid JSON body", 400)
            elif ct == "multipart/form-data":
                data = await request.form()
            else:
                body = (await request.body()).decode("utf-8", errors="replace")
                data = {
                    k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()
                }
            username = str(data.get("username") or "")
            password = str(data.get("password") or "")
            next_path = sanitize_next(data.get("next"))
            ok = await asyncio.to_thread(check_password, username, password, stored)
            if not ok:
                await asyncio.sleep(LOGIN_WAIT_SECONDS)
                error = "Invalid username or password"
                if is_json:
                    return _detail(error)
                page = _render_login_html(
                    next_path, username=username or "flotilla", error=error
                )
                return HTMLResponse(page, 401, headers=NO_STORE)

            payload = session(
                {"mode": "local", "user": "flotilla", "pw": passwd_fingerprint(stored)},
                time.time(),
            )
            resp = auth_response(
                next_path,
                as_json=is_json,
                authenticated=True,
                user="flotilla",
                next=next_path,
            )
            return write_cookie(resp, request, payload)

    if auth.mode == "oidc":
        oidc_client = OIDCClient(auth, http_client=http_client)
        assert cookie_secret is not None

        @app.get(
            "/auth/authentik", name="oidc_authentik_alias", include_in_schema=False
        )
        @app.get("/auth/oidc", name="oidc_login_alias", include_in_schema=False)
        @app.get("/auth/login", include_in_schema=False)
        async def oidc_login(request: Request) -> Response:
            """Start the same OIDC transaction on all three login paths."""
            try:
                metadata = await oidc_client.get_metadata()
            except OIDCProviderUnavailable:
                return _detail("Identity provider unavailable", 503)
            next_path = sanitize_next(request.query_params.get("next"))
            state = secrets.token_urlsafe(32)
            nonce = secrets.token_urlsafe(32)
            code_verifier = secrets.token_urlsafe(64)
            if auth.public_url:
                redirect_uri = f"{auth.public_url.rstrip('/')}/auth/callback"
            else:
                host = request.headers.get("host") or request.url.netloc
                redirect_uri = f"{request.url.scheme}://{host}/auth/callback"
            tx_payload = {
                "state": state,
                "nonce": nonce,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
                "next": next_path,
                "exp": time.time() + 600,
            }
            assert auth.client_id is not None
            auth_url = build_authorize_url(
                metadata["authorization_endpoint"],
                {
                    "response_type": "code",
                    "client_id": auth.client_id,
                    "redirect_uri": redirect_uri,
                    "scope": auth.scopes,
                    "state": state,
                    "nonce": nonce,
                    "code_challenge": pkce_challenge(code_verifier),
                    "code_challenge_method": "S256",
                },
            )
            resp = RedirectResponse(auth_url, status_code=307, headers=NO_STORE)
            return write_cookie(resp, request, tx_payload, tx=True)

        @app.get("/auth/callback", include_in_schema=False)
        async def oidc_callback(request: Request) -> Response:
            def failure(message: str, status: int = 401) -> Response:
                return write_cookie(_detail(message, status), request, tx=True)

            idp_error = request.query_params.get("error")
            if idp_error:
                return failure(f"OIDC authentication error: {idp_error}")

            tx = verify_cookie(request.cookies.get(OIDC_TX_COOKIE), cookie_secret)
            if tx is None:
                return failure("Invalid or expired login transaction")

            code = request.query_params.get("code")
            state = request.query_params.get("state")
            if not code or not state or not _matches(tx.get("state"), state):
                return failure("Invalid OIDC state")

            try:
                metadata = await oidc_client.get_metadata()
                tokens = await oidc_client.exchange_code(
                    metadata,
                    code=code,
                    redirect_uri=str(tx["redirect_uri"]),
                    code_verifier=str(tx["code_verifier"]),
                )
                claims = await oidc_client.verify_id_token(
                    tokens["id_token"], metadata, expected_nonce=str(tx["nonce"])
                )
                id_sub = str(claims["sub"])
                access_token = tokens.get("access_token")
                userinfo: dict[str, Any] | None = None
                if isinstance(access_token, str) and access_token:
                    userinfo = await oidc_client.fetch_userinfo(
                        metadata,
                        access_token=access_token,
                        expected_sub=id_sub,
                        required_for_groups=bool(
                            auth.allowed_groups and claims.get("groups") is None
                        ),
                    )
            except OIDCProviderUnavailable:
                return failure("Identity provider unavailable", 503)
            except OIDCAuthError as exc:
                return failure(str(exc))

            def claim_str(key: str) -> str | None:
                for src in (userinfo or {}, claims):
                    val = src.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                return None

            groups = (
                item.strip()
                for src in (claims, userinfo)
                if src is not None and isinstance(src.get("groups"), list)
                for item in src["groups"]
                if isinstance(item, str) and item.strip()
            )
            merged_groups = list(dict.fromkeys(groups))

            username = claim_str("preferred_username")
            email = claim_str("email")
            account = {
                "username": username,
                "email": email,
                "sub": id_sub,
                "groups": merged_groups,
            }
            if not check_allowlists(auth, **account):
                return failure("Forbidden", 403)

            account.update(
                mode="oidc", user=username or email or claim_str("name") or id_sub
            )
            payload = session(account, time.time())
            resp = RedirectResponse(
                sanitize_next(tx.get("next")), 307, headers=NO_STORE
            )
            write_cookie(resp, request, payload)
            return write_cookie(resp, request, tx=True)

    if cookie_mode:

        @app.get("/auth/logged-out", include_in_schema=False)
        async def auth_logged_out() -> HTMLResponse:
            return HTMLResponse(_render_logged_out_html(), headers=NO_STORE)

    if cookie_mode or proxy_logout:

        @app.post("/auth/logout", include_in_schema=False)
        async def auth_logout(request: Request) -> Response:
            csrf_error = _check_csrf(request)
            if csrf_error is not None:
                return csrf_error
            if auth.mode == "local":
                redirect_url = "/auth/login"
            elif auth.mode == "oidc":
                redirect_url = "/auth/logged-out"
                try:
                    metadata = await oidc_client.get_metadata()
                    end_session = metadata.get("end_session_endpoint")
                    if isinstance(end_session, str) and end_session.strip():
                        parsed = urlsplit(end_session.strip())
                        if parsed.scheme in ("http", "https") and parsed.netloc:
                            redirect_url = end_session.strip()
                except OIDCProviderUnavailable:
                    pass
            else:
                assert auth.proxy_logout_url is not None
                redirect_url = auth.proxy_logout_url

            resp = auth_response(
                redirect_url,
                as_json=not _wants_html_redirect(request),
                ok=True,
                redirect_url=redirect_url,
            )
            if cookie_mode:
                write_cookie(resp, request)
            if auth.mode == "oidc":
                write_cookie(resp, request, tx=True)
            return resp

        @app.api_route(
            "/auth/logout",
            methods=["GET", "HEAD", "PUT", "PATCH", "DELETE"],
            include_in_schema=False,
        )
        async def auth_logout_method_not_allowed() -> PlainTextResponse:
            return PlainTextResponse(
                "Method Not Allowed", 405, headers={"Allow": "POST", **NO_STORE}
            )

    @app.api_route(
        "/auth/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
        include_in_schema=False,
    )
    async def auth_not_found(rest: str) -> Response:
        raise HTTPException(404)

    app.include_router(
        router, prefix="/api", dependencies=[Depends(require_same_origin)]
    )

    api_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

    @app.api_route("/api", methods=api_methods, include_in_schema=False)
    @app.api_route("/api/{path:path}", methods=api_methods, include_in_schema=False)
    async def api_not_found(path: str = "") -> None:
        """Return 404 for unknown /api paths on any HTTP method."""
        raise HTTPException(404)

    assets = dist / "assets"

    for pwa_path in sorted(PUBLIC_PWA_PATHS):

        @app.api_route(pwa_path, methods=["GET", "HEAD"], include_in_schema=False)
        async def _serve_pwa_asset(request: Request) -> FileResponse:
            """Serve an existing top-level PWA manifest or icon file without SPA fallback."""
            file = _public_pwa_file(dist, request.url.path)
            if file is None:
                raise HTTPException(404)
            return FileResponse(file, headers={"Cache-Control": "no-cache"})

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend(path: str) -> FileResponse:
        """Serve a built asset, a file at the top of dist (favicon.svg), or index.html for any other path outside /api, /auth, and /assets."""
        root = path.partition("/")[0]
        if root in ("api", "auth"):
            raise HTTPException(404)
        file = (dist / path).resolve()
        if root == "assets":
            if not file.is_relative_to(assets) or not file.is_file():
                raise HTTPException(404)
            return FileResponse(file, headers={"Cache-Control": ASSET_CACHE})
        if file.parent != dist or not file.is_file():
            file = dist / "index.html"
        return FileResponse(file, headers={"Cache-Control": "no-cache"})

    return app


def same_origin(
    origin: str | None, host: str | None, scheme: str | None = None
) -> bool:
    """Return whether the Origin header names the same scheme (when given), host and port as Host."""
    if not origin or not host:
        return False
    try:
        source = urlsplit(origin)
        target = urlsplit(f"//{host}")
        if scheme is not None and source.scheme != scheme:
            return False
        default = {"http": 80, "https": 443}.get(source.scheme)
        return (
            default is not None
            and source.hostname is not None
            and not source.path
            and not source.query
            and not source.fragment
            and source.username is None
            and source.password is None
            and (source.hostname, source.port or default)
            == (target.hostname, target.port or default)
        )
    except ValueError:
        return False


class Uvicorn(uvicorn.Server):
    """Uvicorn that stops on SIGTERM or SIGINT and returns, instead of raising the signal again afterwards."""

    @contextmanager
    def capture_signals(self):
        """Stop the server on SIGTERM and SIGINT."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.handle_exit, sig, None)
        yield


async def serve(config: Config) -> int:
    """Run flotilla serve until SIGTERM or SIGINT: the HTTP app, the unix socket and the poller in one loop.

    Validates auth configuration before binding the HTTP port or opening the unix socket.
    """
    try:
        auth = auth_config_from_env(
            passwd=config.state / "passwd",
            state_dir=config.state,
            public_url=config.public_url,
            forwarded_allow_ips=config.forwarded_allow_ips,
        )
    except AuthConfigError as error:
        print(f"invalid auth configuration: {error}", file=sys.stderr)
        return 1

    index = config.frontend_dist / "index.html"
    if not index.is_file():
        print(
            f"frontend build missing: {index}; run npm run build in frontend/",
            file=sys.stderr,
        )
        return 1
    socket_path = config.state / "flotilla.sock"
    try:
        _, writer = await asyncio.open_unix_connection(socket_path)
        writer.close()
        print("refused: flotilla serve already runs", file=sys.stderr)
        return 2
    except (FileNotFoundError, ConnectionRefusedError):
        socket_path.unlink(missing_ok=True)
    try:
        import_jsonl(make_state(config) / "events.jsonl", config.db)
    except LogConflict:
        print(
            "refused: both state/events.jsonl and state/flotilla.db have events; move one away",
            file=sys.stderr,
        )
        return 2
    try:
        http = socket.create_server(
            (config.bind, config.port),
            family=socket.AF_INET6 if ":" in config.bind else socket.AF_INET,
        )
    except OSError as error:
        print(
            f"refused: cannot listen on {config.bind}:{config.port}: {error}",
            file=sys.stderr,
        )
        return 1
    pid_path = serve_pid_path(config)
    write_pid_file(pid_path, os.getpid(), cmd="serve")
    R.init_sync(config, auth=auth)
    app = create_app(
        config.state / "passwd",
        config.frontend_dist.resolve(),
        auth=auth,
        log_dir=config.state,
    )
    server = Uvicorn(
        uvicorn.Config(
            app,
            host=config.bind,
            port=config.port,
            lifespan="on",
            access_log=False,
            log_level="warning",
            proxy_headers=False,
        )
    )
    try:
        with http:
            try:
                await server.serve(sockets=[http])
            except SystemExit:
                return 1
    finally:
        unlink_pid_file(pid_path, expected_pid=os.getpid())
        socket_path.unlink(missing_ok=True)
    return 0
