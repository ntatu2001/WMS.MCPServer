# WMS.MCPServer
MCP server (Python, `mcp` 2.x `MCPServer`, Streamable HTTP) exposing WMS data to Claude Desktop.
Spec: docs/MCP_Server_Plan.md. Implementation plan phases 0-4 follow that spec.

- Auth: this server is its own OAuth facade; users sign in with WMS credentials, backend JWTs are
  stored Fernet-encrypted (app/auth/token_store.py). Never log or return backend tokens.
- Backend API shapes were checked against Swagger and a live backend; see tests for the shapes.
- Writes only through prepare/confirm in app/tools/writes.py; rules are the constants at its top.
- `uv sync`, `uv run pytest`, `uv run ruff check`, `uv run python -m app.main` (needs .env, see .env.example).
