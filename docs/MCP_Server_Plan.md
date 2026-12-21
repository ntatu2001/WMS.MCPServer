# WMS.MCPServer: Plan

Spec for the new repository `WMS.MCPServer`: an MCP server that exposes WMS data and a few confirmed actions to Claude Desktop. Written in `WMS.AIService` because the tool definitions, data rules and safety rules come from here. Companion document: `docs/Backend_Aggregation_Endpoints.md` (new endpoints that `WMS.Backend.Practice` must provide).

## 1. Context

Today users ask about the WMS through the chat UI of `WMS.AIService`: the service calls Claude, and its tools run read-only SQL and call the backend. The goal is to let users work with the WMS directly in **Claude Desktop** (custom connector), without that UI. `WMS.MCPServer` is independent of `WMS.AIService`.

Decisions made with the owner:

| Topic | Decision |
|---|---|
| Transport | Remote Streamable HTTP, deployed as a service, added in Claude Desktop under Settings > Connectors |
| Data access | Only the backend API `WMS.Backend.Practice`, with the signed-in user's JWT. No SQL, no database credentials |
| Scope | Read tools plus a few write actions that need confirmation |
| Aggregated data | New endpoints in `WMS.Backend.Practice` (see the companion document), not computed in the MCP server |

## 2. Feasibility

Feasible. The risk is concentrated in authentication.

| Area | Assessment |
|---|---|
| Read tools (warehouses, locations, lots, sub-lots, logs, orders, stock takes) | Easy. The backend already has the endpoints and enforces roles with `[Authorize(Roles=...)]`. |
| Aggregated tools (order statistics, stock summary, fill rate, movement report) | Gap. `WMS.AIService` does these in SQL; the backend has no equivalent. Solved by the companion document. |
| Write tools | `InventoryReceiptLot/UpdateReceiptLotStatus` and `InventoryIssueLot/UpdateIssueLotStatus` exist. Doable, but needs a safe two-step design (section 6). |
| OAuth for a remote connector | Hardest part. A Claude Desktop remote connector expects the MCP server to be an OAuth 2.1 protected resource (PKCE, metadata discovery, usually Dynamic Client Registration). The backend only has `Auth/Login`, `Auth/Refresh`, `Auth/Logout` (username and password). So the MCP server must act as an authorization server that wraps the backend login. |
| Infrastructure | The server needs a public HTTPS URL (Anthropic calls it from the cloud, not from the user's machine). The backend must be reachable from it. A backend on a free plan may be asleep: keep a long timeout (AIService uses 90 s, 30 s to connect). |

Risks and mitigations:

1. **OAuth does not match the current spec.** The MCP and connector specs change quickly. Phase 0 is a spike (a `ping` tool plus minimal OAuth) tested with the real Claude Desktop before any tool is built. Check the current MCP authorization docs at that time.
2. **Storing the user's backend tokens.** Encrypt at rest, never log, expire with the backend refresh token.
3. **Prompt injection through data** (material names, notes typed by other people) leading to a wrong write. Write tools are always two steps, and Claude Desktop asks the user to approve each tool call.
4. **No per-warehouse restriction.** `WMS.AIService` has the `allowed_warehouses()` hook but it returns "all" today. The MCP server relies fully on the backend for permissions, so if the backend later restricts by warehouse, the MCP server follows automatically.

## 3. Architecture

```text
Claude Desktop --HTTPS, MCP Streamable HTTP, Bearer <MCP token>--> WMS.MCPServer
  WMS.MCPServer = OAuth authorization server facade + MCP resource server
    /authorize   -> WMS login page (username, password) -> backend POST WarehouseAPI/Auth/Login
    /token, /register (DCR), /.well-known/oauth-*   (PKCE S256)
    /mcp         -> tools -> httpx -> WMS.Backend.Practice (Authorization: Bearer <user's backend JWT>)
```

**Stack:** Python, the official `mcp` SDK (FastMCP), `httpx`, `pydantic`, `uv`. Same stack as `WMS.AIService`, so its tool patterns carry over (`Args` with `extra="forbid"`, `ToolError`, `segment()`, `api_get()`, `cap()`/`page()`). The SDK has a hook for an OAuth provider (`OAuthAuthorizationServerProvider`).

**Tokens.** The MCP server issues its own opaque access and refresh tokens. Each maps to the user's backend token pair, stored encrypted (Fernet) in a small store (SQLite; Postgres if it must scale). On a tool call it looks up the backend token and refreshes it through `Auth/Refresh` when expired. If the refresh fails, it returns 401 so Claude restarts the OAuth flow. Never forward the MCP token to the backend, and never expose the backend JWT to Claude (confused deputy).

**Roles.** Read the role from the backend JWT claim `http://schemas.microsoft.com/ws/2008/06/identity/claims/role` (a string, or a list). Use it to hide tools in `list_tools` and to check again on the call, as `_allowed` and `execute_tool` do in `WMS.AIService`. The backend remains the final check. Prefer reading the roles from the backend login response so the MCP server does not need the JWT signing key. If it must decode the JWT, it needs that key, so avoid it.

## 4. Tools

All tool descriptions are in English. Output is capped (`MAX_ROWS = 50`, `MAX_STATISTIC_ROWS = 200`) and carries `truncated`, as `page()` and `cap()` do in `WMS.AIService`. Model-supplied values only become path segments (through `segment()`) or query parameters, never raw URL text.

### Phase 1: read (`readOnlyHint = true`)

Backed by existing endpoints:

| Tool | Backend endpoint | Roles |
|---|---|---|
| `list_warehouses` | `Warehouse/GetAllWarehouseNameId` | any |
| `get_warehouse` | `Warehouse/GetWarehouseById/{id}` | any |
| `get_location_info` | `Location/GetInforByLocationId/{id}` | Manager, Admin |
| `get_location_history` | `Location/GetStockLocationHistoriesByLocationId` | Manager, Admin |
| `get_lot_info` | `MaterialLot/GetMaterialLotById/{lot}` + `GetQuantityByMaterialLotId/{lot}` | any |
| `get_lot_history` | `InventoryLog/GetInventoryLogByLotNumber/{lot}` | any |
| `list_sublots` | `MaterialSubLot/GetMaterialSubLotsByLotNumber/{lot}` and `.../GetMaterialSubLotsByLocationId/{id}` | any |
| `get_receipt`, `get_issue`, `list_receipts`, `list_issues` | `InventoryReceipt/*`, `InventoryIssue/*` | check roles per endpoint |
| `search_stock_takes` | `StockTake/GetAllStockTakes`, `GetStockTakeById/{id}` (or the new endpoint) | check |

Roles in this table come from the backend attributes at the time of writing; the MCP server should still hide tools using the same rule and let the backend decide.

Backed by the new backend endpoints (Phase 2 below, specified in `docs/Backend_Aggregation_Endpoints.md`):
`search_orders`, `get_order_detail`, `order_statistics`, `get_warehouse_summary`, `search_locations`, `get_stock_summary`, `find_lots`, `get_inventory_movement_report`, `search_stock_takes`.

Not included: `search_documents` (RAG). It needs Voyage and pgvector from `WMS.AIService`. If wanted later, the MCP server calls `WMS.AIService` as another upstream.

### Phase 2: write with confirmation (`destructiveHint = true`)

`update_lot_status` for one receipt or issue lot, in two tools:

1. `prepare_lot_status_change(kind, order_id, lot_id, status)`: reads the lot and validates it. Rules from `app/rag/ui_tools.py`: `Done` and `Pending` lots cannot be changed; the lot must not already have the target status; an issue lot can become `Done` only when the available quantity covers the lot quantity. Returns a description built from the validated data (never from model text) and a short-lived `confirmation_id` bound to the user and the exact parameters.
2. `confirm_lot_status_change(confirmation_id)`: only this tool calls `InventoryReceiptLot/UpdateReceiptLotStatus` or `InventoryIssueLot/UpdateIssueLotStatus`.

Rules:
- Claude Desktop shows its own approval for each tool call; the two-step design is the second guard, not a replacement.
- Write an audit log (user, tool, parameters, result). No tokens in the log.
- No tool sets order status: the backend derives it from lot statuses.
- A confirmation expires (for example after 5 minutes), works once, and fails for another user.

## 5. Phases

| Phase | Content | Exit criterion |
|---|---|---|
| 0. Spike (1-2 days) | Repo skeleton, FastMCP with `ping`, minimal OAuth against the real backend login, HTTPS deploy, add the connector in Claude Desktop | Sign in from Claude Desktop and call `ping`. If OAuth cannot pass, stop and rethink |
| 1. Read tools | Tools backed by existing endpoints, role filtering, per-user rate limit, tests with a fake backend (`httpx.MockTransport`) | Question Catalog items that need only existing endpoints are answered |
| 2. Aggregated tools | Wait for the backend endpoints, then add the tools | Remaining Question Catalog items answered |
| 3. Write with confirmation | The two-step lot status change, audit log | Tests for: no write without confirm, wrong user, expired confirmation |
| 4. Operations | Dockerfile, CI (ruff and pytest like `WMS.AIService`), README with connector steps, `/healthz`, logs without tokens | Deployed and used by a real account |

The questions the tools must answer are in `docs/AI_Chatbot_Question_Catalog.md`.

## 6. Repository layout

```text
WMS.MCPServer/
  CLAUDE.md, README.md, pyproject.toml, Dockerfile
  app/
    main.py          FastMCP app, OAuth routes, lifespan (httpx client, token store)
    config.py        BACKEND_BASE_URL, PUBLIC_URL, TOKEN_ENCRYPTION_KEY, ...
    auth/            oauth_provider.py, login_page.py, token_store.py (Fernet), backend_login.py
    backend.py       api_get / api_put, segment(), ToolError, timeouts
    tools/           warehouses.py, lots.py, orders.py, stock_takes.py, writes.py, registry.py
  tests/
```

Ideas to copy selectively from `WMS.AIService` (do not depend on it): `app/rag/tool_base.py` (`Tool`, `ToolError`, `segment`, `api_get`, `cap`, `page`), `app/core/security.py` (`ROLE_CLAIM`, `User`), `app/rag/ui_tools.py` (validation before a write), `app/rag/warehouse_tools.py` (argument models).

## 7. Verification

- Unit tests with a fake backend: role filtering, two-step write, token expiry leads to refresh or 401.
- OAuth: run MCP Inspector against the server (discovery, DCR, PKCE) before trying Claude Desktop.
- End to end by hand: add the connector, sign in as Admin, Manager and Staff, ask the Question Catalog questions, confirm that Staff does not see Manager or Admin tools, run a lot status change (approval plus confirm).
- Security: logs contain no tokens; backend tokens never appear in tool output.

## 8. Open questions

- Where to deploy (next to `wms-deploy`, which domain and HTTPS)? Decide before Phase 0.
- Should Staff use the MCP server, or only Manager and Admin?
- Token store: SQLite on one instance is enough to start; decide when a second instance is needed.
