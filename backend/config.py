from functools import lru_cache
import os
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Core secrets
    app_secret_key: str
    encryption_pepper: str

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

    @model_validator(mode="before")
    @classmethod
    def assemble_database_url(cls, data):
        if not isinstance(data, dict):
            return data
        url = data.get("database_url") or os.environ.get("DATABASE_URL") or ""
        host = urlparse(url.replace("postgresql+asyncpg://", "postgresql://")).hostname
        if url and host not in {None, "localhost", "127.0.0.1", "::1"}:
            return data
        pg_host = os.environ.get("PGHOST") or os.environ.get("DB_HOST")
        if not pg_host:
            return data
        user = os.environ.get("PGUSER") or os.environ.get("DB_USER") or "doadmin"
        password = os.environ.get("PGPASSWORD") or os.environ.get("DB_PASSWORD") or ""
        port = os.environ.get("PGPORT") or os.environ.get("DB_PORT") or "25060"
        dbname = os.environ.get("PGDATABASE") or os.environ.get("DB_NAME") or "defaultdb"
        data["database_url"] = (
            f"postgresql+asyncpg://{quote_plus(user)}:{quote_plus(password)}"
            f"@{pg_host}:{port}/{dbname}"
        )
        return data

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        if value.startswith("postgres://"):
            value = value.replace("postgres://", "postgresql+asyncpg://", 1)
        elif value.startswith("postgresql://"):
            value = value.replace("postgresql://", "postgresql+asyncpg://", 1)
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if host in {"", "localhost", "127.0.0.1", "::1"}:
            return value
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        if "ssl" not in query and "sslmode" not in query:
            query["ssl"] = "require"
        return urlunparse(parsed._replace(query=urlencode(query)))

    @model_validator(mode="after")
    def reject_localhost_on_paas(self):
        hosted = bool(
            os.environ.get("APP_URL") or os.environ.get("RENDER_EXTERNAL_HOSTNAME")
        )
        host = urlparse(
            self.database_url.replace("postgresql+asyncpg://", "postgresql://")
        ).hostname
        if hosted and host in {None, "localhost", "127.0.0.1", "::1"}:
            raise ValueError(
                "DATABASE_URL is still localhost. Bind ${dollarbot-db.DATABASE_URL} "
                "on the web component in the App Platform spec."
            )
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def valid_broker_list(self) -> list[str]:
        return [b.strip() for b in self.valid_brokers.split(",") if b.strip()]

    @property
    def sync_database_url(self) -> str:
        url = self.database_url.replace("+asyncpg", "+psycopg")
        parsed = urlparse(url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        if query.get("ssl") == "require" and "sslmode" not in query:
            query["sslmode"] = "require"
        query.pop("ssl", None)
        return urlunparse(parsed._replace(query=urlencode(query)))

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
