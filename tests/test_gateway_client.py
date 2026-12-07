from __future__ import annotations

import json
from typing import Any

import pytest

from odoo_mcp.errors import OdooRPCError, OdooSecurityError
from odoo_mcp.odoo_client import OdooClient, OdooClientConfig
from odoo_mcp.request_context import reset_user_bearer, set_user_bearer


class Response:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class Http:
    def __init__(self, status: int, payload: dict[str, Any]) -> None:
        self.status = status
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    def post(
        self, path: str, content: str | None = None, headers: dict[str, str] | None = None
    ) -> Response:
        self.calls.append(
            {"path": path, "data": json.loads(content or "{}"), "headers": headers or {}}
        )
        return Response(self.status, self.payload)

    def close(self) -> None:
        return None


def _client() -> OdooClient:
    return OdooClient(
        OdooClientConfig(
            base_url="https://odoo.example.com",
            db="db",
            username="service",
            password="secret",
            delegate_users=True,
        )
    )


def test_user_bearer_calls_gateway_not_service_account(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    http = Http(200, {"result": [{"id": 7}]})
    monkeypatch.setattr(client, "_http", http)
    handle = set_user_bearer("user-token")
    try:
        records = client.execute_kw("sale.order", "search_read", [[]], {"limit": 1})
    finally:
        reset_user_bearer(handle)
    assert records == [{"id": 7}]
    call = http.calls[0]
    assert call["path"] == "/mcp/call"
    assert call["headers"]["Authorization"] == "Bearer user-token"
    assert call["data"]["model"] == "sale.order"
    assert call["data"]["method"] == "search_read"
    assert "password" not in json.dumps(call["data"])


def test_gateway_denial_is_a_security_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    http = Http(403, {"error": "No active Odoo user matches this Microsoft account"})
    monkeypatch.setattr(client, "_http", http)
    handle = set_user_bearer("user-token")
    try:
        with pytest.raises(OdooSecurityError, match="No active Odoo user"):
            client.execute_kw("sale.order", "search_read", [[]], {})
    finally:
        reset_user_bearer(handle)


def test_delegated_report_does_not_use_service_account(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls: list[str] = []

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise OdooRPCError("render failed")

    monkeypatch.setattr(client, "execute_kw", explode)
    monkeypatch.setattr(client, "_jsonrpc", lambda *_a, **_k: calls.append("jsonrpc"))
    handle = set_user_bearer("user-token")
    try:
        with pytest.raises(OdooRPCError, match="render failed"):
            client.report_download("sale.report_saleorder", [1])
    finally:
        reset_user_bearer(handle)
    assert calls == []


def test_delegated_model_list_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = {"n": 0}

    def execute_kw(*_args: Any, **_kwargs: Any) -> Any:
        calls["n"] += 1
        method = _args[1]
        if method == "search":
            return []
        return 0

    monkeypatch.setattr(client, "execute_kw", execute_kw)
    handle = set_user_bearer("user-token")
    try:
        client.models_list()
        client.models_list()
    finally:
        reset_user_bearer(handle)
    assert calls["n"] == 4
