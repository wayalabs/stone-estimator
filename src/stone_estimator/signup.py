"""Create a self-serve shop: tenant, starter price book, branding, and login."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime
from pathlib import Path

import yaml
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stone_estimator.config import Settings
from stone_estimator.db.models import TenantBillingRow, TenantBrandFileRow
from stone_estimator.db.repository import create_tenant
from stone_estimator.db.session import (
    get_session_factory,
    open_login_session,
    open_tenant_session,
    validate_tenant_id,
)
from stone_estimator.passwords import normalize_email, validate_signup_password
from stone_estimator.pipeline.pricebook import PriceBook
from stone_estimator.tenant_config import store_pricebook
from stone_estimator.users import create_shop_user, find_user_by_email

DUPLICATE_EMAIL = "That email is already in use. Sign in or reset the password."
TENANT_ATTEMPTS = 8
_REPO_STARTER = Path(__file__).resolve().parents[2] / "data" / "starter" / "pricebook.yaml"


class SignupError(ValueError):
    """A signup form that cannot be accepted. The message is safe to show."""


def signup_shop(
    shop_name: str,
    email: str,
    password: str,
    confirmation: str,
    *,
    settings: Settings,
):
    """Create the shop and return the new user row fields needed to sign in."""
    name = _shop_name(shop_name)
    try:
        normalized = normalize_email(email)
    except ValueError as exc:
        raise SignupError("Enter a valid work email.") from exc
    secret = validate_signup_password(password, confirmation)
    factory = get_session_factory()
    with open_login_session(factory, normalized) as session:
        if find_user_by_email(session, normalized) is not None:
            raise SignupError(DUPLICATE_EMAIL)

    last_error: Exception | None = None
    for _ in range(TENANT_ATTEMPTS):
        tenant_id = new_tenant_id()
        try:
            return _create_shop(factory, tenant_id, name, normalized, secret, settings)
        except IntegrityError as exc:
            last_error = exc
            with open_login_session(factory, normalized) as session:
                if find_user_by_email(session, normalized) is not None:
                    raise SignupError(DUPLICATE_EMAIL) from exc
            continue
    raise SignupError("The shop account could not be created. Try again.") from last_error


def new_tenant_id() -> str:
    return validate_tenant_id("shop_" + secrets.token_hex(4))


def _create_shop(factory, tenant_id: str, name: str, email: str, password: str, settings: Settings):
    now = datetime.now(UTC)
    with open_tenant_session(factory, tenant_id) as session:
        create_tenant(session, tenant_id, name)
        store_pricebook(session, tenant_id, starter_pricebook(tenant_id, settings.data_dir))
        _store_starter_branding(session, tenant_id, name, email)
        user = create_shop_user(session, tenant_id, email, password)
        session.add(
            TenantBillingRow(
                tenant_id=tenant_id,
                plan_status="free",
                quote_credits=0,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        return {
            "id": user.id,
            "tenant_id": user.tenant_id,
            "email": user.email,
        }


def starter_pricebook(tenant_id: str, data_dir: Path) -> PriceBook:
    path = data_dir / "starter" / "pricebook.yaml"
    if not path.is_file():
        path = _REPO_STARTER
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["tenant_id"] = tenant_id
    return PriceBook.model_validate(raw)


def _store_starter_branding(session: Session, tenant_id: str, name: str, email: str) -> None:
    profile = {
        "company_name": name,
        "legal_name": name,
        "contact_email": email,
        "primary_color": "#161616",
        "accent_color": "#C2622D",
        "heading_font": "Barlow Condensed",
        "body_font": "Inter",
        "quote_number_prefix": "Q",
        "closing_text": "Thank you for the opportunity.",
        "cash_note": "Base price.",
        "terms": [
            {
                "title": "Validity",
                "body": "This quote follows the date printed above.",
            }
        ],
    }
    content = yaml.safe_dump(profile, sort_keys=False).encode("utf-8")
    session.add(
        TenantBrandFileRow(
            tenant_id=tenant_id,
            path="branding.yaml",
            content=content,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
        )
    )


def _shop_name(raw: str) -> str:
    name = " ".join(raw.split())
    if not name:
        raise SignupError("Enter the shop name.")
    if len(name) > 200:
        raise SignupError("Shop name must be at most 200 characters.")
    return name
