"""Entra access-token checks shared by the MCP server and the Odoo gateway.

The Odoo addon keeps an identical copy at addons/mcp_gateway/entra_jwt.py.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_TENANT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_EMAIL_CLAIMS = ("preferred_username", "email", "upn")
_MAX_TOKEN_LENGTH = 20_000


class TokenError(Exception):
    """The bearer cannot be accepted."""


class GatewayConfigError(TokenError):
    """Tenant or audience configuration is missing or invalid."""


class KeyServiceError(TokenError):
    """Microsoft signing keys could not be loaded."""


class UnknownKidError(TokenError):
    """The token key id is absent from the cached JWKS."""


def normalize_tenant(value: str) -> str:
    tenant = value.strip().lower()
    if _TENANT.fullmatch(tenant) is None:
        raise GatewayConfigError("gateway tenant is invalid")
    return tenant


def jwks_url(tenant_id: str) -> str:
    tenant = normalize_tenant(tenant_id)
    return f"https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys"


def login_from_claims(claims: Mapping[str, Any]) -> str:
    for key in _EMAIL_CLAIMS:
        value = claims.get(key)
        if isinstance(value, str):
            login = value.strip().lower()
            if "@" in login and " " not in login and len(login) <= 320:
                return login
    raise TokenError("token missing email claim")


class JwksStore:
    """In-memory cache of the tenant signing keys."""

    def __init__(
        self,
        tenant_id: str,
        fetch: Callable[[str], Mapping[str, Any]],
        ttl_seconds: int = 3600,
    ) -> None:
        self.tenant_id = normalize_tenant(tenant_id)
        self._fetch = fetch
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._jwks: Mapping[str, Any] | None = None
        self._fetched_at = 0.0

    def get(self, *, force: bool = False) -> Mapping[str, Any]:
        with self._lock:
            now = time.time()
            if not force and self._jwks is not None and now - self._fetched_at < self._ttl:
                return self._jwks
            try:
                data = self._fetch(jwks_url(self.tenant_id))
            except (KeyServiceError, GatewayConfigError):
                raise
            except Exception as exc:
                raise KeyServiceError("token keys unavailable") from exc
            keys = data.get("keys") if isinstance(data, Mapping) else None
            if not isinstance(keys, list):
                raise KeyServiceError("token keys unavailable")
            self._jwks = data
            self._fetched_at = now
            return data


def validate_bearer(
    token: str,
    *,
    tenant_id: str,
    audiences: Sequence[str],
    store: JwksStore,
    scope: str = "",
    now: int | None = None,
    skew_seconds: int = 120,
) -> dict[str, Any]:
    """Validate an Entra v2 access token and return its claims."""

    tenant = normalize_tenant(tenant_id)
    accepted = [item.strip() for item in audiences if item.strip()]
    if not accepted:
        raise GatewayConfigError("gateway audience is empty")
    try:
        claims = _verify(token, store.get(), tenant=tenant, now=now, skew_seconds=skew_seconds)
    except UnknownKidError:
        try:
            claims = _verify(
                token, store.get(force=True), tenant=tenant, now=now, skew_seconds=skew_seconds
            )
        except UnknownKidError as exc:
            raise TokenError("invalid token") from exc
    _check_claims(
        claims,
        tenant=tenant,
        audiences=accepted,
        scope=scope.strip(),
        now=time.time() if now is None else now,
        skew_seconds=skew_seconds,
    )
    return claims


def _verify(
    token: str,
    jwks: Mapping[str, Any],
    *,
    tenant: str,
    now: int | None,
    skew_seconds: int,
) -> dict[str, Any]:
    if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH:
        raise TokenError("invalid token")
    parts = token.split(".")
    if len(parts) != 3 or any(not part for part in parts):
        raise TokenError("invalid token")
    header = _json_object(_b64url(parts[0]))
    if header.get("alg") != "RS256" or "crit" in header:
        raise TokenError("invalid token")
    if any(key in header for key in ("jwk", "jku", "x5u", "x5c")):
        raise TokenError("invalid token")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid or len(kid) > 200:
        raise TokenError("invalid token")
    jwk = _jwk_by_kid(jwks, kid)
    try:
        key = _public_key(jwk)
    except TokenError:
        raise
    except Exception as exc:
        raise TokenError("invalid token") from exc
    signing_input = f"{parts[0]}.{parts[1]}".encode()
    try:
        signature = _b64url(parts[2])
        key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except (TokenError, InvalidSignature) as exc:
        raise TokenError("invalid token") from exc
    claims = _json_object(_b64url(parts[1]))
    _check_time(claims, now=time.time() if now is None else now, skew_seconds=skew_seconds)
    if claims.get("iss") != f"https://login.microsoftonline.com/{tenant}/v2.0":
        raise TokenError("token tenant rejected")
    return claims


def _check_claims(
    claims: Mapping[str, Any],
    *,
    tenant: str,
    audiences: Sequence[str],
    scope: str,
    now: float,
    skew_seconds: int,
) -> None:
    _check_time(claims, now=now, skew_seconds=skew_seconds)
    tid = claims.get("tid")
    if not isinstance(tid, str) or tid.lower() != tenant:
        raise TokenError("token tenant rejected")
    if claims.get("ver") != "2.0":
        raise TokenError("invalid token")
    aud = claims.get("aud")
    if isinstance(aud, str):
        aud_values = [aud]
    elif isinstance(aud, list) and all(isinstance(item, str) for item in aud):
        aud_values = [str(item) for item in aud]
    else:
        raise TokenError("invalid token")
    if not any(item in audiences for item in aud_values):
        raise TokenError("token audience rejected")
    if scope:
        granted = claims.get("scp")
        scopes = set(granted.split()) if isinstance(granted, str) else set()
        if scope not in scopes:
            raise TokenError("token scope rejected")


def _check_time(claims: Mapping[str, Any], *, now: float, skew_seconds: int) -> None:
    exp = _number(claims.get("exp"))
    if exp is None or now > exp + skew_seconds:
        raise TokenError("token expired")
    nbf = _number(claims.get("nbf"))
    if nbf is not None and now + skew_seconds < nbf:
        raise TokenError("invalid token")


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _jwk_by_kid(jwks: Mapping[str, Any], kid: str) -> Mapping[str, Any]:
    keys = jwks.get("keys")
    if not isinstance(keys, list):
        raise TokenError("invalid token")
    for item in keys:
        if isinstance(item, Mapping) and item.get("kid") == kid:
            return item
    raise UnknownKidError("invalid token")


def _public_key(jwk: Mapping[str, Any]) -> rsa.RSAPublicKey:
    if jwk.get("kty") != "RSA":
        raise TokenError("invalid token")
    if jwk.get("alg") not in (None, "RS256"):
        raise TokenError("invalid token")
    if jwk.get("use") not in (None, "sig"):
        raise TokenError("invalid token")
    modulus = jwk.get("n")
    exponent = jwk.get("e")
    if not isinstance(modulus, str) or not isinstance(exponent, str):
        raise TokenError("invalid token")
    numbers = rsa.RSAPublicNumbers(
        int.from_bytes(_b64url(exponent), "big"),
        int.from_bytes(_b64url(modulus), "big"),
    )
    return numbers.public_key()


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TokenError("invalid token") from exc
    if not isinstance(value, dict):
        raise TokenError("invalid token")
    return value


def _b64url(data: str) -> bytes:
    try:
        padded = data + "=" * (-len(data) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (UnicodeError, ValueError) as exc:
        raise TokenError("invalid token") from exc
