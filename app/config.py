import os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    backend_base_url: str = "http://localhost:5000"
    public_url: str = "http://localhost:8000"
    token_encryption_key: str = ""
    db_path: str = "./data/mcp.db"
    host: str = "0.0.0.0"
    port: int = 8000

    # Backend endpoints (relative to backend_base_url). Verify against WMS.Backend.Practice.
    login_path: str = "WarehouseAPI/Auth/Login"
    refresh_path: str = "WarehouseAPI/Auth/Refresh"
    api_prefix: str = "WarehouseAPI"
    rate_limit_per_min: int = 60

    backend_timeout_s: float = 90.0
    backend_connect_timeout_s: float = 30.0

    access_token_ttl_s: int = 3600
    auth_code_ttl_s: int = 300
    pending_auth_ttl_s: int = 600


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # On Render the public URL is provided; use it unless PUBLIC_URL was set explicitly.
    render_url = os.environ.get("RENDER_EXTERNAL_URL")
    if render_url and "PUBLIC_URL" not in os.environ:
        settings.public_url = render_url
    return settings
