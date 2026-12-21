import base64
import hashlib
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from app.auth import backend_login
from app.config import get_settings

BASE = "https://mcp.test"


def _jwt(roles):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    claims = {backend_login.ROLE_CLAIM: roles, "exp": int(time.time()) + 900, "unique_name": "alice"}
    return f"{b({'alg': 'none'})}.{b(claims)}.sig"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("PUBLIC_URL", BASE)
    get_settings.cache_clear()

    async def fake_post(settings, path, body):
        if body.get("password") != "good":
            raise backend_login.BackendAuthError("Invalid username or password")
        return {"accessToken": _jwt(["Manager"]), "refreshToken": "r1"}

    monkeypatch.setattr(backend_login, "_post", fake_post)
    from app.main import build_server
    mcp, provider = build_server()
    with TestClient(mcp.streamable_http_app(host="127.0.0.1"), base_url=BASE) as c:
        yield c, provider
    get_settings.cache_clear()


def _oauth(c, password="good"):
    reg = c.post("/register", json={
        "redirect_uris": ["http://localhost/cb"], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "client_name": "t"}).json()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    r = c.get("/authorize", params={
        "client_id": reg["client_id"], "redirect_uri": "http://localhost/cb", "response_type": "code",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz"},
        follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    login_url = r.headers["location"]
    page = c.get(login_url)
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    req = parse_qs(urlparse(login_url).query)["req"][0]
    r = c.post("/login", data={"req": req, "csrf": csrf, "username": "alice", "password": password},
               headers={"cookie": f"wms_csrf={csrf}"}, follow_redirects=False)
    return reg, verifier, r


def test_full_flow_and_ping(client):
    c, _ = client
    reg, verifier, r = _oauth(c)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["xyz"]
    tok = c.post("/token", data={
        "grant_type": "authorization_code", "code": q["code"][0], "code_verifier": verifier,
        "client_id": reg["client_id"], "redirect_uri": "http://localhost/cb"}).json()
    assert "access_token" in tok, tok
    # code is single use
    again = c.post("/token", data={
        "grant_type": "authorization_code", "code": q["code"][0], "code_verifier": verifier,
        "client_id": reg["client_id"], "redirect_uri": "http://localhost/cb"})
    assert again.status_code == 400
    # no bearer -> 401
    assert c.post("/mcp", json={}).status_code == 401
    # refresh rotates
    new = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                 "client_id": reg["client_id"]}).json()
    assert new["access_token"] != tok["access_token"]
    assert c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                  "client_id": reg["client_id"]}).status_code == 400


def test_bad_password_does_not_redirect(client):
    c, _ = client
    _, _, r = _oauth(c, password="bad")
    assert r.status_code == 200 and "Invalid username or password" in r.text


def test_backend_tokens_not_in_db_plaintext(client, tmp_path):
    c, _ = client
    _oauth(c)
    raw = (tmp_path / "t.db").read_bytes()
    assert b"Manager" not in raw and b"alice" in raw  # roles live only in the encrypted blob
