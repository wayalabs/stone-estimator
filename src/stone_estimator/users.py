"""Shop user accounts and the operator CLI.

Accounts can be created by the operator CLI or by self-serve signup at /signup.

    python -m stone_estimator.users create --tenant <id> --email <email>
    python -m stone_estimator.users list --tenant <id>
    python -m stone_estimator.users disable --tenant <id> --email <email>
"""

from __future__ import annotations

import argparse
import getpass
import secrets
import sys

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from stone_estimator.db.models import ShopUserRow, Tenant
from stone_estimator.db.repository import NotFound
from stone_estimator.db.session import (
    get_session_factory,
    open_login_session,
    open_tenant_session,
    validate_tenant_id,
)
from stone_estimator.passwords import hash_password, normalize_email, verify_password


def create_shop_user(session: Session, tenant_id: str, email: str, password: str) -> ShopUserRow:
    tenant_id = validate_tenant_id(tenant_id)
    normalized = normalize_email(email)
    row = ShopUserRow(
        tenant_id=tenant_id,
        email=normalized,
        password_hash=hash_password(password),
        is_active=True,
    )
    session.add(row)
    session.flush()
    return row


def list_shop_users(session: Session, tenant_id: str) -> list[ShopUserRow]:
    tenant_id = validate_tenant_id(tenant_id)
    return list(
        session.scalars(
            select(ShopUserRow)
            .where(ShopUserRow.tenant_id == tenant_id)
            .order_by(ShopUserRow.email)
        )
    )


def disable_shop_user(session: Session, tenant_id: str, email: str) -> ShopUserRow:
    tenant_id = validate_tenant_id(tenant_id)
    normalized = normalize_email(email)
    row = session.scalar(
        select(ShopUserRow).where(
            ShopUserRow.tenant_id == tenant_id, ShopUserRow.email == normalized
        )
    )
    if row is None:
        raise NotFound(normalized)
    row.is_active = False
    session.flush()
    return row


def find_user_by_email(session: Session, email: str) -> ShopUserRow | None:
    try:
        normalized = normalize_email(email)
    except ValueError:
        return None
    return session.scalar(select(ShopUserRow).where(ShopUserRow.email == normalized))


def find_active_user(session: Session, user_id: int, tenant_id: str) -> ShopUserRow | None:
    row = session.scalar(
        select(ShopUserRow).where(ShopUserRow.id == user_id, ShopUserRow.tenant_id == tenant_id)
    )
    if row is None or not row.is_active:
        return None
    return row


def authenticate_shop_user(email: str, password: str) -> ShopUserRow | None:
    """Return the active user when the password matches, otherwise None."""
    try:
        normalized = normalize_email(email)
    except ValueError:
        return None
    factory = get_session_factory()
    found: ShopUserRow | None = None
    with open_login_session(factory, normalized) as session:
        row = find_user_by_email(session, normalized)
        if row is None:
            # Keep the failure path close to a real verify so a missing email
            # is not obviously cheaper than a wrong password.
            verify_password(password, _dummy_hash())
            return None
        if not row.is_active or not verify_password(password, row.password_hash):
            return None
        found = ShopUserRow(
            id=row.id,
            tenant_id=row.tenant_id,
            email=row.email,
            password_hash=row.password_hash,
            is_active=row.is_active,
            created_at=row.created_at,
        )
    return found


def load_active_user(user_id: int, tenant_id: str) -> ShopUserRow | None:
    factory = get_session_factory()
    with open_tenant_session(factory, tenant_id) as session:
        row = find_active_user(session, user_id, tenant_id)
        if row is None:
            return None
        return ShopUserRow(
            id=row.id,
            tenant_id=row.tenant_id,
            email=row.email,
            password_hash=row.password_hash,
            is_active=row.is_active,
            created_at=row.created_at,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create, list, and disable shop users.")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="Create a shop user")
    create.add_argument("--tenant", required=True)
    create.add_argument("--email", required=True)
    create.add_argument("--password", help="Password. Omit to be prompted.")

    listing = sub.add_parser("list", help="List shop users for a tenant")
    listing.add_argument("--tenant", required=True)

    disable = sub.add_parser("disable", help="Disable a shop user")
    disable.add_argument("--tenant", required=True)
    disable.add_argument("--email", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            return _create(args.tenant, args.email, args.password)
        if args.command == "list":
            return _list(args.tenant)
        return _disable(args.tenant, args.email)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OperationalError:
        print("database is not migrated; run alembic upgrade head", file=sys.stderr)
        return 1


def _create(tenant_id: str, email: str, password: str | None) -> int:
    tenant_id = validate_tenant_id(tenant_id)
    normalized = normalize_email(email)
    secret = password if password is not None else _prompt_password()
    created: tuple[int, str] | None = None
    with open_tenant_session(get_session_factory(), tenant_id) as session:
        if session.get(Tenant, tenant_id) is None:
            print(f"no tenant {tenant_id}", file=sys.stderr)
            return 1
        try:
            row = create_shop_user(session, tenant_id, normalized, secret)
        except IntegrityError:
            print(f"email {normalized} is already in use", file=sys.stderr)
            return 1
        created = (row.id, row.email)
    if created is None:
        return 1
    user_id, stored_email = created
    print(f"id={user_id} email={stored_email} tenant={tenant_id}")
    return 0


def _list(tenant_id: str) -> int:
    tenant_id = validate_tenant_id(tenant_id)
    rows: list[tuple[int, str, bool]] = []
    with open_tenant_session(get_session_factory(), tenant_id) as session:
        if session.get(Tenant, tenant_id) is None:
            print(f"no tenant {tenant_id}", file=sys.stderr)
            return 1
        rows = [(row.id, row.email, row.is_active) for row in list_shop_users(session, tenant_id)]
    if not rows:
        print("no shop users")
        return 0
    for user_id, email, active in rows:
        state = "active" if active else "disabled"
        print(f"id={user_id} email={email} {state}")
    return 0


def _disable(tenant_id: str, email: str) -> int:
    tenant_id = validate_tenant_id(tenant_id)
    normalized = normalize_email(email)
    found = False
    with open_tenant_session(get_session_factory(), tenant_id) as session:
        if session.get(Tenant, tenant_id) is None:
            print(f"no tenant {tenant_id}", file=sys.stderr)
            return 1
        try:
            disable_shop_user(session, tenant_id, normalized)
            found = True
        except NotFound:
            found = False
    if not found:
        print(f"no shop user {normalized}", file=sys.stderr)
        return 1
    print(f"disabled {normalized}", file=sys.stderr)
    return 0


def _prompt_password() -> str:
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise ValueError("passwords do not match")
    return first


_DUMMY: str | None = None


def _dummy_hash() -> str:
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(16))
    return _DUMMY


if __name__ == "__main__":
    raise SystemExit(main())
