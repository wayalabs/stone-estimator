"""Application settings, loaded from environment variables and an optional .env file."""

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from stone_estimator.sql_ident import require_ident

_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# Bundled demo book. Local development and tests may use it. Production and Vercel may not.
DEMO_TENANT_ID = "example"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="STONE_ESTIMATOR_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Stone Estimator"
    # Shown on the privacy page. Set STONE_ESTIMATOR_PRIVACY_CONTACT to a monitored mailbox.
    operator_name: str = "Wayalabs LLC"
    privacy_contact: str | None = None
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    # Directory holding tax rates and per-tenant data (tenants/<id>/pricebook.yaml, branding.yaml).
    # Real tenants' branding and supplier catalogs live outside the repo; point this at that
    # directory in production. A relative path is resolved from the working directory, then
    # from the source tree, so the price books ship with the app even when the process
    # starts in another directory.
    data_dir: Path = Field(default=Path("data"), validate_default=True)
    # Price book selected when the estimate form is opened with no id. Not a shop name.
    # The documented env name is STONE_ESTIMATOR_DEFAULT_TENANT. The field name would
    # otherwise become STONE_ESTIMATOR_DEFAULT_TENANT_ID, which the runbook does not set.
    default_tenant_id: str = Field(
        default="example",
        validation_alias=AliasChoices("STONE_ESTIMATOR_DEFAULT_TENANT", "default_tenant_id"),
    )
    # SQLite for local/dev. On Postgres this is the non-owner app role, never a superuser.
    database_url: str = "sqlite:///./stone_estimator.db"
    # Owner URL for Alembic when the app URL cannot create roles or policies. Empty uses
    # database_url (SQLite, and a Postgres superuser used only to migrate).
    migration_database_url: str | None = None
    # Login role the migration grants, and the only role the app may use on Postgres.
    app_db_role: str = "stone_estimator_app"
    # Optional bootstrap key. When set, a matching X-API-Key is accepted and only its
    # hash is stored. Empty disables it. Never commit a value.
    api_key: str | None = None
    # Unauthenticated estimates allowed per client address per minute, per server
    # process. 0 turns the limit off, which has to be chosen on purpose. A serverless
    # host runs many processes, so also set a firewall rate-limit rule at the edge.
    public_estimate_rate_limit: int = Field(default=30, ge=0)
    # Header that carries the real client address behind a proxy (Vercel sets
    # X-Forwarded-For). Empty uses the socket address. Set it only when a trusted proxy
    # overwrites the header, because a client can send any value otherwise.
    client_ip_header: str | None = None
    # HMAC secret for the shop session cookie. Required in production and on Vercel.
    # Empty is allowed only for local development and pytest, which use a fixed fallback.
    session_secret: str | None = None
    # Failed or attempted shop sign-ins per client address per minute, per process.
    login_rate_limit: int = Field(default=10, ge=0)
    # Resend API key for password-reset mail. Empty disables sending. Never commit a value.
    resend_api_key: str | None = None
    # From address for password-reset mail, e.g. Stone Estimator <no-reply@wayalabs.com>.
    email_from: str | None = None
    # Public origin used in reset links. Empty falls back to the validated request origin.
    public_base_url: str | None = None
    # Stripe billing. All optional in local development and tests. Never commit values.
    stripe_secret_key: str | None = None
    stripe_webhook_secret: str | None = None
    stripe_pro_price_id: str | None = None
    stripe_pass_price_id: str | None = None
    # TODO: LLM provider settings and storage bucket once those layers exist.

    @property
    def database_config_required(self) -> bool:
        """True where tenant config (price book, branding) must come from the database.

        Production, and any Vercel deployment. There the data directory is whatever was
        bundled with the app, so reading config from it would quietly serve the wrong
        book or a book without its private settings. Elsewhere, a tenant with no
        database rows reads its files.
        """
        return self.environment == "production" or bool(os.environ.get("VERCEL"))

    def demo_tenant_blocked(self, tenant_id: str) -> bool:
        """True when this tenant is the demo book and hosted config is required."""
        return self.database_config_required and tenant_id == DEMO_TENANT_ID

    def public_estimate_tenant_id(self) -> str | None:
        """Tenant a signed-out estimate may load.

        Local development keeps ``default_tenant_id``, including the demo book.
        Production uses that default only when it names a real shop. A missing
        default, or a default of ``example``, yields None so the form cannot
        fall through to the demo book or to a caller-supplied tenant id.
        """
        if not self.database_config_required:
            return self.default_tenant_id
        if self.demo_tenant_blocked(self.default_tenant_id):
            return None
        return self.default_tenant_id

    @field_validator(
        "migration_database_url",
        "api_key",
        "client_ip_header",
        "privacy_contact",
        "session_secret",
        "resend_api_key",
        "email_from",
        "public_base_url",
        "stripe_secret_key",
        "stripe_webhook_secret",
        "stripe_pro_price_id",
        "stripe_pass_price_id",
        mode="before",
    )
    @classmethod
    def _blank_optional(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    @field_validator("data_dir", mode="before")
    @classmethod
    def _data_dir(cls, value: object) -> Path:
        if value is None or (isinstance(value, str) and not value.strip()):
            value = "data"
        return resolve_data_dir(Path(str(value)))

    @field_validator("default_tenant_id", mode="before")
    @classmethod
    def _default_tenant(cls, value: object) -> str:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "example"
        tenant_id = str(value).strip()
        if _TENANT_ID.fullmatch(tenant_id) is None:
            raise ValueError(
                "default_tenant_id must be 1-64 characters and use only letters, digits, '_' or '-'"
            )
        return tenant_id

    @field_validator("app_db_role", mode="before")
    @classmethod
    def _app_role(cls, value: object) -> str:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "stone_estimator_app"
        return require_ident(str(value))

    @field_validator("public_base_url")
    @classmethod
    def _public_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from urllib.parse import urlparse

        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("public_base_url must be an http or https origin")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("public_base_url must be an http or https origin")
        if parsed.path not in {"", "/"}:
            raise ValueError("public_base_url must be an http or https origin")
        return f"{parsed.scheme}://{parsed.netloc}"


def _is_data_dir(path: Path) -> bool:
    return (path / "tax" / "rates.yaml").is_file()


def resolve_data_dir(value: Path) -> Path:
    """Find the data directory even when the process was started elsewhere.

    An absolute path is kept. A relative path is used from the working directory
    when that directory contains the tax table, otherwise from the checkout that
    holds this package (``data/`` next to ``src/``).
    """
    raw = Path(value)
    if raw.is_absolute():
        return raw
    cwd_path = (Path.cwd() / raw).resolve()
    if _is_data_dir(cwd_path):
        return cwd_path
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = (parent / raw).resolve()
        if _is_data_dir(candidate):
            return candidate
    return cwd_path


@lru_cache
def get_settings() -> Settings:
    return Settings()
