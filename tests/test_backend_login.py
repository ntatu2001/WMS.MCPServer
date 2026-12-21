import base64
import json

from app.auth.backend_login import ROLE_CLAIM, _parse


def _jwt(claims):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'HS256'})}.{b(claims)}.sig"


def test_parses_real_backend_login_shape():
    # Shape of WMS.Backend.Practice Auth/Login (synthetic token, same claims).
    data = {
        "accessToken": _jwt({"unique_name": "someuser", ROLE_CLAIM: "Admin", "exp": 1797828037}),
        "refreshToken": "r",
        "accessTokenExpiresAtUtc": "2026-12-21T04:40:37.6133622Z",
        "tokenType": "Bearer",
    }
    t = _parse(data, "typed-name")
    assert t.username == "someuser" and t.roles == ["Admin"] and t.refresh_token == "r"
    assert abs(t.expires_at - 1797828037.6) < 1


def test_role_claim_can_be_a_list():
    t = _parse({"accessToken": _jwt({ROLE_CLAIM: ["Manager", "Staff"]})}, "u")
    assert t.roles == ["Manager", "Staff"]
