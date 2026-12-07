"""HTTP bearer classification: static service token, or an Entra user token."""

from __future__ import annotations

import hmac
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from .config import Settings
from .entra_jwt import (
    GatewayConfigError,
    JwksStore,
    KeyServiceError,
    TokenError,
    login_from_claims,
    validate_bearer,
)

_GENERIC_REJECTION = "missing or invalid bearer token"


class EntraVerifier:
    def __init__(self, store: JwksStore, audiences: Sequence[str], scope: str = "") -> None:
        self._store = store
        self._audiences = list(audiences)
        self._scope = scope

    def verify(self, token: str) -> dict[str, Any]:
        return validate_bearer(
            token,
            tenant_id=self._store.tenant_id,
            audiences=self._audiences,
            store=self._store,
            scope=self._scope,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> EntraVerifier:
        def fetch(url: str) -> Mapping[str, Any]:
            if not url.startswith("https://login.microsoftonline.com/"):
                raise KeyServiceError("token keys unavailable")
            try:
                response = httpx.get(url, timeout=10.0, follow_redirects=False)
                response.raise_for_status()
                payload: object = response.json()
            except (KeyServiceError, GatewayConfigError):
                raise
            except Exception as exc:
                raise KeyServiceError("token keys unavailable") from exc
            if not isinstance(payload, dict):
                raise KeyServiceError("token keys unavailable")
            return payload

        store = JwksStore(settings.entra_tenant_id, fetch)
        return cls(store, settings.entra_audiences, settings.entra_scope)


def bearer_from_scope(scope: Mapping[str, Any]) -> str | None:
    raw_headers = scope.get("headers") or []
    headers: list[tuple[bytes, bytes]] = []
    if isinstance(raw_headers, list):
        for item in raw_headers:
            if (
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[0], (bytes, bytearray))
                and isinstance(item[1], (bytes, bytearray))
            ):
                headers.append((bytes(item[0]), bytes(item[1])))
    return bearer_from_headers(headers)


def bearer_from_headers(headers: list[tuple[bytes, bytes]]) -> str | None:
    found = {key.lower(): value for key, value in headers}
    raw = found.get(b"authorization")
    if not raw:
        return None
    scheme, _, value = raw.partition(b" ")
    if scheme.lower() != b"bearer":
        return None
    try:
        token = value.strip().decode("utf-8")
    except UnicodeError:
        return None
    return token or None


def authorize_bearer(
    presented: str | None,
    settings: Settings,
    verifier: EntraVerifier | None,
) -> str | None:
    """Return the user token to forward, or None to keep the service account.

    Raises TokenError when the request must be rejected.
    """

    static = settings.mcp_auth_token
    if static and presented and hmac.compare_digest(presented.encode(), static.encode()):
        return None
    if verifier is not None and presented:
        login_from_claims(verifier.verify(presented))
        return presented
    if static or verifier is not None:
        raise TokenError(_GENERIC_REJECTION)
    return None
