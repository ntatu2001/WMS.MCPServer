"""Backend API access for tools: per-user bearer token, error mapping, output caps."""
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError

from app.auth.oauth_provider import WmsOAuthProvider
from app.config import Settings

MAX_ROWS = 50
MAX_STATISTIC_ROWS = 200


def segment(value: str | int) -> str:
    """Makes a model-supplied value safe to use as ONE URL path segment."""
    text = str(value).strip()
    if not text or text in (".", "..") or len(text) > 100:
        raise ToolError("Invalid identifier")
    return quote(text, safe="")


def unwrap(data: Any) -> Any:
    if isinstance(data, dict):
        for key in ("data", "result", "items"):
            if key in data and len(data) <= 3:
                return data[key]
    return data


def page(rows: Any, limit: int = MAX_ROWS) -> dict[str, Any]:
    rows = rows if isinstance(rows, list) else [rows]
    return {"rows": rows[:limit], "total": len(rows), "truncated": len(rows) > limit}


class Backend:
    def __init__(self, settings: Settings, provider: WmsOAuthProvider,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.provider = provider
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.backend_timeout_s,
                                  connect=settings.backend_connect_timeout_s),
            transport=transport,
        )

    def current_session_id(self) -> str:
        tok = get_access_token()
        if not tok or not tok.claims or "session_id" not in tok.claims:
            raise ToolError("Not signed in. Reconnect the WMS connector.")
        return tok.claims["session_id"]

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self._request("GET", path, params, None)

    async def put(self, path: str, body: dict[str, Any]) -> Any:
        return await self._request("PUT", path, None, body)

    async def _request(self, method: str, path: str, params: dict[str, Any] | None,
                       body: dict[str, Any] | None) -> Any:
        tokens = await self.provider.backend_tokens(self.current_session_id())
        if tokens is None:
            raise ToolError("Your WMS session has expired. Reconnect the WMS connector.")
        url = f"{self.settings.backend_base_url.rstrip('/')}/{self.settings.api_prefix}/{path}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            resp = await self._client.request(
                method, url, params=clean, json=body,
                headers={"Authorization": f"Bearer {tokens.access_token}"})
        except httpx.TimeoutException:
            raise ToolError("The WMS backend timed out. It may be waking up; try again.") from None
        except httpx.HTTPError:
            raise ToolError("The WMS backend is unreachable.") from None
        if resp.status_code == 401:
            raise ToolError("Your WMS session is not valid. Reconnect the WMS connector.")
        if resp.status_code == 403:
            raise ToolError("Your WMS account is not allowed to access this data.")
        if resp.status_code == 404:
            raise ToolError("Not found.")
        if resp.status_code == 400:
            # The backend's validation message lists allowed values; it is safe and useful.
            try:
                msg = str(resp.json().get("message", ""))[:300]
            except ValueError:
                msg = ""
            raise ToolError(f"The WMS backend rejected the request. {msg}".strip())
        if resp.status_code >= 400:
            raise ToolError(f"The WMS backend returned an error ({resp.status_code}).")
        if not resp.content:
            return None
        return unwrap(resp.json())

    async def aclose(self) -> None:
        await self._client.aclose()
