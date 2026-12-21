"""Calls the WMS backend Auth/Login and Auth/Refresh endpoints.

The response shape is not documented in this repo, so field names are matched
case-insensitively against a few likely candidates. Request bodies follow the backend Swagger (LoginCommand, RefreshTokenCommand);
the response schema is not in Swagger, so verify it with a real login.
"""
import base64
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from app.config import Settings

ROLE_CLAIM = "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"


class BackendAuthError(Exception):
    """Credentials rejected or the backend login response is unusable."""


@dataclass
class BackendTokens:
    access_token: str
    refresh_token: str | None
    expires_at: float
    username: str
    roles: list[str] = field(default_factory=list)


def _pick(data: dict[str, Any], *names: str) -> Any:
    lowered = {k.lower(): v for k, v in data.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _jwt_claims(token: str) -> dict[str, Any]:
    """Reads claims WITHOUT verifying the signature. Only used to filter tools for display;
    the backend remains the authority on every call."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:  # noqa: BLE001 - any malformed token just means "no claims"
        return {}


def _expiry(iso: Any, exp: Any) -> float:
    if isinstance(iso, str):
        try:  # .NET emits 7 fractional digits; datetime accepts at most 6
            text = re.sub(r"(\.\d{6})\d+", r"\1", iso.replace("Z", "+00:00"))
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            pass
    return float(exp) if exp else time.time() + 900


def _parse(data: dict[str, Any], fallback_username: str) -> BackendTokens:
    inner = _pick(data, "data", "result")
    if isinstance(inner, dict):
        data = inner
    access = _pick(data, "accessToken", "access_token", "token", "jwt")
    if not isinstance(access, str) or not access:
        raise BackendAuthError("Backend login response has no access token")
    refresh = _pick(data, "refreshToken", "refresh_token")
    claims = _jwt_claims(access)

    roles_raw = _pick(data, "roles", "role") or claims.get(ROLE_CLAIM) or claims.get("role") or []
    roles = [roles_raw] if isinstance(roles_raw, str) else [str(r) for r in roles_raw]

    expires_at = _expiry(_pick(data, "accessTokenExpiresAtUtc", "expiresAt"), claims.get("exp"))
    username = str(
        _pick(data, "username", "userName") or claims.get("unique_name") or claims.get("name")
        or fallback_username
    )
    return BackendTokens(access, refresh if isinstance(refresh, str) else None,
                         expires_at, username, roles)


async def _post(settings: Settings, path: str, body: dict[str, str]) -> dict[str, Any]:
    timeout = httpx.Timeout(settings.backend_timeout_s, connect=settings.backend_connect_timeout_s)
    url = f"{settings.backend_base_url.rstrip('/')}/{path.lstrip('/')}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, json=body)
    if resp.status_code in (400, 401, 403):
        raise BackendAuthError("Invalid username or password")
    resp.raise_for_status()
    return resp.json()


async def login(settings: Settings, username: str, password: str) -> BackendTokens:
    data = await _post(settings, settings.login_path, {"userName": username, "password": password})
    return _parse(data, username)


async def refresh(settings: Settings, tokens: BackendTokens) -> BackendTokens:
    if not tokens.refresh_token:
        raise BackendAuthError("No backend refresh token")
    data = await _post(
        settings, settings.refresh_path,
        {"refreshToken": tokens.refresh_token},
    )
    new = _parse(data, tokens.username)
    if not new.refresh_token:
        new.refresh_token = tokens.refresh_token
    if not new.roles:
        new.roles = tokens.roles
    return new
