import json
import time

import httpx
import pytest
from cryptography.fernet import Fernet
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError

from app.auth import backend_login
from app.auth.backend_login import BackendTokens
from app.config import get_settings

requests: list[httpx.Request] = []


def handler(request: httpx.Request) -> httpx.Response:
    requests.append(request)
    path = request.url.path
    if path.endswith("Warehouse/GetAllWarehouseNameId"):
        return httpx.Response(200, json=[{"id": i, "name": f"W{i}"} for i in range(80)])
    if "GetMaterialLotById" in path:
        return httpx.Response(200, json={"lotNumber": "L1"})
    if "GetQuantityByMaterialLotId" in path:
        return httpx.Response(200, json={"data": 12})
    if "InventoryReport/SearchOrders" in path:
        return httpx.Response(200, json=[{"id": 1}])
    if "InventoryReport/OrderStatistics" in path:
        return httpx.Response(200, json=[{"g": i} for i in range(300)])
    if "GetInforByLocationId" in path:
        return httpx.Response(403)
    return httpx.Response(404)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("BACKEND_BASE_URL", "http://backend")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "5")
    get_settings.cache_clear()
    requests.clear()
    from app.main import build_server
    server, provider = build_server(httpx.MockTransport(handler))
    yield server, provider
    get_settings.cache_clear()


def data(result):
    return json.loads(result.content[0].text)


def sign_in(provider, roles, expires_in=900, sid="s1"):
    provider.store.save_session(sid, BackendTokens(
        "jwt-" + sid, "refresh", time.time() + expires_in, "alice", roles))
    tok = AccessToken(token="t", client_id="c", scopes=[], claims={"session_id": sid})
    return auth_context_var.set(AuthenticatedUser(tok))


async def names(server):
    return {t.name for t in await server.list_tools()}


async def test_staff_does_not_see_manager_tools(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    visible = await names(server)
    assert "list_warehouses" in visible and "get_location_info" not in visible
    with pytest.raises(ToolError):
        await server.call_tool("get_location_info", {"location_id": "1"})
    assert not requests  # blocked before reaching the backend


async def test_manager_sees_all(env):
    server, provider = env
    sign_in(provider, ["Manager"])
    assert {"get_location_info", "get_location_history", "list_warehouses"} <= await names(server)


async def test_list_is_capped_and_bearer_is_user_jwt(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    result = await server.call_tool("list_warehouses", {})
    payload = data(result)
    assert len(payload["rows"]) == 50 and payload["total"] == 80 and payload["truncated"] is True
    assert requests[0].headers["authorization"] == "Bearer jwt-s1"
    assert "jwt-s1" not in str(result)


async def test_lot_info_combines_two_calls(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    result = await server.call_tool("get_lot_info", {"lot_number": "L1"})
    assert data(result) == {"lot": {"lotNumber": "L1"}, "quantity": 12}


async def test_path_injection_is_encoded_or_rejected(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    with pytest.raises(ToolError):
        await server.call_tool("get_lot_info", {"lot_number": ".."})
    await server.call_tool("get_lot_info", {"lot_number": "a/../../Auth/Login"})
    assert requests and all("/Auth/" not in r.url.raw_path.decode() for r in requests)
    assert "a%2F..%2F..%2FAuth%2FLogin" in requests[0].url.raw_path.decode()


async def test_backend_403_becomes_tool_error(env):
    server, provider = env
    sign_in(provider, ["Manager"])
    with pytest.raises(ToolError, match="not allowed"):
        await server.call_tool("get_location_info", {"location_id": "9"})


async def test_expired_backend_token_refreshes(env, monkeypatch):
    server, provider = env
    sign_in(provider, ["Staff"], expires_in=-10)

    async def fake_refresh(settings, tokens):
        return BackendTokens("jwt-new", "refresh", time.time() + 900, "alice", tokens.roles)

    monkeypatch.setattr(backend_login, "refresh", fake_refresh)
    await server.call_tool("list_warehouses", {})
    assert requests[-1].headers["authorization"] == "Bearer jwt-new"


async def test_refresh_failure_ends_session(env, monkeypatch):
    server, provider = env
    sign_in(provider, ["Staff"], expires_in=-10)

    async def boom(settings, tokens):
        raise backend_login.BackendAuthError("nope")

    monkeypatch.setattr(backend_login, "refresh", boom)
    with pytest.raises(ToolError, match="expired"):
        await server.call_tool("list_warehouses", {})
    assert provider.store.get_session("s1") is None  # next MCP request gets 401


async def test_rate_limit(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    for _ in range(5):
        await server.call_tool("list_warehouses", {})
    with pytest.raises(ToolError, match="Too many"):
        await server.call_tool("list_warehouses", {})


async def test_search_orders_maps_params_and_repeats_status(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    await server.call_tool("search_orders", {
        "kind": "receipt", "status": ["Pending", "Done"], "from_date": "2026-01-01", "limit": 10})
    q = requests[-1].url.params
    assert q.get_list("status") == ["Pending", "Done"]
    assert q["from"] == "2026-01-01" and q["limit"] == "10" and q["kind"] == "receipt"
    assert "to" not in q and "orderId" not in q


async def test_bad_date_and_limit_rejected_before_backend(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    with pytest.raises(ToolError):
        await server.call_tool("search_orders", {"kind": "receipt", "from_date": "yesterday"})
    with pytest.raises(ToolError):
        await server.call_tool("search_orders", {"kind": "receipt", "limit": 5000})
    with pytest.raises(ToolError):
        await server.call_tool("search_orders", {"kind": "receipt", "bogus": 1})  # extra args forbidden
    assert not requests


async def test_statistics_use_larger_cap(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    payload = data(await server.call_tool("order_statistics", {"kind": "issue", "group_by": "month"}))
    assert len(payload["rows"]) == 200 and payload["truncated"] is True


async def test_location_history_is_manager_only(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    assert "get_location_history" not in await names(server)


async def test_enum_values_are_validated_locally(env):
    server, provider = env
    sign_in(provider, ["Staff"])
    for tool, args in [("search_orders", {"kind": "both"}),
                       ("search_orders", {"kind": "receipt", "status": ["Open"]}),
                       ("order_statistics", {"kind": "receipt"}),  # group_by required
                       ("get_inventory_movement_report", {"from_date": "2026-01-01"})]:
        with pytest.raises(ToolError):
            await server.call_tool(tool, args)
    assert not requests


async def test_report_objects_keep_fields_and_cap_rows(env):
    from app.tools.report_tools import _shape
    out = _shape({"totalMatched": 300, "truncated": False,
                  "rows": list(range(120))}, 50)
    assert out["totalMatched"] == 300 and len(out["rows"]) == 50 and out["truncated"] is True
    assert _shape({"a": 1}, 50) == {"a": 1}


async def test_blank_optional_arguments_are_treated_as_missing(env):
    # MCP Inspector sends "" for empty optional fields.
    server, provider = env
    sign_in(provider, ["Admin"])
    await server.call_tool("search_orders", {"kind": "issue", "status": "", "order_id": ""})
    assert "status" not in requests[-1].url.params and "orderId" not in requests[-1].url.params
    with pytest.raises(ToolError):  # a blank *required* argument is still rejected
        await server.call_tool("search_orders", {"kind": ""})
