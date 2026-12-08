"""Application configuration loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Jira Emulator configuration."""

    DATABASE_URL: str = "sqlite+aiosqlite:///data/jira.db"
    HOST: str = "0.0.0.0"
    PORT: int = 8080
    # strict (default) validates every credential. permissive and none are
    # explicit legacy opt-outs for fixtures: they accept unverified identities.
    AUTH_MODE: Literal["permissive", "strict", "none"] = "strict"
    IMPORT_ON_STARTUP: bool = False
    IMPORT_DIR: str = "/data/import"
    BASE_URL: str = "http://localhost:8080"
    DEFAULT_USER: str = "admin"
    LOG_LEVEL: str = "INFO"
    SEED_DATA: bool = True
    # Bootstrap admin credentials, applied only when the database is first
    # seeded (or reset). An existing admin's password and tokens are never
    # overwritten on restart; rotate them with `jira-emulator admin ...`.
    # Unset ADMIN_API_TOKEN keeps the legacy well-known default token.
    ADMIN_PASSWORD: str = "admin"
    ADMIN_API_TOKEN: str | None = None
    # Opt-in Jira Cloud company-managed project permission schemes. Requires
    # AUTH_MODE=strict; startup fails otherwise.
    JIRA_ENFORCE_PROJECT_PERMISSIONS: bool = False
    # Browser sign-in session lifetime (strict mode).
    SESSION_MAX_AGE_SECONDS: int = Field(default=12 * 3600, ge=60)
    ATTACHMENT_DIR: str = "/data/attachments"
    DESCRIPTION_MAX_LENGTH: int = Field(
        default=32767,
        ge=0,
        description="Maximum logical description characters after ADF normalization.",
    )
    # Request audit (request_audit.py): write requests kept in memory for
    # GET /api/admin/requests.  0 entries disables it.
    REQUEST_AUDIT_MAX_ENTRIES: int = Field(default=2000, ge=0)
    REQUEST_AUDIT_MAX_BODY_BYTES: int = Field(default=131072, ge=0)
    # Optional 429 fault injection (rate_limit_fault.py). Empty: off.
    RATE_LIMIT_FAULT: str = ""
    # "removed" makes the legacy search APIs return 410 as Jira Cloud's do
    # (CHANGE-2046, CHANGE-2598). The default keeps them for existing clients.
    LEGACY_SEARCH: Literal["enabled", "removed"] = "enabled"
    WEBHOOKS_ENABLED: bool = True
    WEBHOOK_ALLOW_INSECURE_HTTP: bool = False
    WEBHOOK_ALLOW_PRIVATE_NETWORKS: bool = False
    WEBHOOK_WORKER_POLL_SECONDS: float = 1.0
    WEBHOOK_MAX_CONCURRENCY: int = 20
    WEBHOOK_CONNECT_TIMEOUT_SECONDS: float = 10.0
    WEBHOOK_TOTAL_TIMEOUT_SECONDS: float = 30.0
    WEBHOOK_SECRET_KEY: str | None = None

    model_config = {"env_prefix": "", "case_sensitive": True}


@lru_cache
def get_settings() -> Settings:
    return Settings()
