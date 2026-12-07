from __future__ import annotations

import base64
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import ValidationError
from starlette.testclient import TestClient

from odoo_mcp.config import Settings
from odoo_mcp.entra import EntraVerifier, authorize_bearer
from odoo_mcp.entra_jwt import (
    JwksStore,
    TokenError,
    login_from_claims,
    validate_bearer,
)
from odoo_mcp.mcp_server import create_http_app

TENANT = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
AUDIENCE = "api://odoo-mcp"
NOW = 1_700_000_000
ROOT = Path(__file__).resolve().parents[1]

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jwk(kid: str = "test-key") -> dict[str, str]:
    numbers = _PRIVATE.public_key().public_numbers()
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": _b64(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
        "e": _b64(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
    }


def _token(
    claims: dict[str, Any] | None = None,
    *,
    kid: str = "test-key",
    alg: str = "RS256",
    private: rsa.RSAPrivateKey | None = None,
) -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    payload = claims if claims is not None else _claims()
    signing = ".".join(
        [
            _b64(json.dumps(header, separators=(",", ":")).encode()),
            _b64(json.dumps(payload, separators=(",", ":")).encode()),
        ]
    )
    if alg == "none":
        return signing + "."
    signer = private or _PRIVATE
    signature = signer.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
    return signing + "." + _b64(signature)


def _claims(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": TENANT,
        "aud": AUDIENCE,
        "exp": NOW + 600,
        "nbf": NOW - 10,
        "ver": "2.0",
        "preferred_username": "Ada@Example.com",
        "scp": "access_as_user",
    }
    payload.update(overrides)
    return payload


def _store(keys: list[dict[str, str]] | None = None) -> JwksStore:
    document = {"keys": keys if keys is not None else [_jwk()]}

    def fetch(_url: str) -> Mapping[str, Any]:
        return document

    return JwksStore(TENANT, fetch)


def configured_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    values = {
        "ODOO_URL": "https://odoo.example.com",
        "ODOO_DB": "db",
        "ODOO_USERNAME": "user",
        "ODOO_PASSWORD": "pass",
        **env,
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Settings()  # type: ignore[call-arg]


def test_gateway_jwt_module_matches_server() -> None:
    server = (ROOT / "src/odoo_mcp/entra_jwt.py").read_text()
    addon = (ROOT / "addons/mcp_gateway/entra_jwt.py").read_text()
    assert server == addon


def test_valid_token_yields_email() -> None:
    claims = validate_bearer(
        _token(),
        tenant_id=TENANT.upper(),
        audiences=[AUDIENCE],
        store=_store(),
        scope="access_as_user",
        now=NOW,
    )
    assert login_from_claims(claims) == "ada@example.com"


def test_rejects_bad_signature_audience_expiry_and_alg_none() -> None:
    store = _store()
    tampered = _token()[:-2] + "aa"
    with pytest.raises(TokenError, match="invalid token"):
        validate_bearer(tampered, tenant_id=TENANT, audiences=[AUDIENCE], store=store, now=NOW)
    with pytest.raises(TokenError, match="audience"):
        validate_bearer(
            _token(_claims(aud="api://other")),
            tenant_id=TENANT,
            audiences=[AUDIENCE],
            store=store,
            now=NOW,
        )
    with pytest.raises(TokenError, match="expired"):
        validate_bearer(
            _token(_claims(exp=NOW - 1000)),
            tenant_id=TENANT,
            audiences=[AUDIENCE],
            store=store,
            now=NOW,
        )
    with pytest.raises(TokenError, match="invalid token"):
        validate_bearer(
            _token(alg="none"),
            tenant_id=TENANT,
            audiences=[AUDIENCE],
            store=store,
            now=NOW,
        )


def test_missing_email_claim() -> None:
    claims = validate_bearer(
        _token(_claims(preferred_username="not-an-email")),
        tenant_id=TENANT,
        audiences=[AUDIENCE],
        store=_store(),
        now=NOW,
    )
    with pytest.raises(TokenError, match="email"):
        login_from_claims(claims)


def test_unknown_kid_refreshes_jwks_once() -> None:
    calls = {"n": 0}
    good = {"keys": [_jwk()]}

    def fetch(_url: str) -> Mapping[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {"keys": []}
        return good

    validate_bearer(
        _token(),
        tenant_id=TENANT,
        audiences=[AUDIENCE],
        store=JwksStore(TENANT, fetch),
        now=NOW,
    )
    assert calls["n"] == 2


def test_delegate_requires_tenant_and_audience(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        configured_settings(
            monkeypatch,
            ODOO_MCP_DELEGATE_USERS="true",
            ODOO_ENTRA_TENANT_ID=TENANT,
        )


def test_authorize_static_token_stays_on_service_account(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = configured_settings(
        monkeypatch,
        ODOO_MCP_AUTH_TOKEN="secret",
        ODOO_MCP_DELEGATE_USERS="true",
        ODOO_ENTRA_TENANT_ID=TENANT,
        ODOO_ENTRA_AUDIENCE=AUDIENCE,
        ODOO_ENTRA_SCOPE="access_as_user",
    )
    verifier = EntraVerifier(_store(), [AUDIENCE], "access_as_user")
    assert authorize_bearer("secret", settings, verifier) is None
    current = int(time.time())
    forwarded = authorize_bearer(
        _token(_claims(exp=current + 600, nbf=current - 10)),
        settings,
        verifier,
    )
    assert forwarded is not None
    assert forwarded.count(".") == 2
    with pytest.raises(TokenError):
        authorize_bearer(None, settings, verifier)


def test_http_rejects_missing_entra_token(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = configured_settings(
        monkeypatch,
        ODOO_MCP_DELEGATE_USERS="true",
        ODOO_ENTRA_TENANT_ID=TENANT,
        ODOO_ENTRA_AUDIENCE=AUDIENCE,
    )
    app = create_http_app(settings, entra_verifier=EntraVerifier(_store(), [AUDIENCE]))
    with TestClient(app) as client:
        missing = client.get(settings.mcp_path)
        rejected = client.get(settings.mcp_path, headers={"Authorization": "Bearer not-a-jwt"})
    assert missing.status_code == 401
    assert missing.json()["error"] == "missing or invalid bearer token"
    assert rejected.status_code == 401
    assert rejected.json()["error"] == "invalid token"
