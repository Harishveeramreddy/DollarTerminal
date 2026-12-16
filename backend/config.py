import os
from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings

from backend.utils.production_config import validate_production_config


class Settings(BaseSettings):
    # "production" enables fail-fast validation of core secrets/database.
    app_env: str = "development"

    # Core secrets
    app_secret_key: str = Field(repr=False)
    encryption_pepper: str = Field(repr=False)

    # Database
    database_url: str = "postgresql+asyncpg://postgres:123456@localhost:5432/openbull"

    # Server
    backend_host: str = "127.0.0.1"
    backend_port: int = 8000
    frontend_url: str = "http://127.0.0.1:5173"
    flask_debug: bool = False

    # CORS
    cors_origins: str = "http://127.0.0.1:5173,http://localhost:5173"

    # Brokers
    valid_brokers: str = "upstox,zerodha"

    # Logging
    log_level: str = "INFO"
    log_to_file: bool = True
    log_dir: str = "logs"
    log_colors: bool = True
    # File rotation. Total on-disk footprint per log file is bounded by
    # (backup_count + 1) * max_mb. Defaults give a 100 MB hard cap per file
    # (openbull.log and openbull-error.log each), 200 MB total on disk.
    log_file_max_mb: int = 10
    log_file_backup_count: int = 9
    # DB-backed error sink. Worker trims the `error_logs` table down to this
    # many rows after every batch of inserts, bounding table growth.
    error_log_db_max_rows: int = 50000
    # DB-backed API request log. Stores one row per *authenticated* request;
    # worker trims to this row count so attacker floods cannot blow up the
    # table (they also get skipped at the middleware because they never pass
    # auth). At ~2 KB/row this caps the table around 200 MB.
    api_log_db_max_rows: int = 100000

    # Rate limits
    login_rate_limit_min: str = "5 per minute"
    login_rate_limit_hour: str = "25 per hour"
    api_rate_limit: str = "50 per second"
    order_rate_limit: str = "10 per second"

    # Session
    session_expiry_time: str = "03:00"
    # Set True when serving over HTTPS (production). Leave False for local
    # http://127.0.0.1 dev so the browser actually sends the cookie.
    cookie_secure: bool = False

    # WebSocket Proxy
    websocket_host: str = "127.0.0.1"
    websocket_port: int = 8765
    websocket_url: str = "ws://127.0.0.1:8765"
    zmq_host: str = "127.0.0.1"
    zmq_port: int = 5555

    # Redis (cache backend)
    redis_url: str = "redis://127.0.0.1:6379/0"

    # WebSocket Connection Pooling
    max_symbols_per_websocket: int = 1000
    max_websocket_connections: int = 3
    enable_connection_pooling: bool = True

    # QuotaGuard Static IP. Optional. When set, broker REST and market-data
    # WebSockets egress through this HTTP proxy so a broker can whitelist a
    # fixed address. Leave empty for local development.
    # http://username:password@host:9293
    quotaguardstatic_url: str = Field(default="", repr=False)

    # Upstox TOTP auto-login. Disabled by default; the enabled flag is the
    # kill switch. PIN/TOTP secret are env-only and excluded from reprs.
    upstox_auto_login_enabled: bool = False
    upstox_pin: str = Field(default="", repr=False)
    upstox_totp_secret: str = Field(default="", repr=False)
    # User id, username, or email selecting the Upstox config to log in.
    # Empty is allowed only when exactly one Upstox config exists.
    upstox_auto_login_user: str = ""
    # Fail closed when the static-IP proxy is missing (local testing aside).
    upstox_auto_login_require_proxy: bool = True
    # Optional redacted success/failure alert webhook.
    alert_webhook_url: str = Field(default="", repr=False)

    @model_validator(mode="after")
    def validate_production(self):
        errors = validate_production_config({
            "app_env": self.app_env,
            "app_secret_key": self.app_secret_key,
            "encryption_pepper": self.encryption_pepper,
            "database_url": self.database_url,
        })
        if errors:
            raise ValueError("; ".join(errors))
        return self

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        if value.startswith("postgres://"):
            return value.replace("postgres://", "postgresql+asyncpg://", 1)
        if value.startswith("postgresql://"):
            return value.replace("postgresql://", "postgresql+asyncpg://", 1)
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def valid_broker_list(self) -> list[str]:
        return [b.strip() for b in self.valid_brokers.split(",") if b.strip()]

    @property
    def sync_database_url(self) -> str:
        return self.database_url.replace("+asyncpg", "+psycopg")

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # Keep the URL on QUOTAGUARDSTATIC_URL only. pydantic can load it from
    # .env without exporting it, and the broker clients read it from here.
    # It is intentionally not copied to HTTP_PROXY.
    if settings.quotaguardstatic_url.strip():
        os.environ["QUOTAGUARDSTATIC_URL"] = settings.quotaguardstatic_url.strip()
    from backend.utils.outbound_proxy import activate_quotaguard

    activate_quotaguard(os.environ.get("QUOTAGUARDSTATIC_URL", ""))
    return settings
