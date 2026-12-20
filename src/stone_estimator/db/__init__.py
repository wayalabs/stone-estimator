"""Persistence: SQLAlchemy 2 models, tenant-scoped repository, and Postgres RLS.

Every tenant-scoped table carries ``tenant_id``, including ``api_keys`` and
``shop_users``. Application code reads and writes through ``TenantRepository``.
On Postgres, ``get_db`` and quote auth bind ``app.tenant_id`` for the request
so row-level security applies even when that repository is bypassed.
"""

from stone_estimator.db.deps import TenantContext, get_db, require_api_key
from stone_estimator.db.models import (
    ApiKeyRow,
    Base,
    CustomerRow,
    QuoteRow,
    SupplierCatalogRow,
    Tenant,
    TenantBrandFileRow,
    TenantPricebookRow,
)
from stone_estimator.db.repository import TenantRepository, create_tenant
from stone_estimator.db.session import (
    bind_tenant,
    dispose_engine,
    get_session_factory,
    make_engine,
    make_session_factory,
    open_tenant_session,
)

__all__ = [
    "ApiKeyRow",
    "Base",
    "CustomerRow",
    "QuoteRow",
    "SupplierCatalogRow",
    "Tenant",
    "TenantBrandFileRow",
    "TenantContext",
    "TenantPricebookRow",
    "TenantRepository",
    "bind_tenant",
    "create_tenant",
    "dispose_engine",
    "get_db",
    "get_session_factory",
    "make_engine",
    "make_session_factory",
    "open_tenant_session",
    "require_api_key",
]
