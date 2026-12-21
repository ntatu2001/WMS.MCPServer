"""Tool registration with role filtering and per-user rate limiting."""
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.auth.oauth_provider import WmsOAuthProvider
from app.backend import Backend


class WmsServer(MCPServer):
    """MCPServer that hides tools the caller's role may not use, and re-checks on call."""

    tool_roles: dict[str, frozenset[str] | None]
    provider: WmsOAuthProvider
    rate_limit: int = 60

    def _caller(self) -> tuple[str, list[str]]:
        tok = get_access_token()
        session = (self.provider.store.get_session(tok.claims["session_id"])
                   if tok and tok.claims else None)
        if session is None:
            raise ToolError("Not signed in. Reconnect the WMS connector.")
        return session.username, [r.lower() for r in session.roles]

    def _allowed(self, name: str, roles: list[str]) -> bool:
        required = self.tool_roles.get(name)
        return required is None or any(r in required for r in roles)

    def current_user(self) -> str:
        return self._caller()[0]

    async def list_tools(self):
        tools = await super().list_tools()
        try:
            _, roles = self._caller()
        except ToolError:
            return []
        return [t for t in tools if self._allowed(t.name, roles)]

    async def call_tool(self, name: str, arguments: dict[str, Any], context=None):
        user, roles = self._caller()
        if not self._allowed(name, roles):
            raise ToolError(f"Unknown tool: {name}")  # same answer as a missing tool
        schema = self._tool_input_schema(name) or {}
        unknown = set(arguments) - set(schema.get("properties", {}))
        if unknown:  # the SDK ignores extra arguments; we reject them (like extra="forbid")
            raise ToolError(f"Unexpected argument(s): {', '.join(sorted(unknown))}")
        required = set(schema.get("required", []))
        # Form-based clients (e.g. MCP Inspector) send "" for blank optional fields: treat as not given.
        arguments = {k: v for k, v in arguments.items() if k in required or v not in ("", None)}
        hits = self._hits[user]
        now = time.monotonic()
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= self.rate_limit:
            raise ToolError("Too many requests. Wait a moment and try again.")
        hits.append(now)
        return await super().call_tool(name, arguments, context)


def create_server(provider: WmsOAuthProvider, backend: Backend, **kwargs: Any) -> WmsServer:
    server = WmsServer("WMS", **kwargs)
    server.provider = provider
    server.tool_roles = {}
    server.rate_limit = provider.settings.rate_limit_per_min
    server._hits = defaultdict(deque)
    return server


def _register(server: WmsServer, roles: tuple[str, ...] | None,
              annotations: dict[str, Any]) -> Callable:
    def deco(fn: Callable) -> Callable:
        server.tool_roles[fn.__name__] = (
            frozenset(r.lower() for r in roles) if roles else None)
        return server.tool(annotations=annotations)(fn)
    return deco


def read_tool(server: WmsServer, roles: tuple[str, ...] | None = None) -> Callable:
    """Decorator: registers a read-only tool. `roles` (case-insensitive) None = any role."""
    return _register(server, roles, {"readOnlyHint": True, "openWorldHint": False})


def write_tool(server: WmsServer, roles: tuple[str, ...] | None = None) -> Callable:
    """Decorator: registers a tool that changes WMS data (clients ask the user to approve)."""
    return _register(server, roles, {"readOnlyHint": False, "destructiveHint": True,
                                     "idempotentHint": False, "openWorldHint": False})
