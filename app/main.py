import logging

import uvicorn
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth.login_page import make_login_handlers
from app.auth.oauth_provider import WmsOAuthProvider
from app.auth.token_store import TokenStore
from app.backend import Backend
from app.config import get_settings
from app.tools import read_tools, report_tools, writes
from app.tools.registry import WmsServer, create_server

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx logs every backend URL and the access log records /login?req=...; keep neither.
logging.getLogger("httpx").setLevel(logging.WARNING)


def build_server(transport=None) -> tuple[WmsServer, WmsOAuthProvider]:
    s = get_settings()
    provider = WmsOAuthProvider(s, TokenStore(s.db_path, s.token_encryption_key))
    url = s.public_url.rstrip("/")
    backend = Backend(s, provider, transport)
    mcp = create_server(
        provider, backend,
        instructions="Tools to read warehouse data from the WMS.",
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=url,
            resource_server_url=f"{url}/mcp",
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,
        ),
    )

    get_login, post_login = make_login_handlers(provider)
    mcp.custom_route("/login", ["GET"])(get_login)
    mcp.custom_route("/login", ["POST"])(post_login)

    @mcp.custom_route("/healthz", ["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @mcp.tool(annotations={"readOnlyHint": True})
    async def ping() -> dict:
        """Check the connection. Returns the signed-in WMS user and roles."""
        tok = get_access_token()
        session = provider.store.get_session(tok.claims["session_id"]) if tok and tok.claims else None
        return {"ok": True, "user": session.username if session else None,
                "roles": session.roles if session else []}

    read_tools.register(mcp, backend)
    report_tools.register(mcp, backend)
    writes.register(mcp, backend)
    return mcp, provider


def main() -> None:
    s = get_settings()
    mcp, _ = build_server()
    uvicorn.run(mcp.streamable_http_app(host=s.host), host=s.host, port=s.port,
                proxy_headers=True, forwarded_allow_ips="*", access_log=False)


if __name__ == "__main__":
    main()
