from __future__ import annotations

import base64
import json
import logging
import re
import threading
import urllib.request
from datetime import date, datetime
from typing import Any

from odoo import http
from odoo.exceptions import AccessError, MissingError, UserError, ValidationError
from odoo.http import Response, request
from odoo.models import BaseModel

from ..entra_jwt import (
    GatewayConfigError,
    JwksStore,
    KeyServiceError,
    TokenError,
    login_from_claims,
    validate_bearer,
)

_logger = logging.getLogger(__name__)

_MODEL_NAME = re.compile(r"^[A-Za-z0-9_.]+$")
_MAX_BODY = 1_000_000
READ_METHODS = frozenset(
    {
        "search",
        "search_read",
        "search_count",
        "read",
        "read_group",
        "name_search",
        "name_get",
        "default_get",
        "fields_get",
        "check_access_rights",
        "get_metadata",
        "onchange",
        "export_data",
        "render_report",
    }
)
WRITE_METHODS = frozenset({"create", "write", "unlink", "copy", "load"})

_stores: dict[str, JwksStore] = {}
_stores_lock = threading.Lock()


class McpGatewayController(http.Controller):
    @http.route(
        "/mcp/call",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def call(self, **_kwargs: Any) -> Response:
        try:
            return self._call()
        except _Stop as exc:
            return _fail(exc.status, exc.message)
        except (KeyServiceError, GatewayConfigError) as exc:
            return _fail(503, str(exc))
        except TokenError as exc:
            return _fail(401, str(exc))

    def _call(self) -> Response:
        raw = request.httprequest.get_data(cache=False, as_text=False)
        if len(raw) > _MAX_BODY:
            return _fail(413, "Payload too large")
        try:
            payload = json.loads(raw.decode())
        except (UnicodeError, json.JSONDecodeError):
            return _fail(400, "Invalid JSON body")
        if not isinstance(payload, dict):
            return _fail(400, "Invalid JSON body")
        tenant, audiences, scope, read_only, extra = _config()
        if not tenant or not audiences:
            raise GatewayConfigError("MCP gateway is not configured")
        claims = validate_bearer(
            _bearer(),
            tenant_id=tenant,
            audiences=audiences,
            store=_store(tenant),
            scope=scope,
        )
        email = login_from_claims(claims)
        user = _user_for_login(email)
        method = payload.get("method")
        if method == "whoami":
            _logger.info("mcp.gateway.whoami uid=%s", user.id)
            return _ok({"uid": user.id, "login": user.login})
        model = payload.get("model")
        args = payload.get("args") or []
        kwargs = payload.get("kwargs") or {}
        if not isinstance(model, str) or _MODEL_NAME.fullmatch(model) is None:
            return _fail(400, "Invalid model")
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            return _fail(400, "Invalid call arguments")
        if not _method_allowed(method, read_only=read_only, extra=extra):
            if read_only and method in WRITE_METHODS:
                return _fail(403, "MCP gateway is read-only")
            return _fail(403, "Method is not allowed by the MCP gateway")
        return _execute(user, model, method, args, kwargs)


def _config() -> tuple[str, list[str], str, bool, set[str]]:
    params = request.env["ir.config_parameter"].sudo()
    tenant = str(params.get_param("mcp_gateway.tenant_id") or "").strip()
    audience = str(params.get_param("mcp_gateway.audience") or "")
    audiences = [item.strip() for item in audience.split(",") if item.strip()]
    scope = str(params.get_param("mcp_gateway.scope") or "").strip()
    raw_read_only = str(params.get_param("mcp_gateway.read_only") or "").strip().lower()
    read_only = raw_read_only in {"", "1", "true", "yes"}
    extra_raw = str(params.get_param("mcp_gateway.allowed_methods") or "")
    extra = {item.strip() for item in extra_raw.split(",") if item.strip()}
    return tenant, audiences, scope, read_only, extra


def _bearer() -> str:
    header = request.httprequest.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        raise TokenError("missing or invalid bearer token")
    token = header[7:].strip()
    if not token:
        raise TokenError("missing or invalid bearer token")
    return token


def _store(tenant_id: str) -> JwksStore:
    with _stores_lock:
        store = _stores.get(tenant_id)
        if store is None:
            store = JwksStore(tenant_id, _fetch_jwks)
            _stores[tenant_id] = store
        return store


def _fetch_jwks(url: str) -> dict[str, Any]:
    if not url.startswith("https://login.microsoftonline.com/"):
        raise KeyServiceError("token keys unavailable")
    http_request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(http_request, timeout=10) as response:
            payload = json.loads(response.read().decode())
    except (KeyServiceError, GatewayConfigError):
        raise
    except Exception as exc:
        raise KeyServiceError("token keys unavailable") from exc
    if not isinstance(payload, dict):
        raise KeyServiceError("token keys unavailable")
    return payload


def _user_for_login(email: str) -> Any:
    request.env.cr.execute(
        """
        SELECT id FROM res_users
        WHERE active = TRUE AND lower(login) = %s
        LIMIT 2
        """,
        (email,),
    )
    rows = request.env.cr.fetchall()
    if len(rows) > 1:
        _logger.warning("mcp.gateway.ambiguous_login login=%s", email)
        raise _Stop(403, "Several Odoo users match this Microsoft account")
    if len(rows) != 1:
        _logger.warning("mcp.gateway.no_user login=%s", email)
        raise _Stop(403, "No active Odoo user matches this Microsoft account")
    user = request.env["res.users"].sudo().browse(rows[0][0]).exists()
    if not user or not user.active:
        _logger.warning("mcp.gateway.no_user login=%s", email)
        raise _Stop(403, "No active Odoo user matches this Microsoft account")
    return user


def _execute(
    user: Any,
    model: str,
    method: str,
    args: list[Any],
    kwargs: dict[str, Any],
) -> Response:
    company_ids = user.company_ids.ids
    if not company_ids and user.company_id:
        company_ids = [user.company_id.id]
    context = dict(request.env.context, uid=user.id, allowed_company_ids=company_ids)
    if user.lang:
        context["lang"] = user.lang
    env = request.env(user=user.id, context=context)
    try:
        recordset = env[model]
        result = getattr(recordset, method)(*args, **kwargs)
    except KeyError:
        return _fail(404, "Unknown model")
    except AccessError as exc:
        return _fail(403, str(exc) or "Access denied")
    except MissingError as exc:
        return _fail(404, str(exc) or "Record not found")
    except (UserError, ValidationError) as exc:
        return _fail(400, str(exc) or "Invalid request")
    except AttributeError:
        return _fail(403, "Method is not allowed by the MCP gateway")
    _logger.info("mcp.gateway.ok uid=%s model=%s method=%s", user.id, model, method)
    return _ok(result)


def _method_allowed(method: object, *, read_only: bool, extra: set[str]) -> bool:
    if not isinstance(method, str) or not method.isidentifier() or method.startswith("_"):
        return False
    if method in READ_METHODS:
        return True
    if read_only:
        return False
    return method in WRITE_METHODS or method in extra


class _Stop(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _fail(status: int, message: str) -> Response:
    request.env.cr.rollback()
    return _reply({"error": message}, status)


def _ok(result: Any) -> Response:
    return _reply({"result": result}, 200)


def _reply(payload: dict[str, Any], status: int) -> Response:
    return Response(
        json.dumps(_jsonable(payload), default=str),
        status=status,
        content_type="application/json",
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return list(value.ids)
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value
