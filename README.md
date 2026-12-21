# WMS.MCPServer

MCP server that lets **Claude Desktop** read WMS data and make a few confirmed changes. It talks
only to the `WMS.Backend.Practice` API, using each user's own backend JWT (no SQL, no database
credentials). Design and decisions: [docs/MCP_Server_Plan.md](docs/MCP_Server_Plan.md).

```
Claude Desktop --HTTPS, MCP Streamable HTTP--> WMS.MCPServer --Bearer <user's backend JWT>--> WMS.Backend.Practice
```

Users sign in with their WMS username and password on a page served by this server. The server
issues its own opaque OAuth tokens to Claude and keeps the backend tokens encrypted (Fernet,
SQLite). The backend stays the authority on permissions; tools are also hidden by role.

## Tools

| Tool | Roles | Purpose |
|---|---|---|
| `ping` | any | Who am I signed in as |
| `list_warehouses`, `get_warehouse` | any | Warehouses |
| `get_location_info`, `get_location_history` | Manager, Admin | Storage locations |
| `get_lot_info`, `get_lot_history`, `list_sublots` | any | Lots and sub-lots |
| `get_receipt`, `get_issue` | any | One inbound / outbound order |
| `search_orders`, `order_statistics` | any | Orders (`kind` = receipt or issue) |
| `get_warehouse_summary`, `search_locations`, `get_stock_summary` | any | Capacity and stock |
| `find_lots`, `get_inventory_movement_report`, `search_stock_takes` | any | Lots, movements, counts |
| `prepare_lot_status_change` -> `confirm_lot_status_change` | any (backend decides) | Change one lot's status in two steps |

List output is capped (50 rows, 200 for statistics) and marked `truncated`. Status changes need
`prepare` (validates, returns a `confirmation_id`) and then `confirm` (single use, 5 minutes, same
user only); every attempt is written to the `audit` table and the `wms.audit` log.

## Run locally

```bash
uv sync
cp .env.example .env     # set BACKEND_BASE_URL, PUBLIC_URL, TOKEN_ENCRYPTION_KEY
uv run python -m app.main
```

Generate the key once and keep it: losing it signs everyone out.
`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`

Try it with MCP Inspector: `npx @modelcontextprotocol/inspector`, transport **Streamable HTTP**,
URL `http://localhost:8000/mcp` (use your `PORT`), and the OAuth sign-in. Tests and lint:
`uv run pytest` and `uv run ruff check .`.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `BACKEND_BASE_URL` | `http://localhost:5000` | Backend root, no trailing slash |
| `PUBLIC_URL` | `http://localhost:8000` | Public HTTPS URL of this server. On Render it defaults to `RENDER_EXTERNAL_URL` |
| `TOKEN_ENCRYPTION_KEY` | required | Fernet key |
| `DB_PATH` | `./data/mcp.db` | Must be on a persistent disk when deployed |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | |
| `API_PREFIX` | `WarehouseAPI` | Path prefix of backend routes |
| `RATE_LIMIT_PER_MIN` | `60` | Tool calls per user per minute |

## Deploy on Render

1. Create a Web Service from this repo with the Docker runtime (or use `render.yaml`).
2. Add a **persistent disk** mounted at `/data` (needs a paid instance; on the free plan the token
   store is lost on every restart and the service sleeps, so Claude would time out).
3. Set `BACKEND_BASE_URL` (must be reachable from Render, not `localhost`) and
   `TOKEN_ENCRYPTION_KEY`. Health check path: `/healthz`.
4. A sleeping backend can take a while to answer; the server waits up to 90 s (30 s to connect).

## Add the connector in Claude Desktop

Settings > Connectors > Add custom connector, enter `https://<your-service>/mcp`, then sign in with
your WMS account when prompted. Claude asks you to approve each tool call; keep that on for
`confirm_lot_status_change`.

## Security notes

- Backend tokens are stored encrypted, never logged, never returned in tool output, never sent to Claude.
- Logs: backend URL logging and the HTTP access log are disabled; the audit log has no tokens.
- Model-supplied values only become URL path segments (percent-encoded) or query parameters.
- One SQLite file means one instance. Use Postgres before scaling out.
