"""OAuth authorization server facade: the user signs in with their WMS account, the MCP server
issues its own opaque tokens that map to the user's encrypted backend tokens."""
import secrets
import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from app.auth import backend_login
from app.auth.backend_login import BackendAuthError, BackendTokens
from app.auth.token_store import TokenStore
from app.config import Settings

REFRESH_TTL_S = 30 * 24 * 3600


class WmsAuthCode(AuthorizationCode):
    pass


class WmsOAuthProvider:
    def __init__(self, settings: Settings, store: TokenStore):
        self.settings = settings
        self.store = store

    # --- clients (DCR)
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.store.get_client(client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        assert client_info.client_id
        self.store.save_client(client_info.client_id, client_info.model_dump(mode="json"))

    # --- authorize: park the request and send the user to our login page
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pid = secrets.token_urlsafe(32)
        self.store.save_pending(
            pid,
            {"client_id": client.client_id, "params": params.model_dump(mode="json")},
            self.settings.pending_auth_ttl_s,
        )
        return f"{self.settings.public_url.rstrip('/')}/login?req={pid}"

    async def complete_login(self, pid: str, username: str, password: str) -> str:
        """Called by the login page. Returns the redirect URL back to the MCP client."""
        pending = self.store.get_pending(pid)
        if pending is None:
            raise BackendAuthError("Login request expired, start again from Claude")
        tokens = await backend_login.login(self.settings, username, password)  # may raise
        self.store.pop_pending(pid)
        params = AuthorizationParams.model_validate(pending["params"])
        session_id = secrets.token_urlsafe(24)
        self.store.save_session(session_id, tokens)
        code = secrets.token_urlsafe(32)
        auth_code = WmsAuthCode(
            code=code, scopes=params.scopes or [], expires_at=time.time() + self.settings.auth_code_ttl_s,
            client_id=pending["client_id"], code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject=tokens.username,
        )
        self.store.save_code(code, auth_code.model_dump(mode="json"), session_id,
                             self.settings.auth_code_ttl_s)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # --- code exchange
    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> WmsAuthCode | None:
        found = self.store.get_code(authorization_code)
        if not found:
            return None
        code = WmsAuthCode.model_validate(found[0])
        return code if code.client_id == client.client_id else None

    def _issue(self, client_id: str, scopes: list[str], session_id: str, family: str,
               resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        ttl = self.settings.access_token_ttl_s
        self.store.save_token(access, "access", client_id, scopes, time.time() + ttl,
                              session_id, family)
        self.store.save_token(refresh, "refresh", client_id, scopes, time.time() + REFRESH_TTL_S,
                              session_id, family)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ttl,
                          refresh_token=refresh, scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        found = self.store.get_code(authorization_code.code)
        if not found:
            raise TokenError(error="invalid_grant", error_description="Unknown or used code")
        self.store.delete_code(authorization_code.code)  # single use
        assert client.client_id
        return self._issue(client.client_id, authorization_code.scopes, found[1],
                           secrets.token_urlsafe(12), authorization_code.resource)

    # --- refresh
    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        rec = self.store.get_token(refresh_token, "refresh")
        if not rec or rec["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=rec["client_id"], scopes=rec["scopes"],
                            expires_at=int(rec["expires"]) if rec["expires"] else None)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        rec = self.store.get_token(refresh_token.token, "refresh")
        if not rec:
            raise TokenError(error="invalid_grant", error_description="Unknown refresh token")
        if self.store.get_session(rec["session_id"]) is None:
            raise TokenError(error="invalid_grant", error_description="Session ended")
        self.store.delete_family(rec["family"])  # rotate
        assert client.client_id
        return self._issue(client.client_id, scopes or rec["scopes"], rec["session_id"],
                           secrets.token_urlsafe(12), None)

    # --- resource server side
    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self.store.get_token(token, "access")
        if not rec:
            return None
        session = self.store.get_session(rec["session_id"])
        if not session:
            return None
        return AccessToken(token=token, client_id=rec["client_id"], scopes=rec["scopes"],
                           expires_at=int(rec["expires"]) if rec["expires"] else None,
                           subject=session.username,
                           claims={"session_id": rec["session_id"]})

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        for kind in ("access", "refresh"):
            rec = self.store.get_token(token.token, kind)
            if rec:
                self.store.delete_family(rec["family"])
                return

    # --- backend access for tools (Phase 1 uses this)
    async def backend_tokens(self, session_id: str) -> BackendTokens | None:
        """Returns valid backend tokens, refreshing if needed. None means: force re-auth (401)."""
        tokens = self.store.get_session(session_id)
        if tokens is None:
            return None
        if tokens.expires_at - 30 > time.time():
            return tokens
        try:
            tokens = await backend_login.refresh(self.settings, tokens)
        except Exception:  # noqa: BLE001 - any refresh failure ends the session (401)
            self.store.delete_session(session_id)
            return None
        self.store.save_session(session_id, tokens)
        return tokens
