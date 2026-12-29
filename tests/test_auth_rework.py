"""Tests for specs/auth-rework.md (D1-D12): multi-mode auth (local, basic, oidc, proxy),
middleware ordering, CSRF/Fetch Metadata, TrustedProxyMiddleware, FLOTILLA_PUBLIC_URL,
SERVE_ONLY_ENV isolation, Hypothesis properties, frontend auth helpers/UI, and release cleanliness.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx2
import jwt
import pytest
from _server_fixtures import basic_header as _basic_header, password_auth, local_login
from conftest import REPO
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st

from flotilla import R
from flotilla import app as app_mod
from flotilla.safety.auth import (
    DEFAULT_EXPIRES_SEC,
    DEFAULT_OIDC_SCOPES,
    DEFAULT_PROXY_GROUPS_HEADER,
    DEFAULT_PROXY_USER_HEADER,
    OIDC_TX_COOKIE,
    SESSION_COOKIE,
    AuthConfig,
    AuthConfigError,
    auth_config_from_env,
    check_allowlists,
    check_password,
    hash_password,
    is_public_auth_path,
    is_trusted_peer,
    load_or_create_cookie_secret,
    parse_trusted_proxies,
    sanitize_next,
    sign_cookie,
    verify_cookie,
)
from flotilla.log import fold
from flotilla.server import SERVE_ONLY_ENV, Config, Server, make_state, runner_env, session_env
from flotilla.safety.telegram_commands import board_link

VALID_SECRET = "s3cr3t-auth-cookie-key-0123456789abcdef"
OIDC_ENV = {
    "FLOTILLA_AUTH_METADATA_URL": "https://idp.example/.well-known/openid-configuration",
    "FLOTILLA_AUTH_CLIENT_ID": "cid",
    "FLOTILLA_AUTH_COOKIE_SECRET": VALID_SECRET,
}
PW_HASH = hash_password("pw") + "\n"
FRONTEND = REPO / "frontend"


def _find_node_modules() -> Path | None:
    """Return a frontend node_modules directory holding typescript, or None."""
    candidates: list[Path] = [FRONTEND / "node_modules"]
    try:
        common_dir = subprocess.check_output(
            ["git", "-C", str(REPO), "rev-parse", "--git-common-dir"], text=True, stderr=subprocess.DEVNULL, timeout=5
        ).strip()
        if common_dir:
            common_path = Path(common_dir)
            if not common_path.is_absolute():
                common_path = (REPO / common_path).resolve()
            candidates.append(common_path.parent / "frontend" / "node_modules")
    except (OSError, subprocess.SubprocessError):
        pass
    for candidate in candidates:
        if (candidate / "typescript").is_dir():
            return candidate
    return None


NODE_MODULES = _find_node_modules()
HAS_NODE_TS = shutil.which("node") is not None and NODE_MODULES is not None
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def _set_cookie_headers(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _cookie_header(response, name: str) -> str | None:
    prefix = f"{name}="
    for header in reversed(_set_cookie_headers(response)):
        if header.startswith(prefix):
            return header
    return None


def _cookie_value(response, name: str) -> str | None:
    header = _cookie_header(response, name)
    if header is None:
        return None
    return header.split(";", 1)[0].split("=", 1)[1]


def _cookie_attrs(header: str) -> dict[str, str | bool]:
    parts = [p.strip() for p in header.split(";")[1:] if p.strip()]
    attrs: dict[str, str | bool] = {}
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            attrs[k.strip().lower()] = v.strip()
        else:
            attrs[part.lower()] = True
    return attrs


def _set_only_cookie(client: TestClient, name: str, value: str, *, path: str = "/") -> None:
    """Replace the TestClient cookie jar with a single cookie to prevent jar shadowing."""
    client.cookies.clear()
    client.cookies.set(name, value, path=path)


def _assert_auth_me_subset(got, mode, user, *, login_url=None, logout_url=None, **extra):
    """Assert required fields on GET /auth/me match exact expected values."""
    expected = dict(
        authenticated=user is not None, mode=mode, user=user, login_url=login_url, logout_url=logout_url, **extra
    )
    for key, val in expected.items():
        assert got.get(key) == val, f"{key}: expected {val!r}, got {got!r}"
    if "email" not in expected and "email" in got:
        assert got["email"] is None, f"unexpected email in {got!r}"
    if "groups" not in expected and "groups" in got:
        assert got["groups"] == [], f"unexpected groups in {got!r}"


class AppHarness:
    """Isolated in-process FastAPI + Server harness for auth-rework tests."""

    def __init__(self, tmp_path: Path, *, with_passwd: bool = True):
        self.base = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.state = self.home / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.claude_home = tmp_path / "claude_home"
        self.claude_home.mkdir(parents=True, exist_ok=True)
        self.agy_home = tmp_path / "agy_home"
        self.agy_home.mkdir(parents=True, exist_ok=True)
        self.harness = tmp_path / "harness.md"
        self.harness.write_text("rules v1\n")
        self.dist = tmp_path / "dist"
        (self.dist / "assets").mkdir(parents=True, exist_ok=True)
        self.index_html = (
            '<!doctype html><html><body><div id="root"></div>'
            '<script type="module" src="/assets/app.js"></script></body></html>\n'
        )
        self.app_js = "console.log('flotilla auth test');\n"
        (self.dist / "index.html").write_text(self.index_html)
        (self.dist / "assets" / "app.js").write_text(self.app_js)
        self.passwd = self.state / "passwd"
        if with_passwd:
            self.passwd.write_text(PW_HASH)
            self.passwd.chmod(0o600)

    def oidc(self, provider, *, base_url="http://testserver", **options):
        """Start the OIDC app with fake upstream HTTP and no password file argument."""
        return self.run_app(
            use_default_passwd=False,
            auth=_oidc_config(**options),
            log_dir=self.state,
            http_client=provider.make_http_client(),
            base_url=base_url,
        )

    def proxy(self, auth, peer="10.0.0.5"):
        """Start the proxy app with an explicit client address."""
        return self.run_app(use_default_passwd=False, auth=auth, log_dir=self.state, client_addr=(peer, 12345))

    def for_mode(self, mode, provider):
        """Run middleware tests with common logging, client address and password settings."""
        if mode in ("local", "basic"):
            auth = password_auth(self, mode)
        elif mode == "oidc":
            auth = _oidc_config()
        else:
            auth = AuthConfig(mode="proxy", forwarded_allow_ips="10.0.0.0/24")
        return self.run_app(
            auth=auth,
            log_dir=self.state,
            http_client=provider.make_http_client() if mode == "oidc" else None,
            client_addr=("10.0.0.5", 12345),
        )

    @contextmanager
    def run_app(
        self,
        *,
        use_default_passwd: bool = True,
        auth: AuthConfig | None = None,
        log_dir: Path | None = None,
        forwarded_allow_ips: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
        client_addr: tuple[str, int] = ("127.0.0.1", 50000),
        base_url: str = "http://testserver",
        two_arg_only: bool = False,
    ):
        cfg = Config(
            home=self.home,
            claude_home=self.claude_home,
            harness=self.harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=self.dist.resolve(),
            agy_home=self.agy_home,
        )
        previous_registry = (R.settings, R.flotilla)
        access = logging.getLogger("flotilla.access")
        previous_logging = (list(access.handlers), access.level, access.propagate)
        owned_handlers: list[logging.Handler] = []

        def restore_globals() -> None:
            R.settings, R.flotilla = previous_registry
            handlers, level, propagate = previous_logging
            for handler in list(access.handlers):
                access.removeHandler(handler)
            for handler in owned_handlers:
                handler.close()
            for handler in handlers:
                access.addHandler(handler)
            access.setLevel(level)
            access.propagate = propagate

        with ExitStack() as stack:
            stack.callback(restore_globals)
            for handler in previous_logging[0]:
                access.removeHandler(handler)
            make_state(cfg)
            server = Server(cfg)
            server.log.db.close()
            server.log.db = sqlite3.connect(cfg.state / "flotilla.db", check_same_thread=False)
            stack.callback(server.log.db.close)
            server.log.db.row_factory = sqlite3.Row
            server.log.db.execute("PRAGMA journal_mode=WAL")
            R.init_sync(cfg)
            R.flotilla = server
            effective_passwd = self.passwd if use_default_passwd else None
            try:
                if two_arg_only:
                    app = app_mod.create_app(effective_passwd, self.dist.resolve())
                else:
                    app = app_mod.create_app(
                        effective_passwd,
                        self.dist.resolve(),
                        auth=auth,
                        log_dir=log_dir,
                        forwarded_allow_ips=forwarded_allow_ips,
                        http_client=http_client,
                    )
            finally:
                owned_handlers.extend(access.handlers)
            client = TestClient(app, base_url=base_url, client=client_addr, raise_server_exceptions=True)
            stack.callback(client.close)
            yield client, server


def _generate_rsa_keypair(kid: str) -> tuple[Any, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return private_key, jwk


def _generate_ec_jwk(kid: str) -> dict[str, Any]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return jwk


# Generate offline RSA/EC keys once per module for fast deterministic OIDC tests.
_RSA_KEY_1, _RSA_JWK_1 = _generate_rsa_keypair("k1")
_RSA_KEY_2, _RSA_JWK_2 = _generate_rsa_keypair("k2")
_RSA_KEY_ROGUE, _ = _generate_rsa_keypair("rogue")
_EC_JWK_1 = _generate_ec_jwk("ec1")


class FakeOIDCProvider:
    """100% offline OIDC provider served via httpx2.MockTransport."""

    ISSUER = "https://idp.example"
    METADATA_URL = "https://idp.example/.well-known/openid-configuration"
    AUTH_ENDPOINT = "https://idp.example/authorize"
    TOKEN_ENDPOINT = "https://idp.example/token"
    USERINFO_ENDPOINT = "https://idp.example/userinfo"
    JWKS_URI = "https://idp.example/jwks"
    END_SESSION_ENDPOINT = "https://idp.example/logout"

    def __init__(self, *, include_end_session: bool = True):
        self.include_end_session = include_end_session
        self.discovery_status: int | None = None
        self.discovery_error: Exception | None = None
        self.token_status: int | None = None
        self.token_error: Exception | None = None
        self.jwks_status: int | None = None
        self.jwks_error: Exception | None = None
        self.userinfo_status: int | None = None
        self.userinfo_error: Exception | None = None

        self.jwks_calls = 0
        self.rotate_on_second_jwks = False
        self.jwks_keys: list[dict[str, Any]] | None = None
        self.active_kid = "k1"
        self.active_key = _RSA_KEY_1

        self.token_requests: list[dict[str, str]] = []
        self.auth_params: dict[str, str] = {}

        # Customizable ID token & UserInfo overrides
        self.id_token_overrides: dict[str, Any] = {}
        self.id_token_builder: Callable[[dict[str, Any]], str] | None = None
        self.userinfo_claims: dict[str, Any] | None = {
            "sub": "user-123",
            "preferred_username": "alice",
            "email": "Alice@Example.org",
            "name": "Alice Doe",
            "groups": ["devs", "admins"],
        }
        self.include_userinfo_endpoint = True
        self.include_access_token = True

    def make_http_client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))

    def record_authorize_redirect(self, location: str) -> dict[str, str]:
        parsed = urlsplit(location)
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.auth_params = qs
        return qs

    def _build_id_token(self, client_id: str) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.ISSUER,
            "sub": "user-123",
            "aud": client_id,
            "iat": now - 10,
            "exp": now + 300,
            "nonce": self.auth_params.get("nonce", ""),
            "preferred_username": "alice",
            "email": "Alice@Example.org",
        }
        claims.update(self.id_token_overrides)
        if self.id_token_builder is not None:
            return self.id_token_builder(claims)
        return jwt.encode(claims, self.active_key, algorithm="RS256", headers={"kid": self.active_kid})

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == self.METADATA_URL:
            if self.discovery_error is not None:
                raise self.discovery_error
            if self.discovery_status is not None:
                return httpx2.Response(self.discovery_status, text="discovery error")
            doc: dict[str, Any] = {
                "issuer": self.ISSUER,
                "authorization_endpoint": self.AUTH_ENDPOINT,
                "token_endpoint": self.TOKEN_ENDPOINT,
                "jwks_uri": self.JWKS_URI,
            }
            if self.include_userinfo_endpoint:
                doc["userinfo_endpoint"] = self.USERINFO_ENDPOINT
            if self.include_end_session:
                doc["end_session_endpoint"] = self.END_SESSION_ENDPOINT
            return httpx2.Response(200, json=doc)

        if url == self.JWKS_URI:
            if self.jwks_error is not None:
                raise self.jwks_error
            if self.jwks_status is not None:
                return httpx2.Response(self.jwks_status, text="jwks error")
            self.jwks_calls += 1
            if self.jwks_keys is not None:
                return httpx2.Response(200, json={"keys": self.jwks_keys})
            if self.rotate_on_second_jwks and self.jwks_calls == 1:
                return httpx2.Response(200, json={"keys": [_RSA_JWK_1]})
            keys = [_RSA_JWK_1, _RSA_JWK_2] if self.rotate_on_second_jwks else [_RSA_JWK_1]
            return httpx2.Response(200, json={"keys": keys})

        if url == self.TOKEN_ENDPOINT:
            if self.token_error is not None:
                raise self.token_error
            if self.token_status is not None:
                return httpx2.Response(self.token_status, text="token error")
            body = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            self.token_requests.append(body)
            # Verify PKCE S256 if authorize step recorded a challenge
            if "code_challenge" in self.auth_params:
                verifier = body.get("code_verifier", "")
                digest = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                    .rstrip(b"=")
                    .decode("ascii")
                )
                if digest != self.auth_params["code_challenge"]:
                    return httpx2.Response(400, json={"error": "invalid_grant"})
            id_token = self._build_id_token(body.get("client_id", "flotilla-client"))
            resp: dict[str, Any] = {"token_type": "Bearer", "id_token": id_token}
            if self.include_access_token:
                resp["access_token"] = "access-tok-123"
            return httpx2.Response(200, json=resp)

        if url == self.USERINFO_ENDPOINT:
            if self.userinfo_error is not None:
                raise self.userinfo_error
            if self.userinfo_status is not None:
                return httpx2.Response(self.userinfo_status, text="userinfo error")
            if request.headers.get("authorization") != "Bearer access-tok-123":
                return httpx2.Response(401, json={"error": "invalid_token"})
            return httpx2.Response(200, json=self.userinfo_claims or {})

        return httpx2.Response(404, text=f"unexpected url: {url}")


def _oidc_config(
    *,
    client_secret: str | None = "client-secret-xyz",
    public_url: str | None = None,
    allowed_users: tuple[str, ...] = (),
    allowed_groups: tuple[str, ...] = (),
    expires_sec: int = DEFAULT_EXPIRES_SEC,
    https_only: bool | None = None,
    scopes: str = DEFAULT_OIDC_SCOPES,
) -> AuthConfig:
    return AuthConfig(
        mode="oidc",
        cookie_secret=VALID_SECRET,
        metadata_url=FakeOIDCProvider.METADATA_URL,
        client_id="flotilla-client",
        client_secret=client_secret,
        public_url=public_url,
        allowed_users=allowed_users,
        allowed_groups=allowed_groups,
        expires_sec=expires_sec,
        https_only=https_only,
        scopes=scopes,
    )


def _complete_oidc_login(
    client: TestClient, provider: FakeOIDCProvider, *, login_path: str = "/auth/login?next=%2Fsessions%2Fa%3Ftab%3Dchat"
):
    r1 = client.get(login_path, follow_redirects=False)
    assert r1.status_code == 307, (r1.status_code, r1.text)
    qs = provider.record_authorize_redirect(r1.headers["location"])
    r2 = client.get(f"/auth/callback?code=auth-code-1&state={quote(qs['state'], safe='')}", follow_redirects=False)
    return r1, qs, r2


# D1: Auth mode auto-resolution and fail-closed startup validation


def test_d1_mode_auto_resolution_defaults_and_overrides(tmp_path):
    """D1: auth_config_from_env resolves local/oidc/basic/proxy and FLOTILLA_AUTH_DISABLED."""
    cfg_default = auth_config_from_env({}, state_dir=tmp_path, passwd=tmp_path / "passwd")
    assert cfg_default.mode == "local"
    assert cfg_default.scopes == DEFAULT_OIDC_SCOPES
    assert cfg_default.expires_sec == DEFAULT_EXPIRES_SEC
    assert cfg_default.proxy_user_header == DEFAULT_PROXY_USER_HEADER
    assert cfg_default.proxy_groups_header == DEFAULT_PROXY_GROUPS_HEADER

    cfg_auto_oidc = auth_config_from_env(OIDC_ENV, state_dir=tmp_path)
    assert cfg_auto_oidc.mode == "oidc"

    cfg_not_disabled = auth_config_from_env({**OIDC_ENV, "FLOTILLA_AUTH_DISABLED": "false"}, state_dir=tmp_path)
    assert cfg_not_disabled.mode == "oidc"

    for truthy in ("true", "1", "yes", "on", "TRUE", "Yes"):
        cfg_dis_auto = auth_config_from_env({**OIDC_ENV, "FLOTILLA_AUTH_DISABLED": truthy}, state_dir=tmp_path)
        assert cfg_dis_auto.mode == "local", truthy
        cfg_dis_explicit = auth_config_from_env(
            {**OIDC_ENV, "FLOTILLA_AUTH_MODE": "oidc", "FLOTILLA_AUTH_DISABLED": truthy}, state_dir=tmp_path
        )
        assert cfg_dis_explicit.mode == "local", truthy

    assert auth_config_from_env({"FLOTILLA_AUTH_MODE": "LOCAL"}, state_dir=tmp_path).mode == "local"
    assert auth_config_from_env({"FLOTILLA_AUTH_MODE": "Basic"}, state_dir=tmp_path).mode == "basic"
    assert auth_config_from_env({**OIDC_ENV, "FLOTILLA_AUTH_MODE": "OIDC"}, state_dir=tmp_path).mode == "oidc"
    assert (
        auth_config_from_env(
            {"FLOTILLA_AUTH_MODE": "Proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "127.0.0.1"}, state_dir=tmp_path
        ).mode
        == "proxy"
    )


@pytest.mark.parametrize(
    "env",
    [
        {"FLOTILLA_AUTH_MODE": "ldap"},
        {"FLOTILLA_AUTH_DISABLED": "maybe"},
        {"FLOTILLA_AUTH_HTTPS_ONLY": "nope"},
        {"FLOTILLA_AUTH_EXPIRES_SEC": "0"},
        {"FLOTILLA_AUTH_EXPIRES_SEC": "-5"},
        {"FLOTILLA_AUTH_EXPIRES_SEC": "abc"},
        {"FLOTILLA_PUBLIC_URL": "ftp://board.example"},
        {"FLOTILLA_PUBLIC_URL": "javascript:alert(1)"},
        {"FLOTILLA_PUBLIC_URL": "board.example"},
    ],
)
def test_d1_invalid_general_env_raises_auth_config_error(tmp_path, env):
    """D1: invalid mode, booleans, expires_sec, or non-http(s) public_url raise AuthConfigError."""
    with pytest.raises(AuthConfigError):
        auth_config_from_env(env, state_dir=tmp_path)


def test_d1_oidc_validation_public_pkce_and_scopes(tmp_path):
    """D1: oidc requires valid metadata_url, client_id, strong cookie_secret, openid scope; client_secret is optional."""
    valid = {**OIDC_ENV, "FLOTILLA_AUTH_MODE": "oidc"}
    cfg = auth_config_from_env(valid, state_dir=tmp_path)
    assert cfg.client_secret is None
    assert cfg.scopes == "openid profile email"

    cfg_groups = auth_config_from_env({**valid, "FLOTILLA_AUTH_ALLOWED_GROUPS": "admins, devs"}, state_dir=tmp_path)
    assert cfg_groups.scopes == "openid profile email groups"
    assert cfg_groups.allowed_groups == ("admins", "devs")

    bad_overrides = [
        {"FLOTILLA_AUTH_METADATA_URL": ""},
        {"FLOTILLA_AUTH_METADATA_URL": "   "},
        {"FLOTILLA_AUTH_METADATA_URL": "ftp://idp.example/meta"},
        {"FLOTILLA_AUTH_CLIENT_ID": ""},
        {"FLOTILLA_AUTH_CLIENT_ID": "   "},
        {"FLOTILLA_AUTH_COOKIE_SECRET": ""},
        {"FLOTILLA_AUTH_COOKIE_SECRET": "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p"},  # 31 chars
        {"FLOTILLA_AUTH_COOKIE_SECRET": " " * 40},
        {"FLOTILLA_AUTH_COOKIE_SECRET": "a" * 40},  # < 8 distinct chars
        {"FLOTILLA_AUTH_COOKIE_SECRET": "abcdefg" * 6},  # 7 distinct chars
        {"FLOTILLA_AUTH_SCOPES": "profile email"},
    ]
    assert issubclass(AuthConfigError, ValueError)
    for override in bad_overrides:
        with pytest.raises(AuthConfigError):
            auth_config_from_env({**valid, **override}, state_dir=tmp_path)


def test_d1_proxy_validation_and_trusted_peer_helpers(tmp_path):
    """D1: proxy mode requires explicit IP/CIDR allowlist, valid logout URL, non-blank user header."""
    base = {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "127.0.0.1,10.0.0.0/24"}
    for logout_url in ("/outpost.goauthentik.io/sign_out", "https://idp.example/logout"):
        cfg = auth_config_from_env({**base, "FLOTILLA_AUTH_PROXY_LOGOUT_URL": logout_url}, state_dir=tmp_path)
        assert cfg.proxy_logout_url == logout_url

    for bad in (
        {"FLOTILLA_AUTH_MODE": "proxy"},
        {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": ""},
        {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "*"},
        {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "127.0.0.1,*"},
        {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "proxy.local"},
        {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "999.0.0.1"},
        {"FLOTILLA_AUTH_MODE": "proxy", "FLOTILLA_FORWARDED_ALLOW_IPS": "10.0.0.0/99"},
        {**base, "FLOTILLA_AUTH_PROXY_LOGOUT_URL": "javascript:alert(1)"},
        {**base, "FLOTILLA_AUTH_PROXY_LOGOUT_URL": "//evil.example/out"},
        {**base, "FLOTILLA_AUTH_PROXY_USER_HEADER": "   "},
    ):
        with pytest.raises(AuthConfigError):
            auth_config_from_env(bad, state_dir=tmp_path)

    ips, nets = parse_trusted_proxies("127.0.0.1, 10.0.0.0/24, ::1, 2001:db8::/32")
    assert ips == (IPv4Address("127.0.0.1"), IPv6Address("::1"))
    assert nets == (IPv4Network("10.0.0.0/24"), IPv6Network("2001:db8::/32"))
    for peer in ("127.0.0.1", "10.0.0.5", "2001:db8::42"):
        assert is_trusted_peer(peer, (ips, nets)) is True
    for peer in ("198.51.100.7", None, "not-an-ip"):
        assert is_trusted_peer(peer, (ips, nets)) is False


def test_d1_local_explicit_weak_cookie_secret_raises(tmp_path):
    """D1: local mode rejects explicit FLOTILLA_AUTH_COOKIE_SECRET shorter than 32 chars or < 8 distinct chars."""
    assert (
        auth_config_from_env(
            {"FLOTILLA_AUTH_MODE": "local", "FLOTILLA_AUTH_COOKIE_SECRET": VALID_SECRET}, state_dir=tmp_path
        ).cookie_secret
        == VALID_SECRET
    )
    for weak in ("short-secret-123456789", "x" * 40, "1234567" * 6):
        with pytest.raises(AuthConfigError):
            auth_config_from_env(
                {"FLOTILLA_AUTH_MODE": "local", "FLOTILLA_AUTH_COOKIE_SECRET": weak}, state_dir=tmp_path
            )


def test_d1_invalid_forwarded_allow_ips_rejected_in_all_modes(tmp_path):
    """D1: invalid FLOTILLA_FORWARDED_ALLOW_IPS raises AuthConfigError even in local, basic, and oidc modes."""
    for mode in ("local", "basic", "oidc"):
        base = {"FLOTILLA_AUTH_MODE": mode}
        if mode == "oidc":
            base.update(OIDC_ENV)
        for bad_ips in ("*", "127.0.0.1,*", "proxy.local", "10.0.0.0/99"):
            with pytest.raises(AuthConfigError):
                auth_config_from_env({**base, "FLOTILLA_FORWARDED_ALLOW_IPS": bad_ips}, state_dir=tmp_path)


def test_d1_serve_validates_auth_before_binding_socket(flotilla):
    """D1: flotilla serve validates auth config before binding HTTP port or opening state/flotilla.sock."""
    # Occupy the target port first: if serve bound before validating auth, it would fail with "cannot listen".
    sock = socket.create_server(("127.0.0.1", 0))
    busy_port = sock.getsockname()[1]
    try:
        env = flotilla.env(FLOTILLA_PORT=str(busy_port), FLOTILLA_AUTH_MODE="proxy", FLOTILLA_FORWARDED_ALLOW_IPS="")
        proc = subprocess.run(
            [sys.executable, "-m", "flotilla", "serve"],
            env=env,
            cwd=str(REPO),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
        assert proc.stderr.strip() != ""
        assert "cannot listen" not in proc.stderr.lower(), proc.stderr
        assert not (flotilla.state / "flotilla.sock").exists()
    finally:
        sock.close()


# D2: local mode — state/passwd, durable cookie key, Basic compat, throttling


def test_d2_local_missing_passwd_returns_503_on_all_paths(tmp_path):
    """D2: missing state/passwd returns 503 plain text hint on all routes including GET/POST /auth/login."""
    h = AppHarness(tmp_path, with_passwd=False)
    with h.run_app(auth=password_auth(h)) as (client, _):
        for method, path in (
            ("GET", "/"),
            ("GET", "/api/board"),
            ("GET", "/assets/app.js"),
            ("GET", "/nope"),
            ("POST", "/api/sessions"),
            ("GET", "/auth/login"),
            ("POST", "/auth/login"),
        ):
            r = client.request(method, path, follow_redirects=False)
            assert r.status_code == 503, (method, path, r.status_code, r.text)
            assert r.text.strip() == "set a password with flotilla passwd", (method, path, r.text)


def test_d2_local_basic_auth_succeeds_and_auth_me(tmp_path):
    """D2: valid HTTP Basic works in local mode and GET /auth/me reports logout_url=null."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        headers = {"Authorization": _basic_header()}
        for path in ("/", "/api/board", "/assets/app.js"):
            assert client.get(path, headers=headers).status_code == 200
        me = client.get("/auth/me", headers=headers)
        assert me.status_code == 200
        assert "no-store" in me.headers.get("cache-control", "")
        _assert_auth_me_subset(me.json(), "local", "flotilla", login_url="/auth/login")


def test_d2_local_unauthenticated_non_browser_returns_401_with_basic_challenge(tmp_path):
    """D2: non-browser unauthenticated requests get 401 JSON + WWW-Authenticate: Basic + Cache-Control: no-store."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        for method, path in (
            ("GET", "/"),
            ("GET", "/api/board"),
            ("GET", "/assets/app.js"),
            ("GET", "/sessions/x"),
            ("POST", "/api/sessions"),
        ):
            r = client.request(method, path, headers={"Accept": "*/*"}, follow_redirects=False)
            assert r.status_code == 401, (method, path, r.status_code, r.text)
            assert r.headers.get("www-authenticate") == 'Basic realm="flotilla"', (method, path)
            assert "no-store" in r.headers.get("cache-control", ""), (method, path)
            body = r.json()
            assert body["detail"] == "Authentication required"
            assert body["login_url"].startswith("/auth/login?next=")
            if path in ("/", "/sessions/x"):
                assert body["login_url"] == f"/auth/login?next={quote(path, safe='')}"


def test_d2_local_unauthenticated_api_sse_browser_fetch_omits_www_authenticate(tmp_path):
    """D2: Accept JSON/SSE or non-navigate Sec-Fetch-Mode returns 401 JSON without WWW-Authenticate."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        cases = [
            ("/api/board", {"Accept": "application/json"}),
            ("/api/sessions/w1/live", {"Accept": "text/event-stream"}),
            ("/api/board", {"Accept": "*/*", "Sec-Fetch-Mode": "cors"}),
            ("/assets/app.js", {"Accept": "*/*", "Sec-Fetch-Mode": "no-cors"}),
            ("/", {"Accept": "*/*", "Sec-Fetch-Mode": "same-origin"}),
        ]
        for path, hdrs in cases:
            r = client.get(path, headers=hdrs, follow_redirects=False)
            assert r.status_code == 401, (path, hdrs, r.status_code)
            assert "www-authenticate" not in r.headers, (path, hdrs, dict(r.headers))
            assert "no-store" in r.headers.get("cache-control", "")
            body = r.json()
            assert body["detail"] == "Authentication required"
            assert body["login_url"].startswith("/auth/login?next=")


def test_d2_local_unauthenticated_browser_navigation_redirects_307(tmp_path):
    """D2: browser document navigations redirect 307 to /auth/login?next=... with Vary and no WWW-Authenticate."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        nav_headers = [
            {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Accept": "*/*"},
            {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        ]
        for method in ("GET", "HEAD"):
            for hdrs in nav_headers:
                r = client.request(method, "/sessions/w1?tab=chat", headers=hdrs, follow_redirects=False)
                assert r.status_code == 307, (method, hdrs, r.status_code)
                assert r.headers.get("location") == "/auth/login?next=%2Fsessions%2Fw1%3Ftab%3Dchat"
                assert "no-store" in r.headers.get("cache-control", "")
                assert "www-authenticate" not in r.headers
                vary_tokens = {t.strip().lower() for t in r.headers.get("vary", "").split(",") if t.strip()}
                assert {"accept", "sec-fetch-mode", "sec-fetch-dest"} <= vary_tokens

        # /api/* and /assets/* never 307 even with text/html Accept
        for path in ("/api/board", "/assets/app.js"):
            r = client.get(path, headers={"Accept": "text/html"}, follow_redirects=False)
            assert r.status_code == 401, (path, r.status_code)
            assert "www-authenticate" not in r.headers


def test_d2_local_wrong_basic_credentials_throttle_and_check_password(tmp_path):
    """D2: check_password checks flotilla+scrypt; wrong Basic waits >= LOGIN_WAIT_SECONDS on API and /auth/me."""
    stored = PW_HASH.strip()
    assert check_password("flotilla", "pw", stored) is True
    assert check_password("flotilla", "wrong", stored) is False
    assert check_password("other", "pw", stored) is False

    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        for user, pw in (("flotilla", "wrong"), ("other", "pw")):
            t0 = time.monotonic()
            r = client.get("/api/board", headers={"Authorization": _basic_header(user, pw)})
            elapsed = time.monotonic() - t0
            assert r.status_code == 401
            assert elapsed >= app_mod.LOGIN_WAIT_SECONDS

        t0 = time.monotonic()
        me = client.get("/auth/me", headers={"Authorization": _basic_header("flotilla", "wrong")})
        elapsed = time.monotonic() - t0
        assert me.status_code == 200
        assert me.json()["authenticated"] is False
        assert elapsed >= app_mod.LOGIN_WAIT_SECONDS


def test_d2_local_durable_cookie_secret_survives_restart(tmp_path):
    """D2: local mode creates 0600 64-hex state/auth_cookie_secret and cookies stay valid across restarts."""
    secret_dir = tmp_path / "secret_unit"
    secret_dir.mkdir()
    s1 = load_or_create_cookie_secret(secret_dir)
    secret_file = secret_dir / "auth_cookie_secret"
    assert secret_file.is_file()
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert re.fullmatch(r"[0-9a-f]{64}", s1), s1
    assert load_or_create_cookie_secret(secret_dir) == s1

    h = AppHarness(tmp_path / "app")
    auth = password_auth(h)
    with h.run_app(auth=auth) as (client1, _):
        login = local_login(client1)
        assert login.status_code == 200, login.text
        cookie_val = _cookie_value(login, SESSION_COOKIE)
        assert cookie_val
        key_path = h.state / "auth_cookie_secret"
        assert key_path.is_file()
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert re.fullmatch(r"[0-9a-f]{64}", key_path.read_text().strip())

    # Simulate serve restart with a fresh app pointing at the same state_dir
    with h.run_app(auth=auth) as (client2, _):
        _set_only_cookie(client2, SESSION_COOKIE, cookie_val)
        r = client2.get("/api/board")
        assert r.status_code == 200


def test_d2_local_passwd_change_invalidates_existing_cookies(tmp_path):
    """D2: rotating state/passwd invalidates old local cookies immediately and accepts the new password without restart."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        login = local_login(client)
        assert login.status_code == 200
        old_cookie = _cookie_value(login, SESSION_COOKIE)
        assert old_cookie
        _set_only_cookie(client, SESSION_COOKIE, old_cookie)
        assert client.get("/api/board").status_code == 200

        # Rotate state/passwd on disk without restarting the app
        h.passwd.write_text(hash_password("pw2") + "\n")
        _set_only_cookie(client, SESSION_COOKIE, old_cookie)
        assert client.get("/api/board", headers={"Accept": "application/json"}).status_code == 401
        _set_only_cookie(client, SESSION_COOKIE, old_cookie)
        assert client.get("/", headers={"Accept": "text/html"}, follow_redirects=False).status_code == 307
        client.cookies.clear()
        assert client.get("/api/board", headers={"Authorization": _basic_header("flotilla", "pw2")}).status_code == 200


# D3: local mode — /auth/login, POST /auth/login, POST /auth/logout, flags, renewal


def test_d3_local_get_login_renders_self_contained_html(tmp_path):
    """D3: GET /auth/login serves self-contained HTML form preserving sanitized next with zero /assets/ deps."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        r = client.get("/auth/login?next=%2Fsessions%2Fw1")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert "no-store" in r.headers.get("cache-control", "")
        html = r.text
        assert re.search(r'method=["\']post["\']', html, re.IGNORECASE)
        assert re.search(r'action=["\']/auth/login["\']', html)
        assert 'autocomplete="username"' in html
        assert 'autocomplete="current-password"' in html
        assert 'value="/sessions/w1"' in html
        assert "/assets/" not in html

        unsafe = client.get("/auth/login?next=https%3A%2F%2Fevil.example%2Fpwn")
        assert unsafe.status_code == 200
        assert "evil.example" not in unsafe.text


def test_d3_local_post_login_form_json_and_secure_cookie_flags(tmp_path):
    """D3: POST /auth/login supports form (303) and JSON (200) and sets exact cookie flags including Secure matrix."""
    h = AppHarness(tmp_path)

    # Plain HTTP, https_only=None -> Secure omitted
    auth = password_auth(h, expires_sec=3600)
    with h.run_app(auth=auth) as (client, _):
        form_r = client.post(
            "/auth/login",
            data={"username": "flotilla", "password": "pw", "next": "/sessions/w1"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert form_r.status_code == 303
        assert form_r.headers["location"] == "/sessions/w1"
        cookie_hdr = _cookie_header(form_r, SESSION_COOKIE)
        assert cookie_hdr is not None
        attrs = _cookie_attrs(cookie_hdr)
        assert attrs.get("httponly") is True
        assert str(attrs.get("samesite", "")).lower() == "lax"
        assert attrs.get("path") == "/"
        assert attrs.get("max-age") == "3600"
        assert "secure" not in attrs

        json_r = local_login(client, next_path="/sessions/w1")
        assert json_r.status_code == 200
        assert json_r.json() == {"authenticated": True, "user": "flotilla", "next": "/sessions/w1"}
        assert _cookie_header(json_r, SESSION_COOKIE) is not None


@pytest.mark.parametrize(
    "origin, options",
    [
        ("http://testserver", {"https_only": True}),
        ("http://testserver", {"https_only": None, "public_url": "https://board.example"}),
        ("https://testserver", {"https_only": None}),
    ],
    ids=["explicit", "public-url", "request-scheme"],
)
def test_d3_secure_login_cookie(tmp_path, origin, options):
    """D3: Explicit HTTPS, a secure public URL or a secure request sets Secure."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h, **options), base_url=origin) as (client, _):
        r = local_login(client, origin)
        assert r.status_code == 200
        assert _cookie_attrs(_cookie_header(r, SESSION_COOKIE) or "").get("secure") is True


def test_d3_local_post_login_wrong_creds_and_csrf(tmp_path):
    """D3: wrong credentials throttle and return 401 (form HTML preserving next / JSON detail); cross-origin returns 403."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        t0 = time.monotonic()
        r_form = client.post(
            "/auth/login",
            data={"username": "flotilla", "password": "wrong", "next": "/sessions/w1"},
            headers={"Origin": "http://testserver"},
        )
        assert time.monotonic() - t0 >= app_mod.LOGIN_WAIT_SECONDS
        assert r_form.status_code == 401
        assert r_form.headers["content-type"].startswith("text/html")
        assert _cookie_header(r_form, SESSION_COOKIE) is None
        assert 'value="/sessions/w1"' in r_form.text

        t0 = time.monotonic()
        r_json = client.post(
            "/auth/login",
            json={"username": "other", "password": "pw", "next": "/"},
            headers={"Origin": "http://testserver"},
        )
        assert time.monotonic() - t0 >= app_mod.LOGIN_WAIT_SECONDS
        assert r_json.status_code == 401
        assert r_json.json() == {"detail": "Invalid username or password"}
        assert _cookie_header(r_json, SESSION_COOKIE) is None

        # Foreign Origin and cross-site / same-site Sec-Fetch-Site -> 403
        for hdrs in (
            {"Origin": "http://evil.example"},
            {"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "http://testserver", "Sec-Fetch-Site": "same-site"},
        ):
            r_csrf = client.post(
                "/auth/login", json={"username": "flotilla", "password": "pw", "next": "/"}, headers=hdrs
            )
            assert r_csrf.status_code == 403, (hdrs, r_csrf.status_code, r_csrf.text)
            assert r_csrf.json() == {"detail": "cross-origin request"}
            assert _cookie_header(r_csrf, SESSION_COOKIE) is None


def test_d3_local_cookie_session_routes_auth_me_and_renewal(tmp_path):
    """D3: valid local cookie accesses /, /api/board, /assets/app.js, /auth/me (logout_url=/auth/logout), and renews when <70% TTL."""
    h = AppHarness(tmp_path)
    auth = password_auth(h, cookie_secret=VALID_SECRET, expires_sec=1000)
    with h.run_app(auth=auth) as (client, _):
        login = local_login(client)
        assert login.status_code == 200
        tok = _cookie_value(login, SESSION_COOKIE)
        assert tok
        _set_only_cookie(client, SESSION_COOKIE, tok)
        for path in ("/", "/api/board", "/assets/app.js"):
            assert client.get(path).status_code == 200

        me = client.get("/auth/me")
        assert me.status_code == 200
        _assert_auth_me_subset(me.json(), "local", "flotilla", login_url="/auth/login", logout_url="/auth/logout")

        # Sliding renewal: take the real issued payload and shorten exp to <70% of 1000s.
        payload = verify_cookie(tok, VALID_SECRET)
        assert payload is not None
        aged_payload = {**payload, "exp": int(time.time()) + 500}
        aged_tok = sign_cookie(aged_payload, VALID_SECRET)
        _set_only_cookie(client, SESSION_COOKIE, aged_tok)
        renewed = client.get("/api/board")
        assert renewed.status_code == 200
        new_tok = _cookie_value(renewed, SESSION_COOKIE)
        assert new_tok is not None and new_tok != aged_tok
        new_payload = verify_cookie(new_tok, VALID_SECRET)
        assert new_payload is not None and new_payload["exp"] > aged_payload["exp"]


def test_d3_local_logout_json_form_csrf_and_method(tmp_path):
    """D3: POST /auth/logout clears cookie (200 JSON / 303 form), requires same-origin, GET returns 405."""
    h = AppHarness(tmp_path)
    auth = password_auth(h, cookie_secret=VALID_SECRET)
    with h.run_app(auth=auth) as (client, _):
        login = local_login(client)
        tok = _cookie_value(login, SESSION_COOKIE)
        assert tok

        # Missing Origin or foreign Origin -> 403, cookie not cleared
        for hdrs in ({}, {"Origin": "http://evil.example"}):
            _set_only_cookie(client, SESSION_COOKIE, tok)
            r_bad = client.post("/auth/logout", headers=hdrs, follow_redirects=False)
            assert r_bad.status_code == 403, (hdrs, r_bad.status_code, r_bad.text)
            assert r_bad.json() == {"detail": "cross-origin request"}
            assert _cookie_header(r_bad, SESSION_COOKIE) is None

        # GET /auth/logout -> 405
        _set_only_cookie(client, SESSION_COOKIE, tok)
        assert client.get("/auth/logout").status_code == 405

        # Valid same-origin JSON logout
        _set_only_cookie(client, SESSION_COOKIE, tok)
        r_json = client.post(
            "/auth/logout",
            headers={"Origin": "http://testserver", "Accept": "application/json"},
            follow_redirects=False,
        )
        assert r_json.status_code == 200
        assert r_json.json() == {"ok": True, "redirect_url": "/auth/login"}
        cleared = _cookie_header(r_json, SESSION_COOKIE)
        assert cleared is not None and _cookie_attrs(cleared).get("max-age") == "0"

        # Valid same-origin HTML form logout -> 303
        _set_only_cookie(client, SESSION_COOKIE, tok)
        r_form = client.post(
            "/auth/logout", headers={"Origin": "http://testserver", "Accept": "text/html"}, follow_redirects=False
        )
        assert r_form.status_code == 303
        assert r_form.headers["location"] == "/auth/login"
        cleared_form = _cookie_header(r_form, SESSION_COOKIE)
        assert cleared_form is not None and _cookie_attrs(cleared_form).get("max-age") == "0"


# D4: basic mode — pure HTTP Basic backwards-compatible opt-in


def test_d4_basic_mode_missing_passwd_503_and_no_cookie_secret(tmp_path):
    """D4: basic mode with missing state/passwd returns 503 hint on every path and creates no cookie secret."""
    h = AppHarness(tmp_path, with_passwd=False)
    with h.run_app(auth=password_auth(h, "basic")) as (client, _):
        for path in ("/", "/api/board", "/assets/app.js", "/nope"):
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 503, (path, r.status_code)
            assert r.text.strip() == "set a password with flotilla passwd"
        assert not (h.state / "auth_cookie_secret").exists()


def test_d4_basic_mode_challenges_auth_me_and_404_auth_routes(tmp_path):
    """D4: basic mode challenges all unauth requests (even HTML) with Basic 401, throttles bad creds, 404s /auth/*."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h, "basic")) as (client, _):
        for path, hdrs in (
            ("/", {"Accept": "text/html", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}),
            ("/api/board", {"Accept": "application/json"}),
            ("/assets/app.js", {"Accept": "*/*"}),
        ):
            r = client.get(path, headers=hdrs, follow_redirects=False)
            assert r.status_code == 401, (path, r.status_code)
            assert r.headers.get("www-authenticate") == 'Basic realm="flotilla"'
            assert "location" not in r.headers
            assert "login_url" not in r.text

        # Wrong credentials sleep LOGIN_WAIT_SECONDS
        t0 = time.monotonic()
        r_bad = client.get("/", headers={"Authorization": _basic_header("flotilla", "bad")})
        assert r_bad.status_code == 401
        assert time.monotonic() - t0 >= app_mod.LOGIN_WAIT_SECONDS

        # Valid Basic succeeds
        ok_hdr = {"Authorization": _basic_header()}
        for path in ("/", "/api/board", "/assets/app.js"):
            assert client.get(path, headers=ok_hdr).status_code == 200

        # /auth/me authenticated and unauthenticated
        me_ok = client.get("/auth/me", headers=ok_hdr)
        assert me_ok.status_code == 200
        _assert_auth_me_subset(me_ok.json(), "basic", "flotilla")
        me_no = client.get("/auth/me")
        assert me_no.status_code == 200
        _assert_auth_me_subset(me_no.json(), "basic", None)

        # Disabled auth endpoints return 404 (even when authenticated with Basic)
        for method, path in (
            ("GET", "/auth/login"),
            ("GET", "/auth/oidc"),
            ("GET", "/auth/authentik"),
            ("GET", "/auth/callback"),
            ("GET", "/auth/logged-out"),
            ("POST", "/auth/logout"),
        ):
            r = client.request(method, path, headers={**ok_hdr, "Origin": "http://testserver"}, follow_redirects=False)
            assert r.status_code == 404, (method, path, r.status_code)

        assert not (h.state / "auth_cookie_secret").exists()


# D5: oidc mode — Authorization Code + PKCE, JWKS, UserInfo, allowlists, logout


def test_d5_oidc_unauthenticated_navigation_vs_non_navigation(tmp_path):
    """D5: oidc requires no passwd; browser navs 307 to /auth/login?next=...; non-navs 401 JSON with no WWW-Authenticate."""
    h = AppHarness(tmp_path, with_passwd=False)
    provider = FakeOIDCProvider()
    with h.oidc(provider) as (client, _):
        nav = client.get(
            "/sessions/a?tab=chat",
            headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
            follow_redirects=False,
        )
        assert nav.status_code == 307
        assert nav.headers["location"] == "/auth/login?next=%2Fsessions%2Fa%3Ftab%3Dchat"
        assert "no-store" in nav.headers.get("cache-control", "")
        vary_tokens = {t.strip().lower() for t in nav.headers.get("vary", "").split(",") if t.strip()}
        assert {"accept", "sec-fetch-mode", "sec-fetch-dest"} <= vary_tokens

        for method, path in (("GET", "/"), ("GET", "/api/board"), ("GET", "/assets/app.js"), ("POST", "/api/sessions")):
            r = client.request(method, path, headers={"Accept": "*/*"}, follow_redirects=False)
            assert r.status_code == 401, (method, path, r.status_code)
            assert "www-authenticate" not in r.headers
            assert "no-store" in r.headers.get("cache-control", "")
            body = r.json()
            assert body["detail"] == "Authentication required"
            assert body["login_url"].startswith("/auth/login?next=")


def test_d5_oidc_login_aliases_pkce_and_redirect_uri(tmp_path):
    """D5: /auth/login, /auth/oidc, /auth/authentik set flotilla_oidc_tx and 307 to IdP with PKCE S256 & redirect_uri."""
    h = AppHarness(tmp_path, with_passwd=False)
    provider = FakeOIDCProvider()
    with h.oidc(provider, public_url="https://board.example") as (client, _):
        for route in ("/auth/login", "/auth/oidc", "/auth/authentik"):
            r = client.get(f"{route}?next=%2Fsessions%2Fa%3Ftab%3Dchat", follow_redirects=False)
            assert r.status_code == 307, (route, r.status_code)
            loc = r.headers["location"]
            assert loc.startswith(FakeOIDCProvider.AUTH_ENDPOINT + "?")
            qs = {k: v[0] for k, v in parse_qs(urlsplit(loc).query).items()}
            assert qs["response_type"] == "code"
            assert qs["client_id"] == "flotilla-client"
            assert qs["redirect_uri"] == "https://board.example/auth/callback"
            assert qs["scope"] == DEFAULT_OIDC_SCOPES
            assert qs["code_challenge_method"] == "S256"
            assert qs.get("state") and qs.get("nonce") and qs.get("code_challenge")

            tx_hdr = _cookie_header(r, OIDC_TX_COOKIE)
            assert tx_hdr is not None
            attrs = _cookie_attrs(tx_hdr)
            assert attrs.get("httponly") is True
            assert str(attrs.get("samesite", "")).lower() == "lax"
            assert attrs.get("path") == "/auth"
            assert attrs.get("max-age") == "600"

    # Without FLOTILLA_PUBLIC_URL, redirect_uri uses request scheme + host
    with h.oidc(provider, public_url=None, base_url="https://board.test") as (client, _):
        r = client.get("/auth/login", follow_redirects=False)
        assert r.status_code == 307
        qs = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
        assert qs["redirect_uri"] == "https://board.test/auth/callback"


def test_d5_oidc_full_callback_confidential_public_pkce_and_jwks_retry(tmp_path):
    """D5: callback exchanges code+PKCE, verifies JWKS (retrying on unknown kid), merges UserInfo, sets session."""
    h = AppHarness(tmp_path, with_passwd=False)

    # 1. Confidential client with UserInfo merge
    provider = FakeOIDCProvider()
    with h.oidc(provider, client_secret="s3cret-client") as (client, _):
        _, _, r2 = _complete_oidc_login(client, provider)
        assert r2.status_code == 307, r2.text
        assert r2.headers["location"] == "/sessions/a?tab=chat"
        assert provider.token_requests[-1].get("client_secret") == "s3cret-client"
        assert provider.token_requests[-1].get("code_verifier")

        # flotilla_oidc_tx cleared, flotilla_session set
        tx_cleared = _cookie_header(r2, OIDC_TX_COOKIE)
        assert tx_cleared is not None and _cookie_attrs(tx_cleared).get("max-age") == "0"
        sess_hdr = _cookie_header(r2, SESSION_COOKIE)
        assert sess_hdr is not None
        s_attrs = _cookie_attrs(sess_hdr)
        assert s_attrs.get("httponly") is True
        assert str(s_attrs.get("samesite", "")).lower() == "lax"
        assert s_attrs.get("path") == "/"

        me = client.get("/auth/me")
        assert me.status_code == 200
        body = me.json()
        assert body["authenticated"] is True
        assert body["mode"] == "oidc"
        assert body["user"] in ("alice", "Alice Doe")
        assert body["email"] == "Alice@Example.org"
        assert body["groups"] == ["devs", "admins"]
        assert body["login_url"] == "/auth/login"
        assert body["logout_url"] == "/auth/logout"
        assert client.get("/api/board").status_code == 200

    # 2. Public PKCE client omits client_secret + retries JWKS once on unknown kid
    provider2 = FakeOIDCProvider()
    provider2.rotate_on_second_jwks = True
    provider2.active_kid = "k2"
    provider2.active_key = _RSA_KEY_2
    with h.oidc(provider2, client_secret=None) as (client, _):
        _, _, r2 = _complete_oidc_login(client, provider2)
        assert r2.status_code == 307, r2.text
        assert "client_secret" not in provider2.token_requests[-1]
        assert provider2.jwks_calls >= 2


@pytest.mark.parametrize(
    "case",
    [
        "missing_state",
        "mismatched_state",
        "missing_tx_cookie",
        "tampered_tx_cookie",
        "expired_tx_cookie",
        "idp_error",
        "wrong_nonce",
        "wrong_iss",
        "wrong_aud",
        "expired_id_token",
        "bad_signature",
        "alg_none",
        "alg_hs256",
        "userinfo_sub_mismatch",
    ],
)
def test_d5_oidc_callback_rejects_invalid_inputs_401(tmp_path, case):
    """D5: tampered/invalid callback state, tx cookie, ID token, alg, or userinfo sub mismatch return 401 and no session."""
    h = AppHarness(tmp_path, with_passwd=False)
    provider = FakeOIDCProvider()
    with h.oidc(provider) as (client, _):
        r1 = client.get("/auth/login?next=%2F", follow_redirects=False)
        assert r1.status_code == 307
        qs = provider.record_authorize_redirect(r1.headers["location"])
        state = qs["state"]
        tx_val = _cookie_value(r1, OIDC_TX_COOKIE)
        assert tx_val

        cb_url = f"/auth/callback?code=c1&state={quote(state, safe='')}"
        if case == "missing_state":
            cb_url = "/auth/callback?code=c1"
        elif case == "mismatched_state":
            cb_url = "/auth/callback?code=c1&state=wrong-state"
        elif case == "missing_tx_cookie":
            client.cookies.clear()
        elif case == "tampered_tx_cookie":
            _set_only_cookie(client, OIDC_TX_COOKIE, "tampered.token.value", path="/auth")
        elif case == "expired_tx_cookie":
            decoded = verify_cookie(tx_val, VALID_SECRET)
            assert decoded is not None
            expired_tx = sign_cookie({**decoded, "exp": int(time.time()) - 60}, VALID_SECRET)
            _set_only_cookie(client, OIDC_TX_COOKIE, expired_tx, path="/auth")
        elif case == "idp_error":
            cb_url = f"/auth/callback?error=access_denied&state={quote(state, safe='')}"
        elif case == "wrong_nonce":
            provider.id_token_overrides = {"nonce": "wrong-nonce"}
        elif case == "wrong_iss":
            provider.id_token_overrides = {"iss": "https://evil.example"}
        elif case == "wrong_aud":
            provider.id_token_overrides = {"aud": "other-client"}
        elif case == "expired_id_token":
            provider.id_token_overrides = {"exp": int(time.time()) - 300}
        elif case == "bad_signature":
            provider.id_token_builder = lambda claims: jwt.encode(
                claims, _RSA_KEY_ROGUE, algorithm="RS256", headers={"kid": "k1"}
            )
        elif case == "alg_none":
            provider.id_token_builder = lambda claims: jwt.encode(claims, "", algorithm="none")
        elif case == "alg_hs256":
            provider.id_token_builder = lambda claims: jwt.encode(
                claims, "client-secret-xyz", algorithm="HS256", headers={"kid": "k1"}
            )
        elif case == "userinfo_sub_mismatch":
            provider.userinfo_claims = {
                "sub": "different-sub-999",
                "preferred_username": "alice",
                "email": "alice@example.org",
                "groups": ["devs"],
            }

        r2 = client.get(cb_url, follow_redirects=False)
        assert r2.status_code == 401, (case, r2.status_code, r2.text)
        assert _cookie_header(r2, SESSION_COOKIE) is None, case
        tx_cleared = _cookie_header(r2, OIDC_TX_COOKIE)
        assert tx_cleared is not None and _cookie_attrs(tx_cleared).get("max-age") == "0", case


@pytest.mark.parametrize(
    "failure, value, groups",
    [
        ("discovery_status", 502, ()),
        ("token_error", httpx2.ConnectError("upstream down"), ()),
        ("jwks_status", 500, ()),
        ("userinfo_status", 502, ("admins",)),
    ],
    ids=["discovery", "token", "jwks", "required-userinfo"],
)
def test_d5_oidc_upstream_failures_return_503(tmp_path, failure, value, groups):
    """D5: Return 503 when discovery, token exchange, JWKS or required UserInfo fails."""
    h = AppHarness(tmp_path, with_passwd=False)
    provider = FakeOIDCProvider()
    setattr(provider, failure, value)
    with h.oidc(provider, allowed_groups=groups) as (client, _):
        if failure == "discovery_status":
            response = client.get("/auth/login", follow_redirects=False)
        else:
            _, _, response = _complete_oidc_login(client, provider)
        assert response.status_code == 503


def test_d5_oidc_allowlists_cross_mode_cookie_and_renewal(tmp_path):
    """D5: allowlists (user/email/sub + groups, fail-closed AND), cross-mode rejection, updated allowlist, renewal."""
    # Direct unit checks of check_allowlists
    cfg_u = AuthConfig(mode="oidc", allowed_users=("alice", "bob@example.org", "sub-9"))
    assert check_allowlists(cfg_u, username="alice") is True
    assert check_allowlists(cfg_u, email="BOB@EXAMPLE.ORG") is True
    assert check_allowlists(cfg_u, sub="sub-9") is True
    assert check_allowlists(cfg_u, username="eve", email="eve@example.org", sub="sub-0") is False

    cfg_both = AuthConfig(mode="oidc", allowed_users=("alice",), allowed_groups=("admins",))
    assert check_allowlists(cfg_both, username="alice", groups=("admins",)) is True
    assert check_allowlists(cfg_both, username="alice", groups=("devs",)) is False
    assert check_allowlists(cfg_both, username="bob", groups=("admins",)) is False

    h = AppHarness(tmp_path)
    provider = FakeOIDCProvider()
    for denied in ({"allowed_users": ("bob",)}, {"allowed_groups": ("security",)}):
        with h.oidc(provider, **denied) as (client, _):
            _, _, r2 = _complete_oidc_login(client, provider)
            assert r2.status_code == 403
            assert r2.json() == {"detail": "Forbidden"}
            assert _cookie_header(r2, SESSION_COOKIE) is None

    # Mint a local cookie with the SAME cookie_secret and verify OIDC rejects it
    local_auth = password_auth(h, cookie_secret=VALID_SECRET)
    with h.run_app(auth=local_auth) as (local_client, _):
        lr = local_login(local_client)
        local_cookie = _cookie_value(lr, SESSION_COOKIE)
        assert local_cookie

    # Allowed email (case-insensitive) succeeds, cross-mode cookie rejected, renewal works
    with h.oidc(provider, allowed_users=("alice@example.org",), allowed_groups=("admins",), expires_sec=1000) as (
        client,
        _,
    ):
        _set_only_cookie(client, SESSION_COOKIE, local_cookie)
        assert client.get("/api/board").status_code == 401
        client.cookies.clear()
        _, _, r2 = _complete_oidc_login(client, provider)
        assert r2.status_code == 307
        oidc_cookie = _cookie_value(r2, SESSION_COOKIE)
        assert oidc_cookie

        # Sliding renewal when remaining TTL < 70%
        payload = verify_cookie(oidc_cookie, VALID_SECRET)
        assert payload is not None
        aged = sign_cookie({**payload, "exp": int(time.time()) + 400}, VALID_SECRET)
        _set_only_cookie(client, SESSION_COOKIE, aged)
        renewed = client.get("/api/board")
        assert renewed.status_code == 200
        assert _cookie_value(renewed, SESSION_COOKIE) not in (None, aged)

    # Tightened allowlist rejects previously valid OIDC cookie
    with h.oidc(provider, allowed_users=("someone-else",)) as (client, _):
        _set_only_cookie(client, SESSION_COOKIE, oidc_cookie)
        r_denied = client.get("/api/board")
        assert r_denied.status_code in (401, 403)


def test_d5_oidc_logout_and_logged_out(tmp_path):
    """D5: POST /auth/logout clears cookies and returns end_session_endpoint or /auth/logged-out; GET /auth/logged-out is 200 HTML."""
    h = AppHarness(tmp_path, with_passwd=False)

    # With end_session_endpoint
    p_with = FakeOIDCProvider(include_end_session=True)
    with h.oidc(p_with) as (client, _):
        _, _, r2 = _complete_oidc_login(client, p_with)
        assert r2.status_code == 307
        assert client.get("/auth/logout").status_code == 405
        assert client.post("/auth/logout").status_code == 403

        out_json = client.post("/auth/logout", headers={"Origin": "http://testserver", "Accept": "application/json"})
        assert out_json.status_code == 200
        assert out_json.json() == {"ok": True, "redirect_url": FakeOIDCProvider.END_SESSION_ENDPOINT}
        assert _cookie_attrs(_cookie_header(out_json, SESSION_COOKIE) or "").get("max-age") == "0"
        assert _cookie_attrs(_cookie_header(out_json, OIDC_TX_COOKIE) or "").get("max-age") == "0"

        out_form = client.post(
            "/auth/logout", headers={"Origin": "http://testserver", "Accept": "text/html"}, follow_redirects=False
        )
        assert out_form.status_code == 303
        assert out_form.headers["location"] == FakeOIDCProvider.END_SESSION_ENDPOINT

        logged_out = client.get("/auth/logged-out")
        assert logged_out.status_code == 200
        assert logged_out.headers["content-type"].startswith("text/html")
        assert "/auth/login" in logged_out.text

    # Without end_session_endpoint -> fallback to /auth/logged-out
    p_without = FakeOIDCProvider(include_end_session=False)
    with h.oidc(p_without) as (client, _):
        _, _, r2 = _complete_oidc_login(client, p_without)
        assert r2.status_code == 307
        out_json = client.post("/auth/logout", headers={"Origin": "http://testserver", "Accept": "application/json"})
        assert out_json.status_code == 200
        assert out_json.json() == {"ok": True, "redirect_url": "/auth/logged-out"}


@pytest.mark.parametrize("headers,status", [(None, 307), ({"kid": "ec1"}, 401)], ids=["no-kid", "ec-kid"])
def test_d5_oidc_multi_key_type_jwks(tmp_path, headers, status):
    """D5: A kid-less RS256 token can skip EC keys, but targeting an EC key fails closed."""
    h = AppHarness(tmp_path, with_passwd=False)
    provider = FakeOIDCProvider()
    provider.jwks_keys = [_EC_JWK_1, _RSA_JWK_1]
    provider.id_token_builder = lambda claims: jwt.encode(claims, _RSA_KEY_1, algorithm="RS256", headers=headers)
    with h.oidc(provider) as (client, _):
        _, _, r2 = _complete_oidc_login(client, provider)
        assert r2.status_code == status, (r2.status_code, r2.text)
        if status == 307:
            assert r2.headers["location"] == "/sessions/a?tab=chat"
            assert _cookie_header(r2, SESSION_COOKIE) is not None
        else:
            assert _cookie_header(r2, SESSION_COOKIE) is None
            tx_cleared = _cookie_header(r2, OIDC_TX_COOKIE)
            assert tx_cleared is not None and _cookie_attrs(tx_cleared).get("max-age") == "0"


# D6: proxy mode — trusted reverse-proxy forward-auth


def test_d6_proxy_trusted_peer_authenticates_and_resolves_forwarded_headers(tmp_path):
    """D6: trusted peer authenticates via proxy user header, resolves X-Forwarded-For/Proto, and logs resolved client IP."""
    h = AppHarness(tmp_path, with_passwd=False)
    auth = AuthConfig(mode="proxy", forwarded_allow_ips="127.0.0.1,10.0.0.0/24")
    with h.proxy(auth) as (client, _):
        hdrs = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https", "X-authentik-username": "alice"}
        assert client.get("/api/board", headers=hdrs).status_code == 200
        me = client.get("/auth/me", headers=hdrs)
        assert me.status_code == 200
        _assert_auth_me_subset(me.json(), "proxy", "alice", groups=[])
        # Verify request.url.scheme == "https" via same_origin scheme enforcement on POST
        assert (
            client.post(
                "/api/client-errors", json={"message": "ok"}, headers={**hdrs, "Origin": "https://testserver"}
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/client-errors", json={"message": "wrong-scheme"}, headers={**hdrs, "Origin": "http://testserver"}
            ).status_code
            == 403
        )
        access_log = (h.state / "access.log").read_text()
        assert "203.0.113.9 GET /auth/me 200" in access_log


def test_d6_proxy_untrusted_peer_and_blank_header_return_401(tmp_path):
    """D6: untrusted peer spoofing headers and trusted peer with missing/blank user header return 401."""
    h = AppHarness(tmp_path, with_passwd=False)
    auth = AuthConfig(mode="proxy", forwarded_allow_ips="127.0.0.1,10.0.0.0/24")

    # Untrusted peer spoofing X-Forwarded-For: 10.0.0.5 + X-authentik-username
    with h.proxy(auth, "198.51.100.7") as (client, _):
        r = client.get(
            "/api/board",
            headers={"X-authentik-username": "alice", "X-Forwarded-For": "10.0.0.5", "X-Forwarded-Proto": "https"},
        )
        assert r.status_code == 401
        assert r.json()["detail"] == "Authentication required"
        access_log = (h.state / "access.log").read_text()
        assert "198.51.100.7 GET /api/board 401" in access_log
        assert "10.0.0.5 GET /api/board" not in access_log

    # Trusted peer with missing or blank user header -> 401
    with h.proxy(auth) as (client, _):
        for hdrs in ({}, {"X-authentik-username": "   "}):
            r = client.get("/api/board", headers=hdrs)
            assert r.status_code == 401, hdrs
            assert r.json()["detail"] == "Authentication required"


def test_d6_proxy_custom_headers_groups_delimiters_and_allowlists(tmp_path):
    """D6: custom proxy user/groups headers parse | and , delimiters and enforce allowlists (403 Forbidden)."""
    h = AppHarness(tmp_path, with_passwd=False)
    auth = AuthConfig(
        mode="proxy",
        forwarded_allow_ips="10.0.0.0/24",
        proxy_user_header="Remote-User",
        proxy_groups_header="X-Forwarded-Groups",
        allowed_users=("alice",),
        allowed_groups=("admins",),
    )
    with h.proxy(auth) as (client, _):
        for groups_val in ("devs|admins", "devs, admins"):
            hdrs = {"Remote-User": "alice", "X-Forwarded-Groups": groups_val}
            assert client.get("/api/board", headers=hdrs).status_code == 200
            me = client.get("/auth/me", headers=hdrs)
            assert me.status_code == 200
            assert me.json()["user"] == "alice"
            assert me.json()["groups"] == ["devs", "admins"]

        for user, groups in (("alice", "devs"), ("bob", "admins")):
            denied = client.get("/api/board", headers={"Remote-User": user, "X-Forwarded-Groups": groups})
            assert denied.status_code == 403
            assert denied.json() == {"detail": "Forbidden"}


@pytest.mark.parametrize("logout_url", ["/outpost.goauthentik.io/sign_out", "https://idp.example/logout"])
def test_d6_proxy_logout_url(tmp_path, logout_url):
    """D6: FLOTILLA_AUTH_PROXY_LOGOUT_URL exposes logout_url on /auth/me and enables same-origin POST /auth/logout."""
    h = AppHarness(tmp_path, with_passwd=False)
    auth = AuthConfig(mode="proxy", forwarded_allow_ips="10.0.0.0/24", proxy_logout_url=logout_url)
    with h.proxy(auth) as (client, _):
        hdrs = {"X-authentik-username": "alice"}
        me = client.get("/auth/me", headers=hdrs)
        assert me.status_code == 200
        assert me.json()["logout_url"] == logout_url

        assert client.post("/auth/logout", headers=hdrs).status_code == 403
        r_json = client.post(
            "/auth/logout", headers={**hdrs, "Origin": "http://testserver", "Accept": "application/json"}
        )
        assert r_json.status_code == 200
        assert r_json.json() == {"ok": True, "redirect_url": logout_url}

        r_form = client.post(
            "/auth/logout",
            headers={**hdrs, "Origin": "http://testserver", "Accept": "text/html"},
            follow_redirects=False,
        )
        assert r_form.status_code == 303
        assert r_form.headers["location"] == logout_url


# D7: Middleware ordering, CSRF/same-origin, access.log, SSE, TrustedProxyMiddleware


@pytest.mark.parametrize("mode", ["local", "basic", "oidc", "proxy"])
def test_d7_auth_before_csrf_on_unsafe_api_all_modes(tmp_path, mode):
    """D7: unauthenticated unsafe /api/* without Origin returns 401 (never 403) and writes no logs/events."""
    h = AppHarness(tmp_path)
    provider = FakeOIDCProvider()
    with h.for_mode(mode, provider) as (client, server):
        before_events = len(server.log.events)
        for method, path, body in (
            ("POST", "/api/sessions", {"sessions": [{"name": "x"}]}),
            ("PUT", "/api/ui-state", {"state": {"thinking": "full"}}),
            ("POST", "/api/client-errors", {"message": "unauth"}),
        ):
            r = client.request(method, path, json=body, follow_redirects=False)
            assert r.status_code == 401, (mode, method, path, r.status_code, r.text)
        assert not (h.state / "client-errors.log").exists()
        assert len(server.log.events) == before_events


@pytest.mark.parametrize("mode", ["local", "basic", "oidc", "proxy"])
def test_d7_authenticated_csrf_origin_and_unmatched_api_404(tmp_path, mode):
    """D7: authenticated unsafe /api/* with missing/mismatched Origin returns 403; unmatched /api/nosuch returns 404."""
    h = AppHarness(tmp_path)
    provider = FakeOIDCProvider()
    with h.for_mode(mode, provider) as (client, _):
        extra_hdrs: dict[str, str] = {}
        if mode == "local":
            assert local_login(client).status_code == 200
        elif mode == "basic":
            extra_hdrs["Authorization"] = _basic_header()
        elif mode == "oidc":
            _, _, r2 = _complete_oidc_login(client, provider)
            assert r2.status_code == 307
        else:
            extra_hdrs["X-authentik-username"] = "alice"

        bad_origins = [
            {},  # missing
            {"Origin": "http://evil.example"},  # wrong host
            {"Origin": "http://testserver:9999"},  # wrong port
            {"Origin": "https://testserver"},  # wrong scheme
        ]
        for origin_hdr in bad_origins:
            for method, path, body in (
                ("POST", "/api/client-errors", {"message": "csrf"}),
                ("PUT", "/api/ui-state", {"state": {"thinking": "full"}}),
            ):
                r = client.request(method, path, json=body, headers={**extra_hdrs, **origin_hdr})
                assert r.status_code == 403, (mode, method, origin_hdr, r.status_code, r.text)
                assert r.json() == {"detail": "cross-origin request"}

        # Authenticated unmatched /api/nosuch -> 404
        assert client.get("/api/nosuch", headers=extra_hdrs).status_code == 404


def test_d7_fetch_metadata_sec_fetch_site(tmp_path):
    """D7: Sec-Fetch-Site: cross-site (except safe document nav) and unsafe same-site return 403."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, _):
        assert local_login(client).status_code == 200

        # Safe cross-site document navigation (e.g., Telegram link / bookmark) is allowed
        r_nav = client.get(
            "/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        )
        assert r_nav.status_code == 200

        # Non-navigation cross-site request is rejected
        r_api = client.get("/api/board", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"})
        assert r_api.status_code == 403
        assert r_api.json() == {"detail": "Cross-origin requests are not allowed"}

        # Unsafe same-site request is rejected
        r_unsafe = client.post(
            "/api/client-errors",
            json={"message": "same-site-write"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-site"},
        )
        assert r_unsafe.status_code == 403
        assert r_unsafe.json() == {"detail": "Cross-origin requests are not allowed"}

        # Unsafe same-origin request succeeds
        r_ok = client.post(
            "/api/client-errors",
            json={"message": "same-origin-write"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        )
        assert r_ok.status_code == 200


def test_d7_access_log_and_trusted_proxy_headers(tmp_path):
    """D7: access.log logs 401/403/503 and /auth/* with X-Forwarded-For only when peer is trusted."""
    # Trusted proxy configured
    h1 = AppHarness(tmp_path / "trusted")
    auth1 = password_auth(h1)
    with h1.run_app(auth=auth1, forwarded_allow_ips="10.0.0.0/24", client_addr=("10.0.0.5", 12345)) as (client, _):
        fwd = {"X-Forwarded-For": "203.0.113.42", "X-Forwarded-Proto": "https"}
        assert client.get("/api/board", headers=fwd).status_code == 401
        assert client.get("/auth/me", headers=fwd).status_code == 200
        assert (
            client.post(
                "/api/client-errors",
                json={"message": "x"},
                headers={**fwd, "Authorization": _basic_header(), "Origin": "http://testserver"},
            ).status_code
            == 403
        )
        log = (h1.state / "access.log").read_text()
        assert "203.0.113.42 GET /api/board 401" in log
        assert "203.0.113.42 GET /auth/me 200" in log
        assert "203.0.113.42 POST /api/client-errors 403" in log

    # No forwarded_allow_ips -> X-Forwarded-For/Proto ignored
    h2 = AppHarness(tmp_path / "untrusted", with_passwd=False)
    auth2 = password_auth(h2)
    with h2.run_app(auth=auth2, forwarded_allow_ips=None, client_addr=("198.51.100.9", 12345)) as (client, _):
        r503 = client.get("/api/board", headers={"X-Forwarded-For": "203.0.113.99", "X-Forwarded-Proto": "https"})
        assert r503.status_code == 503
        log2 = (h2.state / "access.log").read_text()
        assert "198.51.100.9 GET /api/board 503" in log2
        assert "203.0.113.99" not in log2


def test_d7_sse_live_requires_auth_and_is_uncompressed(tmp_path):
    """D7: GET /api/sessions/{name}/live returns 401 unauth (no queue subscribed) and 200 uncompressed SSE when auth."""
    h = AppHarness(tmp_path)
    with h.run_app(auth=password_auth(h)) as (client, server):
        server.log.append(
            {
                "type": "session_new",
                "name": "w1",
                "id": "sid-w1",
                "kind": "sdk",
                "agent": "claude",
                "screen": "flotilla_w1",
                "dir": str(h.home),
                "session_id": "claude-sid-w1",
            }
        )
        r_unauth = client.get(
            "/api/sessions/w1/live", headers={"Accept": "text/event-stream", "Accept-Encoding": "gzip"}
        )
        assert r_unauth.status_code == 401
        assert server.live.get("claude-sid-w1", set()) == set()

        # Authenticated SSE stream (push None to terminate stream cleanly after initial status event)
        with client.stream(
            "GET",
            "/api/sessions/w1/live",
            headers={"Authorization": _basic_header(), "Accept": "text/event-stream", "Accept-Encoding": "gzip"},
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers.get("content-encoding") != "gzip"
            first_line = next(resp.iter_lines())
            assert first_line.startswith("data: ")
            for q in list(server.live.get("claude-sid-w1", ())):
                q.put_nowait(None)


def test_d7_same_origin_two_arg_compat_and_scheme_check():
    """D7: same_origin preserves 2-arg compatibility and enforces scheme when 3rd arg is passed."""
    assert app_mod.same_origin("http://127.0.0.1:8005", "127.0.0.1:8005") is True
    assert app_mod.same_origin("http://evil.example", "127.0.0.1:8005") is False
    assert app_mod.same_origin(None, "127.0.0.1:8005") is False
    assert app_mod.same_origin("http://board.example", "board.example", scheme="https") is False
    assert app_mod.same_origin("https://board.example", "board.example", scheme="https") is True
    assert app_mod.same_origin("https://board.example:443", "board.example", scheme="https") is True
    assert app_mod.same_origin("http://board.example:80", "board.example", scheme="http") is True


# D8: FLOTILLA_PUBLIC_URL, Telegram board_link, and SERVE_ONLY_ENV isolation


def test_d8_config_from_env_and_positional_compat(tmp_path, monkeypatch):
    """D8: Config keeps 6-positional-arg compat; Config.from_env reads FLOTILLA_PUBLIC_URL and FLOTILLA_FORWARDED_ALLOW_IPS."""
    c6 = Config(tmp_path, tmp_path, tmp_path / "h.md", 8005, "127.0.0.1", tmp_path / "dist")
    assert c6.public_url is None
    assert c6.forwarded_allow_ips is None

    monkeypatch.setenv("FLOTILLA_PUBLIC_URL", "https://board.example///")
    monkeypatch.setenv("FLOTILLA_FORWARDED_ALLOW_IPS", "127.0.0.1,10.0.0.0/24")
    c_set = Config.from_env()
    assert c_set.public_url == "https://board.example"
    assert c_set.forwarded_allow_ips == "127.0.0.1,10.0.0.0/24"

    monkeypatch.setenv("FLOTILLA_PUBLIC_URL", "   ")
    monkeypatch.setenv("FLOTILLA_FORWARDED_ALLOW_IPS", "")
    c_blank = Config.from_env()
    assert c_blank.public_url is None
    assert c_blank.forwarded_allow_ips is None


def test_d8_telegram_board_link(tmp_path):
    """D8: board_link uses config.public_url when set (stripping trailing slash), else http://{bind}:{port}."""
    cfg_pub = Config(
        tmp_path, tmp_path, tmp_path / "h.md", 8005, "127.0.0.1", tmp_path / "dist", public_url="https://board.example/"
    )
    assert board_link(cfg_pub, "w1") == "https://board.example/sessions/w1"
    assert board_link(cfg_pub, None) == "https://board.example/"

    for empty_pub in (None, ""):
        cfg_local = Config(
            tmp_path, tmp_path, tmp_path / "h.md", 8005, "127.0.0.1", tmp_path / "dist", public_url=empty_pub
        )
        assert board_link(cfg_local, "w1") == "http://127.0.0.1:8005/sessions/w1"
        assert board_link(cfg_local, None) == "http://127.0.0.1:8005/"


def test_d8_serve_only_env_and_runner_session_env_isolation(tmp_path, monkeypatch):
    """D8: SERVE_ONLY_ENV lists all FLOTILLA_AUTH_* + public/proxy vars, and session_env/runner_env strip them + arbitrary FLOTILLA_AUTH_*."""
    expected_vars = {
        "FLOTILLA_AUTH_MODE",
        "FLOTILLA_AUTH_DISABLED",
        "FLOTILLA_AUTH_METADATA_URL",
        "FLOTILLA_AUTH_CLIENT_ID",
        "FLOTILLA_AUTH_CLIENT_SECRET",
        "FLOTILLA_AUTH_COOKIE_SECRET",
        "FLOTILLA_AUTH_SCOPES",
        "FLOTILLA_AUTH_ALLOWED_USERS",
        "FLOTILLA_AUTH_ALLOWED_GROUPS",
        "FLOTILLA_AUTH_HTTPS_ONLY",
        "FLOTILLA_AUTH_EXPIRES_SEC",
        "FLOTILLA_AUTH_PROXY_USER_HEADER",
        "FLOTILLA_AUTH_PROXY_GROUPS_HEADER",
        "FLOTILLA_AUTH_PROXY_LOGOUT_URL",
        "FLOTILLA_PUBLIC_URL",
        "FLOTILLA_FORWARDED_ALLOW_IPS",
    }
    assert expected_vars <= set(SERVE_ONLY_ENV), expected_vars - set(SERVE_ONLY_ENV)

    all_injected = (*sorted(expected_vars), "FLOTILLA_AUTH_CUSTOM_SECRET")
    for var in all_injected:
        monkeypatch.setenv(var, "super-secret-value")

    s_env = session_env()
    for var in all_injected:
        assert var not in s_env, f"{var} leaked into session_env()"

    board = fold([])
    session = {"id": "sid-1", "dir": str(tmp_path)}
    r_env = runner_env(board, "w1", "sid-1", "claude", session)
    for var in all_injected:
        assert var not in r_env, f"{var} leaked into runner_env()"


# D9: Backwards compatibility for create_app(passwd, dist)


def test_d9_create_app_two_arg_default_local_mode(tmp_path):
    """D9: 2-arg create_app(passwd, dist) defaults to local mode, accepts Basic, writes access.log in passwd.parent."""
    h = AppHarness(tmp_path)
    with h.run_app(two_arg_only=True) as (client, _):
        r401 = client.get("/api/board", headers={"Accept": "*/*"})
        assert r401.status_code == 401
        assert r401.headers.get("www-authenticate") == 'Basic realm="flotilla"'

        me = client.get("/auth/me", headers={"Authorization": _basic_header()})
        assert me.status_code == 200
        assert me.headers["content-type"].startswith("application/json"), me.text[:200]
        assert me.json()["mode"] == "local"
        assert me.json()["authenticated"] is True
        assert (h.state / "access.log").is_file()


# D10: Hypothesis properties — sanitize_next, signed cookies, is_public_auth_path

_CLEAN_SEG = st.text(
    alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"),
    min_size=1,
    max_size=12,
).filter(lambda s: s not in (".", ".."))

_CLEAN_QVAL = st.text(
    alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_="),
    min_size=1,
    max_size=12,
)


@given(
    segs=st.lists(_CLEAN_SEG, min_size=0, max_size=4),
    query=st.none() | st.lists(st.tuples(_CLEAN_QVAL, _CLEAN_QVAL), min_size=1, max_size=3),
    frag=st.none() | _CLEAN_QVAL,
)
def test_d10_prop_sanitize_next_preserves_clean_local_paths(segs, query, frag):
    """D10 (property): clean local relative paths with optional query and fragment round-trip through sanitize_next."""
    path = "/" + "/".join(segs)
    if query is not None:
        path += "?" + "&".join(f"{k}={v}" for k, v in query)
    if frag is not None:
        path += f"#{frag}"
    assert sanitize_next(path) == path


_UNSAFE_NEXT = st.one_of(
    st.just(""),
    st.just(None),
    # Missing leading slash
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/:-.", min_size=1, max_size=20).filter(
        lambda s: not s.startswith("/")
    ),
    # Protocol-relative // (raw or multi-encoded up to 8 passes)
    st.integers(min_value=0, max_value=8).map(
        lambda depth: (lambda s: s)(
            "".join(((lambda x, n: _multi_quote(x, n))("//evil.example/a", depth) if depth > 0 else "//evil.example/a"))
        )
    ),
    # Contains backslash (raw or encoded)
    st.sampled_from(["/\\evil.example", "/foo\\bar", "/%5cevil.example", "/%255cevil"]),
    # Explicit schemes / netlocs
    st.sampled_from(["https://evil.example/a", "http://evil.example", "javascript:alert(1)", "data:text/html,hi"]),
    # Control chars or whitespace
    st.builds(
        lambda prefix, ch, suffix: f"/{prefix}{ch}{suffix}",
        _CLEAN_SEG,
        st.sampled_from([" ", "\t", "\n", "\r", "\x00", "\x0b", "\x1f", "\x7f"]),
        _CLEAN_SEG,
    ),
)


def _multi_quote(text: str, depth: int) -> str:
    out = text
    for _ in range(depth):
        out = quote(out, safe="")
    return out


@given(raw=_UNSAFE_NEXT)
def test_d10_prop_sanitize_next_rejects_unsafe_inputs(raw):
    """D10 (property): empty, non-leading-slash, protocol-relative, backslash, scheme, control/whitespace inputs return '/'."""
    assert sanitize_next(raw) == "/"


def _flip_char(token: str, index: int) -> str:
    """Mutate token[index] by rotating away from its value in a way that alters high bits (never base64 padding noise)."""
    ch = token[index]
    replacement = "A" if ch != "A" else "Q"
    if ch == "Q":
        replacement = "g"
    return token[:index] + replacement + token[index + 1 :]


@given(
    user=st.text(min_size=1, max_size=24),
    mode=st.sampled_from(["local", "oidc"]),
    groups=st.lists(st.text(min_size=1, max_size=12), max_size=4),
    now=st.integers(min_value=1_700_000_000, max_value=2_000_000_000),
    ttl=st.integers(min_value=1, max_value=604_800),
    secret=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_", min_size=32, max_size=64
    ),
    other_secret=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_", min_size=32, max_size=64
    ),
)
def test_d10_prop_signed_cookie_roundtrip_tamper_and_expiry(user, mode, groups, now, ttl, secret, other_secret):
    """D10 (property): sign_cookie/verify_cookie round-trip payload and reject tampered bytes, wrong secret, or now >= exp."""
    payload = {"user": user, "mode": mode, "groups": groups, "exp": now + ttl}
    token = sign_cookie(payload, secret)
    assert verify_cookie(token, secret, now=now) == payload
    assert verify_cookie(token, secret, now=payload["exp"]) is None
    assert verify_cookie(token, secret, now=payload["exp"] + 1) is None

    if other_secret != secret:
        assert verify_cookie(token, other_secret, now=now) is None

    # Flipping a payload byte (start) or signature byte (near end) invalidates the token
    assert verify_cookie(_flip_char(token, 0), secret, now=now) is None
    assert verify_cookie(_flip_char(token, len(token) - 2), secret, now=now) is None


@given(mode=st.sampled_from(["local", "basic", "oidc", "proxy"]), seg=_CLEAN_SEG)
def test_d10_prop_is_public_auth_path(mode, seg):
    """D10 (property): is_public_auth_path allows only active /auth/* endpoints and never /api/*, /assets/*, or SPA paths."""
    assert is_public_auth_path("/auth/me", mode) is True

    # Never public outside /auth/* or with extra path segments
    for never_public in (
        "/",
        f"/{seg}",
        f"/api/{seg}",
        f"/assets/{seg}",
        f"/sessions/{seg}",
        f"/auth/me/{seg}",
        f"/auth/login/{seg}",
        f"/auth/{seg}/extra",
    ):
        assert is_public_auth_path(never_public, mode) is False, (mode, never_public)

    if mode == "local":
        assert is_public_auth_path("/auth/login", mode) is True
        assert is_public_auth_path("/auth/logout", mode) is True
        assert is_public_auth_path("/auth/logged-out", mode) is True
        assert is_public_auth_path("/auth/oidc", mode) is False
        assert is_public_auth_path("/auth/authentik", mode) is False
        assert is_public_auth_path("/auth/callback", mode) is False
    elif mode == "oidc":
        for p in ("/auth/login", "/auth/oidc", "/auth/authentik", "/auth/callback", "/auth/logout", "/auth/logged-out"):
            assert is_public_auth_path(p, mode) is True, p
    elif mode == "basic":
        for p in ("/auth/login", "/auth/oidc", "/auth/authentik", "/auth/callback", "/auth/logout", "/auth/logged-out"):
            assert is_public_auth_path(p, mode) is False, p
    elif mode == "proxy":
        for p in ("/auth/login", "/auth/oidc", "/auth/authentik", "/auth/callback", "/auth/logged-out"):
            assert is_public_auth_path(p, mode) is False, p


# D11: Frontend — handleUnauthorized, uiState, auth.ts, errorReports, LoginView, config

_TS_LOADER_PRELUDE = r"""
const fs = require("fs");
const path = require("path");
const { createRequire } = require("module");
const pkgRequire = createRequire(path.join(NODE_MODULES_DIR, "..", "package.json"));
const ts = pkgRequire("typescript");

function makeLoader(globals, moduleMocks = {}) {
  const cache = new Map();
  function resolveTsFile(fromFile, spec) {
    const base = path.resolve(path.dirname(fromFile), spec);
    for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
      if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
    }
    throw new Error("Cannot resolve " + spec + " from " + fromFile);
  }
  function load(absPath) {
    const key = path.resolve(absPath);
    if (cache.has(key)) return cache.get(key).exports;
    const src = fs.readFileSync(key, "utf8");
    const { outputText } = ts.transpileModule(src, {
      fileName: key,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
        esModuleInterop: true,
      },
    });
    const mod = { exports: {} };
    cache.set(key, mod);
    const localReq = (spec) => {
      if (spec in moduleMocks) return moduleMocks[spec];
      if (spec.endsWith(".css")) return {};
      if (spec.startsWith(".")) return load(resolveTsFile(key, spec));
      return pkgRequire(spec);
    };
    const argNames = ["exports", "require", "module", "__filename", "__dirname", ...Object.keys(globals)];
    const argVals = [mod.exports, localReq, mod, key, path.dirname(key), ...Object.values(globals)];
    const fn = new Function(...argNames, outputText);
    fn(...argVals);
    return mod.exports;
  }
  return { load, pkgRequire };
}
"""


def _run_frontend_node(body: str, args: dict[str, Any] | None = None) -> Any:
    """Transpile and run frontend TypeScript tests in Node, returning parsed last JSON line."""
    assert NODE_MODULES is not None
    script = (
        f"const NODE_MODULES_DIR = {json.dumps(str(NODE_MODULES))};\n"
        f"const FRONTEND_DIR = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + _TS_LOADER_PRELUDE
        + "\n(async () => {\n"
        + body
        + "\n})().catch((e) => { console.error(e && e.stack ? e.stack : String(e)); process.exit(1); });\n"
    )
    proc = subprocess.run(
        ["node", "-e", script], cwd=str(FRONTEND), capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, (
        f"node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout[-1000:]}\nSTDERR:\n{proc.stderr[-1500:]}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


@needs_node
def test_d11_handle_unauthorized_redirect_reload_and_ssr_guard():
    """D11: handleUnauthorized redirects once for safe local login_url, reloads once otherwise, and is SSR-safe."""
    res = _run_frontend_node(
        r"""
        const assigned = [];
        let reloads = 0;
        const win = {
          location: {
            pathname: "/sessions/w1",
            search: "?tab=chat",
            hash: "#top",
            assign(url) { assigned.push(url); },
            reload() { reloads += 1; },
          },
        };
        const { load } = makeLoader({ window: win });
        const http = load(path.join(FRONTEND_DIR, "src/api/http.ts"));
        const resp = new Response(null, { status: 401 });

        // Safe local login_url redirects once with encoded pathname+search+hash
        http.resetUnauthorizedGuard();
        http.handleUnauthorized(resp, { login_url: "/auth/login?next=%2Fapi%2Fboard" });
        http.handleUnauthorized(resp, { login_url: "/auth/login" }); // suppressed by one-shot guard

        // Also accepts /auth/oidc and /auth/authentik after reset
        http.resetUnauthorizedGuard();
        http.handleUnauthorized(resp, { login_url: "/auth/oidc" });
        http.resetUnauthorizedGuard();
        http.handleUnauthorized(resp, { login_url: "/auth/authentik" });

        // Unsafe URLs and missing body fall back to reload() once
        for (const bad of [
          { login_url: "https://evil.example/auth/login" },
          { login_url: "//evil.example/auth/login" },
          { login_url: "/api/board" },
          { login_url: "javascript:alert(1)" },
          {},
          null,
        ]) {
          http.resetUnauthorizedGuard();
          http.handleUnauthorized(resp, bad);
          http.handleUnauthorized(resp, bad); // second call suppressed
        }

        // SSR guard (window undefined) does not throw
        const { load: loadSsr } = makeLoader({ window: undefined });
        const httpSsr = loadSsr(path.join(FRONTEND_DIR, "src/api/http.ts"));
        httpSsr.resetUnauthorizedGuard();
        httpSsr.handleUnauthorized(resp, { login_url: "/auth/login" });

        console.log(JSON.stringify({ assigned, reloads }));
        """
    )
    expected_next = quote("/sessions/w1?tab=chat#top", safe="")
    assert res["assigned"] == [
        f"/auth/login?next={expected_next}",
        f"/auth/oidc?next={expected_next}",
        f"/auth/authentik?next={expected_next}",
    ]
    assert res["reloads"] == 6


@needs_node
def test_d11_handle_unauthorized_skips_redirect_on_auth_paths():
    """D11: handleUnauthorized does not assign or reload when window.location.pathname is already on an auth login path."""
    res = _run_frontend_node(
        r"""
        const assigned = [];
        let reloads = 0;
        const win = {
          location: {
            pathname: "/auth/login",
            search: "?next=%2F",
            hash: "",
            assign(url) { assigned.push(url); },
            reload() { reloads += 1; },
          },
        };
        const { load } = makeLoader({ window: win });
        const http = load(path.join(FRONTEND_DIR, "src/api/http.ts"));
        const resp = new Response(null, { status: 401 });

        for (const authPath of ["/auth/login", "/auth/oidc", "/auth/authentik"]) {
          win.location.pathname = authPath;
          http.resetUnauthorizedGuard();
          http.handleUnauthorized(resp, { login_url: "/auth/login" });
          http.resetUnauthorizedGuard();
          http.handleUnauthorized(resp, { login_url: "/auth/login?next=%2F" });
        }

        console.log(JSON.stringify({ assigned, reloads }));
        """
    )
    assert res["assigned"] == []
    assert res["reloads"] == 0


@needs_node
def test_d11_http_request_and_ui_state_401_handling():
    """D11: http.ts:request() and uiState.ts:fetchUiState()/saveUiState() send same-origin+Accept:JSON and call handleUnauthorized on 401."""
    res = _run_frontend_node(
        r"""
        const assigned = [];
        const fetchCalls = [];
        const win = {
          location: {
            pathname: "/board",
            search: "",
            hash: "",
            assign(url) { assigned.push(url); },
            reload() {},
          },
          addEventListener() {},
        };
        const fakeFetch = async (url, init) => {
          fetchCalls.push({ url, init: { method: init?.method || "GET", credentials: init?.credentials, headers: init?.headers } });
          return new Response(JSON.stringify({ detail: "Authentication required", login_url: "/auth/login" }), {
            status: 401,
            statusText: "Unauthorized",
            headers: { "Content-Type": "application/json" },
          });
        };
        const { load } = makeLoader({ window: win, document: undefined, fetch: fakeFetch });
        const http = load(path.join(FRONTEND_DIR, "src/api/http.ts"));
        const uiState = load(path.join(FRONTEND_DIR, "src/app/uiState.ts"));

        // 1. http.getJSON 401 -> handleUnauthorized + ApiError(401, 'login required')
        http.resetUnauthorizedGuard();
        let httpErr = null;
        try {
          await http.getJSON("/api/board", new AbortController().signal);
        } catch (e) {
          httpErr = { name: e.name, status: e.status, message: e.message };
        }
        const assignedAfterHttp = [...assigned];

        // 2. uiState.fetchUiState 401 -> handleUnauthorized + UiStateHttpError(401, ...)
        http.resetUnauthorizedGuard();
        let uiErr = null;
        try {
          await uiState.fetchUiState(new AbortController().signal);
        } catch (e) {
          uiErr = { status: e.status, message: e.message };
        }
        const assignedAfterFetchUi = [...assigned];

        // 3. uiState PUT (saveUiState via applyRemoteUiState + setSharedValue + flushUiState)
        http.resetUnauthorizedGuard();
        uiState.applyRemoteUiState({ thinking: "off" }, undefined, { thinking: 1 });
        uiState.setSharedValue("thinking", "full");
        await uiState.flushUiState();
        const assignedAfterSaveUi = [...assigned];

        console.log(JSON.stringify({
          httpErr,
          uiErr,
          assignedAfterHttp,
          assignedAfterFetchUi,
          assignedAfterSaveUi,
          fetchCalls,
        }));
        """
    )
    assert res["httpErr"] == {"name": "ApiError", "status": 401, "message": "login required"}
    assert res["assignedAfterHttp"] == ["/auth/login?next=%2Fboard"]
    assert res["uiErr"]["status"] == 401
    assert res["assignedAfterFetchUi"] == ["/auth/login?next=%2Fboard", "/auth/login?next=%2Fboard"]
    assert len(res["assignedAfterSaveUi"]) == 3
    # Verify credentials and Accept headers on both GET and PUT /api/ui-state
    ui_calls = [c for c in res["fetchCalls"] if c["url"] == "/api/ui-state"]
    assert len(ui_calls) >= 2
    for call in ui_calls:
        assert call["init"]["credentials"] == "same-origin", call
        hdrs = {k.lower(): v for k, v in (call["init"]["headers"] or {}).items()}
        assert "application/json" in hdrs.get("accept", ""), call


@needs_node
def test_d11_auth_ts_helpers_and_error_reports_401():
    """D11: auth.ts fetchAuthMe/loginLocal/logoutAuth work over fetch; errorReports sends Accept:JSON and ignores 401."""
    res = _run_frontend_node(
        r"""
        const calls = [];
        let redirected = 0;
        const win = {
          location: {
            href: "http://localhost/sessions/w1",
            assign() { redirected += 1; },
            reload() { redirected += 1; },
          },
          addEventListener() {},
        };
        const fakeFetch = async (url, init) => {
          calls.push({ url, method: init?.method || "GET", credentials: init?.credentials, headers: init?.headers, body: init?.body });
          if (url === "/auth/me") {
            return new Response(JSON.stringify({ authenticated: true, mode: "local", user: "flotilla", login_url: "/auth/login", logout_url: "/auth/logout" }), { status: 200 });
          }
          if (url === "/auth/login") {
            return new Response(JSON.stringify({ authenticated: true, user: "flotilla", next: "/sessions/w1" }), { status: 200 });
          }
          if (url === "/auth/logout") {
            return new Response(JSON.stringify({ ok: true, redirect_url: "/auth/login" }), { status: 200 });
          }
          if (url === "/api/client-errors") {
            return new Response(JSON.stringify({ detail: "Authentication required" }), { status: 401 });
          }
          return new Response("not found", { status: 404 });
        };
        const { load } = makeLoader({ window: win, navigator: { userAgent: "test-agent" }, fetch: fakeFetch });
        const auth = load(path.join(FRONTEND_DIR, "src/api/auth.ts"));
        const errRep = load(path.join(FRONTEND_DIR, "src/ui/errorReports.ts"));

        const me = await auth.fetchAuthMe();
        const loggedIn = await auth.loginLocal("flotilla", "pw", "/sessions/w1");
        const loggedOut = await auth.logoutAuth();
        errRep.reportError({ message: "boom", stack: null });
        await new Promise((r) => setImmediate(r));

        console.log(JSON.stringify({ me, loggedIn, loggedOut, calls, redirected }));
        """
    )
    assert res["me"] == {
        "authenticated": True,
        "mode": "local",
        "user": "flotilla",
        "login_url": "/auth/login",
        "logout_url": "/auth/logout",
    }
    assert res["loggedIn"] == {"authenticated": True, "user": "flotilla", "next": "/sessions/w1"}
    assert res["loggedOut"] == {"ok": True, "redirect_url": "/auth/login"}
    assert res["redirected"] == 0

    err_calls = [c for c in res["calls"] if c["url"] == "/api/client-errors"]
    assert len(err_calls) == 1
    assert err_calls[0]["credentials"] == "same-origin"
    err_hdrs = {k.lower(): v for k, v in (err_calls[0]["headers"] or {}).items()}
    assert "application/json" in err_hdrs.get("accept", "")


@needs_node
def test_d11_login_view_renders_local_and_oidc_modes():
    """D11: LoginView renders local password form (autocomplete username/current-password, error) and oidc sign-in button."""
    res = _run_frontend_node(
        r"""
        const { load, pkgRequire } = makeLoader({ window: undefined });
        const React = pkgRequire("react");
        const { renderToStaticMarkup } = pkgRequire("react-dom/server");
        const { LoginView } = load(path.join(FRONTEND_DIR, "src/app/LoginView.tsx"));

        const localHtml = renderToStaticMarkup(
          React.createElement(LoginView, {
            mode: "local",
            next: "/sessions/w1",
            initialError: "Invalid username or password",
          })
        );
        const oidcHtml = renderToStaticMarkup(
          React.createElement(LoginView, {
            mode: "oidc",
            loginUrl: "/auth/login",
            next: "/sessions/w1",
            initialError: "Access denied",
          })
        );
        console.log(JSON.stringify({ localHtml, oidcHtml }));
        """
    )
    local_html = res["localHtml"]
    assert 'autocomplete="username"' in local_html.lower()
    assert 'autocomplete="current-password"' in local_html.lower()
    assert "flotilla" in local_html
    assert "Invalid username or password" in local_html

    oidc_html = res["oidcHtml"]
    assert ("/auth/login" in oidc_html) or ("sign in" in oidc_html.lower()), oidc_html
    assert "Access denied" in oidc_html


@needs_node
def test_d11_auth_provider_renders_children():
    """D11: AuthProvider and useAuth render children cleanly without throwing."""
    res = _run_frontend_node(
        r"""
        const { load, pkgRequire } = makeLoader({ window: undefined });
        const React = pkgRequire("react");
        const { renderToStaticMarkup } = pkgRequire("react-dom/server");
        const { AuthProvider, useAuth } = load(path.join(FRONTEND_DIR, "src/app/auth.tsx"));

        function Probe() {
          const ctx = useAuth();
          return React.createElement("span", null, ctx.auth === null ? "loading" : ctx.auth.mode);
        }
        const html = renderToStaticMarkup(
          React.createElement(AuthProvider, null, React.createElement(Probe))
        );
        console.log(JSON.stringify({ html }));
        """
    )
    assert res["html"] == "<span>loading</span>"


def test_d11_frontend_vite_proxy_dev_mock_and_index_prefetch():
    """D11: vite.config.ts proxies /auth, dev/mock.ts serves /auth/{me,login,logout}, index.html keeps Accept:JSON."""
    index_html = (FRONTEND / "index.html").read_text()
    assert "credentials: 'same-origin'" in index_html
    assert "Accept: 'application/json'" in index_html
    assert "response.ok ? response.json() : null" in index_html

    vite_cfg = (FRONTEND / "vite.config.ts").read_text()
    assert "'/auth'" in vite_cfg or '"/auth"' in vite_cfg, "vite.config.ts must proxy /auth"

    mock_ts = (FRONTEND / "dev" / "mock.ts").read_text()
    for route in ("/auth/me", "/auth/login", "/auth/logout"):
        assert route in mock_ts, f"dev/mock.ts missing {route}"


# D12: Docs and public-release cleanliness


def test_d12_no_private_deps_or_company_strings():
    """D12: no private PyPI indexes, and no local paths in auth/config files."""
    pyproject = (REPO / "pyproject.toml").read_text()
    assert "httpx2" in pyproject
    assert "pyjwt[crypto]" in pyproject
    assert "tool.uv.index" not in pyproject

    files = [
        REPO / "pyproject.toml",
        REPO / "flotilla" / "safety" / "auth.py",
        REPO / "flotilla" / "app.py",
        REPO / "flotilla" / "safety" / "telegram_commands.py",
        FRONTEND / "src" / "api" / "http.ts",
        FRONTEND / "src" / "api" / "auth.ts",
        FRONTEND / "src" / "app" / "auth.tsx",
        FRONTEND / "src" / "app" / "LoginView.tsx",
    ]
    home_path_re = re.compile(r"/home/[a-z0-9._-]+/", re.IGNORECASE)
    forbidden = re.compile(r"example-private|private\.invalid|192\.0\.2\.|/home/[a-z0-9._-]+/", re.IGNORECASE)
    for path in files:
        text = path.read_text()
        match = forbidden.search(text)
        assert match is None, f"forbidden string {match.group(0)!r} found in {path.relative_to(REPO)}"
    assert home_path_re.search(Path(__file__).read_text()) is None


def test_d12_docs_document_auth_modes_routes_and_env_vars():
    """D12: docs/behaviour.md, docs/api.md, docs/design.md, README.md, and docs/roadmap.md cover the auth rework."""
    api_doc = (REPO / "docs" / "api.md").read_text()
    for route in ("/auth/me", "/auth/login", "/auth/logout", "/auth/callback"):
        assert route in api_doc, f"docs/api.md missing {route}"

    combined = "\n".join(
        (REPO / rel).read_text()
        for rel in ("docs/behaviour.md", "docs/api.md", "docs/design.md", "README.md", "docs/roadmap.md")
    )
    for token in (
        "FLOTILLA_AUTH_MODE",
        "FLOTILLA_AUTH_METADATA_URL",
        "FLOTILLA_AUTH_CLIENT_ID",
        "FLOTILLA_AUTH_COOKIE_SECRET",
        "FLOTILLA_AUTH_PROXY_USER_HEADER",
        "FLOTILLA_PUBLIC_URL",
        "FLOTILLA_FORWARDED_ALLOW_IPS",
        "oidc",
        "proxy",
    ):
        assert token in combined, f"docs missing {token}"


@pytest.mark.parametrize("mode", ["local", "basic", "oidc", "proxy"])
def test_public_pwa_assets_bypass_auth_without_spa_fallback(tmp_path, mode):
    """Static PWA manifest and icons are public on GET/HEAD across all auth modes, never leaking index.html."""
    h = AppHarness(tmp_path)
    pwa_files = {
        "/manifest.json": b'{"name":"flotilla"}\n',
        "/icon-192.png": b"\x89PNG\r\n\x1a\n192",
        "/icon-512.png": b"\x89PNG\r\n\x1a\n512",
        "/favicon.svg": b"<svg></svg>\n",
    }
    for rel, content in pwa_files.items():
        (h.dist / rel.lstrip("/")).write_bytes(content)

    if mode == "local":
        ctx = h.run_app(auth=password_auth(h, "local"))
        auth_headers = {"Authorization": _basic_header()}
    elif mode == "basic":
        ctx = h.run_app(auth=password_auth(h, "basic"))
        auth_headers = {"Authorization": _basic_header()}
    elif mode == "oidc":
        oidc_cfg = AuthConfig(
            mode="oidc",
            cookie_secret=VALID_SECRET,
            metadata_url=FakeOIDCProvider.METADATA_URL,
            client_id="flotilla-client",
        )
        ctx = h.run_app(auth=oidc_cfg)
        auth_headers = None
    else:
        ctx = h.proxy(AuthConfig(mode="proxy", forwarded_allow_ips="127.0.0.1,10.0.0.0/24"))
        auth_headers = {"X-authentik-username": "alice"}

    with ctx as (client, _):
        for path, expected in pwa_files.items():
            for method in ("GET", "HEAD"):
                r = client.request(method, path, follow_redirects=False)
                assert r.status_code == 200, (mode, method, path, r.status_code)
                if method == "GET":
                    assert r.content == expected
                else:
                    assert r.content == b""
            # Unsafe methods on PWA paths still require auth
            post_r = client.post(path, follow_redirects=False)
            assert post_r.status_code == 401, (mode, path, post_r.status_code)

        # App shell, built assets, and API still require auth
        for protected in ("/", "/index.html", "/assets/app.js", "/api/board"):
            r = client.get(protected, headers={"Accept": "*/*"}, follow_redirects=False)
            assert r.status_code == 401, (mode, protected, r.status_code)

        # Deleting or symlinking a PWA file to index.html must never leak index.html
        (h.dist / "manifest.json").unlink()
        unauth = client.get("/manifest.json", headers={"Accept": "*/*"}, follow_redirects=False)
        assert unauth.status_code == 401, (mode, unauth.status_code)
        assert h.index_html not in unauth.text
        (h.dist / "manifest.json").symlink_to(h.dist / "index.html")
        symlink_unauth = client.get("/manifest.json", headers={"Accept": "*/*"}, follow_redirects=False)
        assert symlink_unauth.status_code == 401, (mode, symlink_unauth.status_code)
        assert h.index_html not in symlink_unauth.text
        (h.dist / "manifest.json").unlink()
        if mode == "oidc":
            token = sign_cookie(
                {"sub": "u1", "user": "alice", "mode": "oidc", "exp": time.time() + 3600},
                VALID_SECRET,
            )
            _set_only_cookie(client, SESSION_COOKIE, token)
            authed = client.get("/manifest.json", follow_redirects=False)
        else:
            authed = client.get("/manifest.json", headers=auth_headers, follow_redirects=False)
        assert authed.status_code == 404, (mode, authed.status_code)
        assert h.index_html not in authed.text
