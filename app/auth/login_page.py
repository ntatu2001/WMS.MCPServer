import html
import secrets

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.auth.backend_login import BackendAuthError
from app.auth.oauth_provider import WmsOAuthProvider

COOKIE = "wms_csrf"

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport"
content="width=device-width,initial-scale=1"><title>WMS sign in</title>
<style>body{{font-family:system-ui;max-width:360px;margin:12vh auto;padding:0 16px}}
input,button{{width:100%;padding:10px;margin:6px 0;box-sizing:border-box}}
.err{{color:#b00020}}</style></head><body>
<h2>Sign in to WMS</h2><p>Claude is requesting access to your WMS account.</p>
{error}<form method="post" action="/login">
<input type="hidden" name="req" value="{req}"><input type="hidden" name="csrf" value="{csrf}">
<input name="username" placeholder="Username" autocomplete="username" required>
<input name="password" type="password" placeholder="Password" autocomplete="current-password" required>
<button type="submit">Sign in</button></form></body></html>"""


def _render(req: str, error: str = "") -> Response:
    csrf = secrets.token_urlsafe(24)
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    resp = HTMLResponse(PAGE.format(req=html.escape(req), csrf=csrf, error=err))
    resp.set_cookie(COOKIE, csrf, httponly=True, secure=True, samesite="strict", max_age=600)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    # No form-action: Chrome applies it to the redirect after POST, which must reach the client's callback.
    return resp


def make_login_handlers(provider: WmsOAuthProvider):
    async def get_login(request: Request) -> Response:
        req = request.query_params.get("req", "")
        if not provider.store.get_pending(req):
            return HTMLResponse("Login request expired. Start again from Claude.", status_code=400)
        return _render(req)

    async def post_login(request: Request) -> Response:
        form = await request.form()
        req = str(form.get("req", ""))
        csrf = str(form.get("csrf", ""))
        cookie = request.cookies.get(COOKIE, "")
        if not csrf or not secrets.compare_digest(csrf, cookie):
            return HTMLResponse("Invalid request.", status_code=400)
        try:
            url = await provider.complete_login(req, str(form.get("username", "")),
                                                str(form.get("password", "")))
        except BackendAuthError as e:
            return _render(req, str(e))
        except Exception:  # noqa: BLE001 - never leak backend errors to the login page
            return _render(req, "The WMS backend is unavailable. Try again.")
        resp = RedirectResponse(url, status_code=302)
        resp.delete_cookie(COOKIE)
        return resp

    return get_login, post_login
