"""Engine and session factory. SQLite for local/dev, Postgres with tenant RLS.

On Postgres every transaction runs ``SELECT set_config('app.tenant_id', ..., true)``
(``SET LOCAL``). The setting ends when the transaction ends, so a connection returned
to the pool cannot keep the previous request's tenant. Row-level security then hides
every other tenant's rows. The app must connect as the non-owner role created by the
migration (``Settings.app_db_role``); superusers and ``BYPASSRLS`` bypass policies.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, bindparam, create_engine, event, text
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from stone_estimator.config import get_settings
from stone_estimator.db.models import tenant_scoped_table_names
from stone_estimator.sql_ident import require_ident

TENANT_SETTING = "app.tenant_id"
LOGIN_EMAIL_SETTING = "app.login_email"
RESET_TOKEN_SETTING = "app.reset_token_hash"
STRIPE_CUSTOMER_SETTING = "app.stripe_customer_id"
STRIPE_SUBSCRIPTION_SETTING = "app.stripe_subscription_id"
STRIPE_WEBHOOK_SETTING = "app.stripe_webhook_event"
_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_TOKEN_HASH = re.compile(r"^[0-9a-f]{64}$")
_STRIPE_ID = re.compile(r"^[A-Za-z0-9_]{1,255}$")

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None


def validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or _TENANT_ID.fullmatch(tenant_id) is None:
        raise ValueError(
            "tenant_id must be 1-64 characters and use only letters, digits, '_' or '-'"
        )
    return tenant_id


def make_engine(url: str) -> Engine:
    engine = create_engine(url, pool_pre_ping=url.startswith("postgresql"))
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _record) -> None:  # SQLite enforces FKs only when asked
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def bind_tenant(session: Session, tenant_id: str) -> None:
    """Record the tenant on this session and apply it if a transaction is open.

    Bind before the first query. A Postgres transaction that starts without a tenant
    raises, rather than running with row-level security matching no rows.
    """
    tenant_id = validate_tenant_id(tenant_id)
    current = session.info.get("tenant_id")
    if current is not None and current != tenant_id:
        raise PermissionError("session is bound to a different tenant")
    session.info["tenant_id"] = tenant_id
    if session.in_transaction():
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            _apply_tenant_setting(connection, tenant_id)


def bind_login_email(session: Session, email: str) -> None:
    """Allow a sign-in lookup by email before the tenant is known.

    Postgres row-level security on ``shop_users`` has a SELECT policy that
    matches ``app.login_email``. Writes still need ``app.tenant_id``.
    """
    cleaned = email.strip().lower()
    if not cleaned:
        raise ValueError("email is required")
    session.info["login_email"] = cleaned
    if session.in_transaction():
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            _apply_login_email(connection, cleaned)


def bind_stripe_customer_id(session: Session, customer_id: str) -> None:
    """Allow a billing lookup by Stripe customer id before the tenant is known."""
    cleaned = _require_stripe_id(customer_id, "customer")
    session.info["stripe_customer_id"] = cleaned
    if session.in_transaction():
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            _apply_setting(connection, STRIPE_CUSTOMER_SETTING, cleaned)


def bind_stripe_subscription_id(session: Session, subscription_id: str) -> None:
    """Allow a billing lookup by Stripe subscription id before the tenant is known."""
    cleaned = _require_stripe_id(subscription_id, "subscription")
    session.info["stripe_subscription_id"] = cleaned
    if session.in_transaction():
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            _apply_setting(connection, STRIPE_SUBSCRIPTION_SETTING, cleaned)


def bind_stripe_webhook_event(session: Session, event_id: str) -> None:
    """Mark a verified Stripe webhook so the idempotency table can be written."""
    cleaned = _require_stripe_id(event_id, "event")
    session.info["stripe_webhook_event"] = cleaned
    if session.in_transaction():
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            _apply_setting(connection, STRIPE_WEBHOOK_SETTING, cleaned)


def bind_reset_token_hash(session: Session, token_hash: str) -> None:
    """Allow a reset-token lookup by hash before the tenant is known.

    Postgres row-level security on ``password_reset_tokens`` has a SELECT
    policy that matches ``app.reset_token_hash``. Writes still need
    ``app.tenant_id``.
    """
    cleaned = token_hash.strip().lower()
    if _TOKEN_HASH.fullmatch(cleaned) is None:
        raise ValueError("reset token hash is invalid")
    session.info["reset_token_hash"] = cleaned
    if session.in_transaction():
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            _apply_reset_token_hash(connection, cleaned)


@contextmanager
def open_tenant_session(factory: sessionmaker[Session], tenant_id: str) -> Iterator[Session]:
    """Open a session bound to one tenant. Commits on success, rolls back on error."""
    session = factory()
    try:
        bind_tenant(session, tenant_id)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def open_login_session(factory: sessionmaker[Session], email: str) -> Iterator[Session]:
    """Open a session that can read one shop user by email."""
    session = factory()
    try:
        bind_login_email(session, email)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def open_webhook_session(
    factory: sessionmaker[Session],
    event_id: str,
    *,
    customer_id: str | None = None,
    subscription_id: str | None = None,
) -> Iterator[Session]:
    """Open a session that can record a Stripe event and look up billing by Stripe id."""
    session = factory()
    try:
        bind_stripe_webhook_event(session, event_id)
        if customer_id:
            bind_stripe_customer_id(session, customer_id)
        if subscription_id:
            bind_stripe_subscription_id(session, subscription_id)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def open_reset_session(factory: sessionmaker[Session], token_hash: str) -> Iterator[Session]:
    """Open a session that can read one password-reset token by hash."""
    session = factory()
    try:
        bind_reset_token_hash(session, token_hash)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session_factory() -> sessionmaker[Session]:
    """Process-local factory for the app database URL.

    The first call on Postgres checks that this connection is the non-owner app role
    and that tenant-scoped tables have forced row-level security.
    """
    global _engine, _factory
    if _factory is not None:
        return _factory
    engine = make_engine(get_settings().database_url)
    try:
        if engine.dialect.name == "postgresql":
            _assert_postgres_app_role(engine)
    except Exception:
        engine.dispose()
        raise
    _engine = engine
    _factory = make_session_factory(engine)
    return _factory


def dispose_engine() -> None:
    """Close the process-local engine, if get_session_factory created one."""
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _factory = None


def _apply_tenant_setting(connection: Connection, tenant_id: str) -> None:
    connection.execute(
        text("SELECT set_config(CAST(:setting AS text), CAST(:tenant_id AS text), true)"),
        {"setting": TENANT_SETTING, "tenant_id": tenant_id},
    ).scalar()


def _apply_login_email(connection: Connection, email: str) -> None:
    connection.execute(
        text("SELECT set_config(CAST(:setting AS text), CAST(:email AS text), true)"),
        {"setting": LOGIN_EMAIL_SETTING, "email": email},
    ).scalar()


def _apply_reset_token_hash(connection: Connection, token_hash: str) -> None:
    _apply_setting(connection, RESET_TOKEN_SETTING, token_hash)


def _apply_setting(connection: Connection, setting: str, value: str) -> None:
    connection.execute(
        text("SELECT set_config(CAST(:setting AS text), CAST(:value AS text), true)"),
        {"setting": setting, "value": value},
    ).scalar()


def _require_stripe_id(raw: str, kind: str) -> str:
    cleaned = raw.strip()
    if _STRIPE_ID.fullmatch(cleaned) is None:
        raise ValueError(f"stripe {kind} id is invalid")
    return cleaned


def _on_transaction_begin(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    if connection.dialect.name != "postgresql":
        return
    tenant_id = session.info.get("tenant_id")
    login_email = session.info.get("login_email")
    reset_token_hash = session.info.get("reset_token_hash")
    stripe_customer_id = session.info.get("stripe_customer_id")
    stripe_subscription_id = session.info.get("stripe_subscription_id")
    stripe_webhook_event = session.info.get("stripe_webhook_event")
    if tenant_id:
        _apply_tenant_setting(connection, str(tenant_id))
        _apply_optional_lookups(
            connection,
            login_email=login_email,
            reset_token_hash=reset_token_hash,
            stripe_customer_id=stripe_customer_id,
            stripe_subscription_id=stripe_subscription_id,
            stripe_webhook_event=stripe_webhook_event,
        )
        return
    if (
        login_email
        or reset_token_hash
        or stripe_customer_id
        or stripe_subscription_id
        or stripe_webhook_event
    ):
        _apply_optional_lookups(
            connection,
            login_email=login_email,
            reset_token_hash=reset_token_hash,
            stripe_customer_id=stripe_customer_id,
            stripe_subscription_id=stripe_subscription_id,
            stripe_webhook_event=stripe_webhook_event,
        )
        return
    if transaction.nested:
        return
    raise RuntimeError(
        "Postgres session is not tenant-bound. "
        "Call bind_tenant() or open it with get_db() / open_tenant_session()."
    )


def _apply_optional_lookups(
    connection: Connection,
    *,
    login_email: object,
    reset_token_hash: object,
    stripe_customer_id: object,
    stripe_subscription_id: object,
    stripe_webhook_event: object,
) -> None:
    if login_email:
        _apply_login_email(connection, str(login_email))
    if reset_token_hash:
        _apply_reset_token_hash(connection, str(reset_token_hash))
    if stripe_customer_id:
        _apply_setting(connection, STRIPE_CUSTOMER_SETTING, str(stripe_customer_id))
    if stripe_subscription_id:
        _apply_setting(connection, STRIPE_SUBSCRIPTION_SETTING, str(stripe_subscription_id))
    if stripe_webhook_event:
        _apply_setting(connection, STRIPE_WEBHOOK_SETTING, str(stripe_webhook_event))


def _register_tenant_listener() -> None:
    if event.contains(Session, "after_begin", _on_transaction_begin):
        return
    event.listen(Session, "after_begin", _on_transaction_begin)


def _assert_postgres_app_role(engine: Engine) -> None:
    role = require_ident(get_settings().app_db_role)
    tables = tenant_scoped_table_names()
    stmt = text(
        """
        SELECT c.relname AS relname,
               c.relrowsecurity AS relrowsecurity,
               c.relforcerowsecurity AS relforcerowsecurity,
               pg_get_userbyid(c.relowner) AS owner
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind = 'r'
          AND c.relname IN :names
        """
    ).bindparams(bindparam("names", expanding=True))
    with engine.connect() as conn:
        role_row = conn.execute(
            text(
                """
                SELECT rolname, rolsuper, rolbypassrls
                FROM pg_roles
                WHERE rolname = current_user
                """
            )
        ).one()
        found = {row.relname: row for row in conn.execute(stmt, {"names": list(tables)})}
    if role_row.rolname != role or role_row.rolsuper or role_row.rolbypassrls:
        raise RuntimeError(
            "Postgres app connections must use the non-owner role "
            f"{role} without superuser or BYPASSRLS so row-level security applies. "
            f"This connection is {role_row.rolname}."
        )
    missing = [name for name in tables if name not in found]
    if missing:
        joined = ", ".join(missing)
        raise RuntimeError(
            f"Postgres is missing tenant tables ({joined}). "
            "Run alembic upgrade head before serving database requests."
        )
    for name, row in found.items():
        if row.owner == role:
            raise RuntimeError(
                f"{role} owns {name}. Row-level security requires a non-owner app role."
            )
        if not row.relrowsecurity or not row.relforcerowsecurity:
            raise RuntimeError(
                f"{name} does not have FORCE ROW LEVEL SECURITY. Run alembic upgrade head."
            )


_register_tenant_listener()
