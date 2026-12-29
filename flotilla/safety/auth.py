"""Authentication configuration, password hashing, signed cookies, OIDC, and proxy trust."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import time
from collections.abc import Collection, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx2
import jwt

SCRYPT = {"n": 2**14, "r": 8, "p": 1}

AuthMode = Literal["local", "basic", "oidc", "proxy"]
SESSION_COOKIE = "flotilla_session"
OIDC_TX_COOKIE = "flotilla_oidc_tx"
DEFAULT_EXPIRES_SEC = 604800
DEFAULT_OIDC_SCOPES = "openid profile email"
DEFAULT_PROXY_USER_HEADER = "X-authentik-username"
DEFAULT_PROXY_GROUPS_HEADER = "X-authentik-groups"

ALLOWED_OIDC_ALGS: tuple[str, ...] = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
    "EdDSA",
)

_TRUTHY = frozenset({"true", "1", "yes", "on"})
_FALSY = frozenset({"false", "0", "no", "off"})
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_CACHE_TTL_SEC = 300.0
_LOCAL_PATHS = frozenset(
    {"/auth/me", "/auth/login", "/auth/logout", "/auth/logged-out"}
)
_PUBLIC_AUTH_PATHS: dict[AuthMode, frozenset[str]] = {
    "basic": frozenset({"/auth/me"}),
    "local": _LOCAL_PATHS,
    "oidc": _LOCAL_PATHS | {"/auth/oidc", "/auth/authentik", "/auth/callback"},
    "proxy": frozenset({"/auth/me", "/auth/logout"}),
}
PUBLIC_PWA_PATHS: frozenset[str] = frozenset(
    {"/manifest.json", "/icon-192.png", "/icon-512.png", "/favicon.svg"}
)


class AuthConfigError(ValueError):
    """Raised when authentication configuration is invalid or insecure."""


class OIDCProviderUnavailable(Exception):
    """Raised when the OIDC provider cannot be reached or returns a server error."""


class OIDCAuthError(Exception):
    """Raised when OIDC authentication fails validation."""


@dataclass(frozen=True)
class AuthConfig:
    """Resolved authentication configuration for flotilla serve."""

    mode: AuthMode
    passwd: Path | None = None
    state_dir: Path | None = None
    cookie_secret: str | None = None
    https_only: bool | None = None
    expires_sec: int = DEFAULT_EXPIRES_SEC
    public_url: str | None = None
    forwarded_allow_ips: str | None = None
    metadata_url: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    scopes: str = DEFAULT_OIDC_SCOPES
    allowed_users: tuple[str, ...] = ()
    allowed_groups: tuple[str, ...] = ()
    proxy_user_header: str = DEFAULT_PROXY_USER_HEADER
    proxy_groups_header: str = DEFAULT_PROXY_GROUPS_HEADER
    proxy_logout_url: str | None = None


def scrypt(password: str, salt: bytes) -> bytes:
    """Return the scrypt hash of the password with this salt."""
    return hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)


def hash_password(password: str) -> str:
    """Return a salted scrypt hash line for the password."""
    salt = os.urandom(16)
    return f"scrypt${salt.hex()}${scrypt(password, salt).hex()}"


def passwd_fingerprint(stored: str) -> str:
    """Return a short SHA-256 fingerprint of a stored passwd line."""
    return hashlib.sha256(stored.strip().encode("utf-8")).hexdigest()[:16]


def check_password(username: str, password: str, stored: str) -> bool:
    """Return whether username and password match user flotilla and the stored hash."""
    try:
        _, salt, expected = stored.strip().split("$")
        salt_bytes = bytes.fromhex(salt)
    except ValueError:
        return False
    digest = scrypt(password, salt_bytes).hex()
    user_ok = hmac.compare_digest(username, "flotilla")
    pass_ok = hmac.compare_digest(digest, expected)
    return user_ok and pass_ok


def check_basic(header: str | None, stored: str) -> bool:
    """Return whether an HTTP Basic Authorization header matches user flotilla and the stored hash."""
    if header is None or not header.startswith("Basic "):
        return False
    try:
        raw = base64.b64decode(header[6:], validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return False
    user, sep, password = raw.partition(":")
    return bool(sep) and check_password(user, password, stored)


def sanitize_next(raw: str | None) -> str:
    """Check the original local path and up to eight layers of percent encoding."""
    if not raw or not isinstance(raw, str) or any(ch.isspace() for ch in raw):
        return "/"
    path = raw
    for depth in range(9):
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            return "/"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
            return "/"
        try:
            parsed = urlsplit(path)
        except ValueError:
            return "/"
        if (
            parsed.scheme
            or parsed.netloc
            or not parsed.path.startswith("/")
            or parsed.path.startswith("//")
        ):
            return "/"
        if depth == 8:
            break
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    return raw


def _b64url_encode(data: bytes) -> str:
    """Return URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _signature(body: str, secret: str) -> str:
    """Sign the exact ASCII body stored in the cookie."""
    return _b64url_encode(
        hmac.new(secret.encode(), body.encode("ascii"), hashlib.sha256).digest()
    )


def sign_cookie(payload: dict[str, Any], secret: str) -> str:
    """Return an HMAC-SHA256 signed cookie token for payload."""
    body = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    )
    return f"{body}.{_signature(body, secret)}"


def verify_cookie(
    token: str | None, secret: str, *, now: float | None = None
) -> dict[str, Any] | None:
    """Verify an HMAC-SHA256 signed cookie token and its exp claim."""
    if not token or not secret or not isinstance(token, str):
        return None
    body, sep, sig = token.partition(".")
    if not sep or not body or not sig or "." in sig:
        return None
    if (
        not body.isascii()
        or not sig.isascii()
        or not hmac.compare_digest(sig, _signature(body, secret))
    ):
        return None
    try:
        padded = body + "=" * (-len(body) % 4)
        data = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        )
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    exp = data.get("exp") if isinstance(data, dict) else None
    if (
        isinstance(exp, bool)
        or not isinstance(exp, (int, float))
        or not math.isfinite(exp)
    ):
        return None
    current = time.time() if now is None else now
    return None if current >= exp else data


def validate_cookie_secret(
    secret: str, name: str = "FLOTILLA_AUTH_COOKIE_SECRET"
) -> str:
    """Validate that a cookie signing secret meets minimum length and entropy requirements."""
    non_ws = "".join(ch for ch in secret if not ch.isspace())
    if len(non_ws) < 32 or len(set(non_ws)) < 8:
        raise AuthConfigError(
            f"{name} must contain at least 32 non-whitespace characters and at least 8 distinct characters"
        )
    return secret.strip()


def load_or_create_cookie_secret(state_dir: Path) -> str:
    """Load or atomically create a 0600 cookie signing secret under state_dir."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "auth_cookie_secret"
    if not path.exists():
        secret = secrets.token_hex(32)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{secret}\n")
            os.chmod(path, 0o600)
            return secret
    existing = path.read_text(encoding="utf-8").strip()
    return validate_cookie_secret(existing, str(path))


TrustedProxies = tuple[
    tuple[IPv4Address | IPv6Address, ...], tuple[IPv4Network | IPv6Network, ...]
]


def parse_trusted_proxies(raw: str) -> TrustedProxies:
    """Parse an explicit CSV list of trusted proxy IPs and CIDRs."""
    if not isinstance(raw, str) or not raw.strip():
        raise AuthConfigError(
            "FLOTILLA_FORWARDED_ALLOW_IPS must be a non-empty comma-separated list of IP addresses or CIDRs"
        )
    addresses: list[IPv4Address | IPv6Address] = []
    networks: list[IPv4Network | IPv6Network] = []
    for item in map(str.strip, raw.split(",")):
        if not item:
            raise AuthConfigError(
                "FLOTILLA_FORWARDED_ALLOW_IPS contains an empty entry"
            )
        if item == "*":
            raise AuthConfigError(
                "wildcard '*' is not allowed in FLOTILLA_FORWARDED_ALLOW_IPS"
            )
        try:
            if "/" in item:
                networks.append(ipaddress.ip_network(item, strict=True))
            else:
                addresses.append(ipaddress.ip_address(item))
        except ValueError as exc:
            kind = "CIDR" if "/" in item else "IP address"
            raise AuthConfigError(
                f"invalid {kind} in FLOTILLA_FORWARDED_ALLOW_IPS: {item!r}"
            ) from exc
    return tuple(addresses), tuple(networks)


def is_trusted_peer(host: str | None, proxies: TrustedProxies) -> bool:
    """Return whether direct TCP peer host matches any trusted proxy IP or CIDR."""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    addresses, networks = proxies
    candidates: list[IPv4Address | IPv6Address] = [ip]
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        candidates.append(ip.ipv4_mapped)
    return any(
        cand in addresses or any(cand in net for net in networks) for cand in candidates
    )


def is_public_auth_path(path: str, mode: AuthMode) -> bool:
    """Return whether path is a public /auth/* route active in mode."""
    return path in _PUBLIC_AUTH_PATHS.get(mode, frozenset())


def check_allowlists(
    config: AuthConfig,
    *,
    username: str | None = None,
    email: str | None = None,
    sub: str | None = None,
    groups: Collection[str] = (),
) -> bool:
    """Return whether the identity satisfies configured allowed_users and allowed_groups."""
    if config.allowed_users:
        names = {value.strip() for value in (username, sub) if value and value.strip()}
        address = email.strip().lower() if email else ""
        if not any(
            user in names or (address and user.lower() == address)
            for user in config.allowed_users
        ):
            return False
    if not config.allowed_groups:
        return True
    user_groups = {g.strip() for g in groups if isinstance(g, str) and g.strip()}
    return not user_groups.isdisjoint(config.allowed_groups)


def _validate_http_url(raw: str, name: str, *, allow_local: bool = False) -> str:
    """Validate an http(s) URL with non-empty host and no control characters."""
    val = raw.strip()
    if allow_local and val.startswith("/"):
        if sanitize_next(val) != val:
            raise AuthConfigError(f"{name} is not a safe local path: {raw!r}")
        return val
    if not val or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in val):
        raise AuthConfigError(f"{name} must be a valid http(s) URL")
    try:
        parsed = urlsplit(val)
    except ValueError as exc:
        raise AuthConfigError(f"{name} must be a valid http(s) URL") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or not parsed.hostname
    ):
        raise AuthConfigError(f"{name} must use http:// or https:// with a host")
    return val


def auth_mode_from_env(source: Mapping[str, str], *, validate=True) -> tuple[str, str]:
    """Resolve mode and metadata, allowing the offline doctor to ignore invalid booleans."""
    disabled = _boolean(source, "FLOTILLA_AUTH_DISABLED", validate=validate)
    metadata = (source.get("FLOTILLA_AUTH_METADATA_URL") or "").strip()
    mode = (source.get("FLOTILLA_AUTH_MODE") or "").strip().lower() or (
        "oidc" if metadata else "local"
    )
    return ("local" if disabled and mode == "oidc" else mode), metadata


def _boolean(source: Mapping[str, str], key: str, *, validate=True) -> bool | None:
    """Parse an optional boolean setting, rejecting unknown values by default."""
    raw = source.get(key)
    value = (raw or "").strip().lower()
    if not value:
        return None
    if validate and value not in _TRUTHY and value not in _FALSY:
        raise AuthConfigError(
            f"{key} must be a boolean (true/false/1/0/yes/no/on/off), got {raw!r}"
        )
    return value in _TRUTHY


def auth_config_from_env(
    env: Mapping[str, str] | None = None,
    *,
    passwd: Path | None = None,
    state_dir: Path | None = None,
    public_url: str | None = None,
    forwarded_allow_ips: str | None = None,
) -> AuthConfig:
    """Resolve and validate AuthConfig from FLOTILLA_AUTH_* environment variables."""
    source = os.environ if env is None else env

    def setting(key: str, override: str | None = None) -> str:
        value = source.get(key) if override is None else override
        return (value or "").strip()

    def required(key, value):
        """Check mandatory OIDC fields in validation order."""
        if not value:
            raise AuthConfigError(f"{key} is required in oidc mode")
        return value

    def csv(key: str) -> tuple[str, ...]:
        return tuple(filter(None, map(str.strip, setting(key).split(","))))

    def proxy_header(key: str, default: str, *, optional: bool = False) -> str:
        if key not in source:
            return default
        value = source[key].strip()
        if (value or not optional) and not _HEADER_NAME_RE.match(value):
            qualifier = "" if optional else "non-empty "
            raise AuthConfigError(f"{key} must be a valid {qualifier}HTTP header name")
        return value

    mode, metadata = auth_mode_from_env(source)
    https_only = _boolean(source, "FLOTILLA_AUTH_HTTPS_ONLY")
    raw_expires = setting("FLOTILLA_AUTH_EXPIRES_SEC")
    try:
        expires = int(raw_expires) if raw_expires else DEFAULT_EXPIRES_SEC
    except ValueError as exc:
        raise AuthConfigError(
            f"FLOTILLA_AUTH_EXPIRES_SEC must be a positive integer, got {raw_expires!r}"
        ) from exc
    if expires <= 0:
        raise AuthConfigError(
            f"FLOTILLA_AUTH_EXPIRES_SEC must be greater than 0, got {expires}"
        )

    public = setting("FLOTILLA_PUBLIC_URL", public_url)
    if public:
        public = _validate_http_url(public, "FLOTILLA_PUBLIC_URL").rstrip("/")
    forwarded = setting("FLOTILLA_FORWARDED_ALLOW_IPS", forwarded_allow_ips)
    if forwarded:
        parse_trusted_proxies(forwarded)

    if mode not in ("local", "basic", "oidc", "proxy"):
        raise AuthConfigError(
            f"unknown FLOTILLA_AUTH_MODE: {mode!r}; expected local, basic, oidc, or proxy"
        )

    users = csv("FLOTILLA_AUTH_ALLOWED_USERS")
    groups = csv("FLOTILLA_AUTH_ALLOWED_GROUPS")
    secret = setting("FLOTILLA_AUTH_COOKIE_SECRET")
    options: dict[str, Any] = {}
    if mode == "oidc":
        key = "FLOTILLA_AUTH_METADATA_URL"
        metadata = _validate_http_url(required(key, metadata), key)
        key = "FLOTILLA_AUTH_CLIENT_ID"
        options["client_id"] = required(key, setting(key))
        options["client_secret"] = setting("FLOTILLA_AUTH_CLIENT_SECRET") or None
        options["cookie_secret"] = validate_cookie_secret(
            required("FLOTILLA_AUTH_COOKIE_SECRET", secret)
        )
        scopes = setting("FLOTILLA_AUTH_SCOPES").split()
        if scopes and "openid" not in scopes:
            raise AuthConfigError("FLOTILLA_AUTH_SCOPES must include 'openid'")
        options["scopes"] = " ".join(scopes) or DEFAULT_OIDC_SCOPES + (
            " groups" if groups else ""
        )
    elif mode == "local" and secret:
        options["cookie_secret"] = validate_cookie_secret(secret)
    elif mode == "proxy":
        if not forwarded:
            parse_trusted_proxies("")
        options["proxy_user_header"] = proxy_header(
            "FLOTILLA_AUTH_PROXY_USER_HEADER", DEFAULT_PROXY_USER_HEADER
        )
        options["proxy_groups_header"] = proxy_header(
            "FLOTILLA_AUTH_PROXY_GROUPS_HEADER",
            DEFAULT_PROXY_GROUPS_HEADER,
            optional=True,
        )
        if logout := setting("FLOTILLA_AUTH_PROXY_LOGOUT_URL"):
            options["proxy_logout_url"] = _validate_http_url(
                logout, "FLOTILLA_AUTH_PROXY_LOGOUT_URL", allow_local=True
            )

    return AuthConfig(
        mode=mode,
        passwd=passwd,
        state_dir=state_dir,
        https_only=https_only,
        expires_sec=expires,
        public_url=public or None,
        forwarded_allow_ips=forwarded or None,
        metadata_url=metadata or None,
        allowed_users=users,
        allowed_groups=groups,
        **options,
    )


def pkce_challenge(verifier: str) -> str:
    """Return the RFC 7636 S256 code challenge for verifier."""
    return _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())


def build_authorize_url(authorization_endpoint: str, params: Mapping[str, str]) -> str:
    """Return authorization_endpoint with OIDC query parameters appended."""
    parts = urlsplit(authorization_endpoint)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.extend(params.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def _matches(value: Any, expected: str) -> bool:
    """Compare a string claim in constant time."""
    return isinstance(value, str) and hmac.compare_digest(value, expected)


class OIDCClient:
    """Provider-neutral OIDC discovery, JWKS cache, token exchange, and ID-token verifier."""

    def __init__(
        self, config: AuthConfig, *, http_client: httpx2.AsyncClient | None = None
    ) -> None:
        self.config = config
        self._http_client = http_client
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    async def _request(
        self,
        name: str,
        url: str,
        *,
        data: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx2.Response:
        """Use the injected client or a short-lived client for a provider request."""

        try:
            context = (
                nullcontext(self._http_client)
                if self._http_client is not None
                else httpx2.AsyncClient(timeout=10.0)
            )
            async with context as client:
                if data is not None:
                    resp = await client.post(url, data=data)
                else:
                    resp = await client.get(url, headers=headers)
        except httpx2.HTTPError as exc:
            raise OIDCProviderUnavailable(str(exc)) from exc

        # Discovery and JWKS require success. Other endpoints handle 4xx locally.
        if resp.status_code >= 500 or (
            name in ("discovery", "JWKS") and resp.status_code != 200
        ):
            raise OIDCProviderUnavailable(
                f"{name} endpoint returned HTTP {resp.status_code}"
            )
        return resp

    async def _document(
        self, name: str, url: str | None, refresh: bool = False
    ) -> dict[str, Any]:
        """Cache each validated provider document, coalescing concurrent cache misses."""

        def cached() -> dict[str, Any] | None:
            now = time.monotonic()
            entry = self._cache.get(name)
            if not refresh and entry and now - entry[0] < _CACHE_TTL_SEC:
                return entry[1]
            return None

        if (doc := cached()) is not None:
            return doc
        async with self._lock:
            if (doc := cached()) is not None:
                return doc
            assert url is not None
            resp = await self._request(name, url)
            try:
                data = resp.json()
            except ValueError as exc:
                label = "discovery metadata" if name == "discovery" else "JWKS response"
                raise OIDCProviderUnavailable(f"{label} is not valid JSON") from exc
            if name == "discovery":
                if not isinstance(data, dict):
                    raise OIDCProviderUnavailable(
                        "discovery metadata must be a JSON object"
                    )
                for key in (
                    "issuer",
                    "authorization_endpoint",
                    "token_endpoint",
                    "jwks_uri",
                ):
                    if not isinstance(data.get(key), str) or not data[key]:
                        raise OIDCProviderUnavailable(
                            f"discovery metadata missing {key}"
                        )
            elif not isinstance(data, dict) or not isinstance(data.get("keys"), list):
                raise OIDCProviderUnavailable("JWKS response missing keys list")
            self._cache[name] = time.monotonic(), data
            return data

    async def get_metadata(self) -> dict[str, Any]:
        """Return cached OIDC discovery metadata."""
        return await self._document("discovery", self.config.metadata_url)

    async def exchange_code(
        self,
        metadata: Mapping[str, Any],
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        """Exchange an authorization code and PKCE verifier at the token endpoint."""
        assert self.config.client_id is not None
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self.config.client_id,
            "code_verifier": code_verifier,
        }
        if self.config.client_secret:
            form["client_secret"] = self.config.client_secret
        resp = await self._request("token", metadata["token_endpoint"], data=form)
        if resp.status_code != 200:
            raise OIDCAuthError("token exchange failed")
        try:
            data = resp.json()
        except ValueError as exc:
            raise OIDCAuthError("token endpoint returned invalid JSON") from exc
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id_token"), str)
            or not data["id_token"]
        ):
            raise OIDCAuthError("token response missing id_token")
        return data

    async def _signing_keys(self, uri: str, kid: str | None) -> list[dict[str, Any]]:
        """Refresh once on an unknown key id to allow for provider key rotation."""
        for refresh in (False, True):
            jwks = await self._document("JWKS", uri, refresh)
            candidates = [
                key
                for key in jwks.get("keys", [])
                if isinstance(key, dict)
                and key.get("use", "sig") == "sig"
                and (kid is None or key.get("kid") == kid)
            ]
            if candidates:
                return candidates
            if kid is None:
                break
        raise OIDCAuthError("no matching signing key found in JWKS")

    async def verify_id_token(
        self,
        id_token: str,
        metadata: Mapping[str, Any],
        *,
        expected_nonce: str,
    ) -> dict[str, Any]:
        """Verify an OIDC ID token's algorithm, signature, issuer, audience, expiry, and nonce."""
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.InvalidTokenError as exc:
            raise OIDCAuthError("malformed ID token header") from exc
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in ALLOWED_OIDC_ALGS:
            raise OIDCAuthError(f"unsupported ID token algorithm: {alg!r}")
        kid = header.get("kid") if isinstance(header.get("kid"), str) else None

        candidates = await self._signing_keys(metadata["jwks_uri"], kid)
        assert self.config.client_id is not None
        last_error: Exception | None = None
        claims: dict[str, Any] | None = None
        for jwk_dict in candidates:
            try:
                signing_key = jwt.PyJWK.from_dict(jwk_dict).key
                claims = jwt.decode(
                    id_token,
                    key=signing_key,
                    algorithms=[alg],
                    audience=self.config.client_id,
                    issuer=metadata["issuer"],
                    options={
                        "require": ["exp", "iss", "aud", "sub"],
                        "verify_signature": True,
                        "verify_exp": True,
                        "verify_iss": True,
                        "verify_aud": True,
                    },
                )
                break
            except (jwt.PyJWTError, ValueError, TypeError) as exc:
                last_error = exc
        if claims is None:
            raise OIDCAuthError(
                f"ID token verification failed: {last_error}"
            ) from last_error

        aud = claims.get("aud")
        if (
            isinstance(aud, list)
            and len(aud) > 1
            and not _matches(claims.get("azp"), self.config.client_id)
        ):
            raise OIDCAuthError("ID token azp mismatch for multi-audience token")
        if not _matches(claims.get("nonce"), expected_nonce):
            raise OIDCAuthError("ID token nonce mismatch")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise OIDCAuthError("ID token missing subject")
        return claims

    async def fetch_userinfo(
        self,
        metadata: Mapping[str, Any],
        *,
        access_token: str,
        expected_sub: str,
        required_for_groups: bool,
    ) -> dict[str, Any] | None:
        """Fetch and validate UserInfo claims when userinfo_endpoint is configured."""
        endpoint = metadata.get("userinfo_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            return None
        try:
            resp = await self._request(
                "userinfo",
                endpoint,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except OIDCProviderUnavailable:
            if required_for_groups:
                raise
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        if not _matches(data.get("sub"), expected_sub):
            raise OIDCAuthError("userinfo subject does not match ID token subject")
        return data
