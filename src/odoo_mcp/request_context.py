"""Per-request Microsoft bearer forwarded to the Odoo gateway."""

from __future__ import annotations

from contextvars import ContextVar, Token

_user_bearer: ContextVar[str | None] = ContextVar("odoo_mcp_user_bearer", default=None)


def get_user_bearer() -> str | None:
    return _user_bearer.get()


def set_user_bearer(token: str | None) -> Token[str | None]:
    return _user_bearer.set(token)


def reset_user_bearer(token: Token[str | None]) -> None:
    _user_bearer.reset(token)
