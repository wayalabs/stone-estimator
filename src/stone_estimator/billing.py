"""Shop entitlements, quote credits, and Stripe Checkout / webhook fulfillment.

A tenant with no billing row is treated as unlimited so existing shops and
local tests keep working. Self-serve signup always writes a ``free`` row.
Quote credits decrement only when a new quote is saved.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stone_estimator.config import Settings
from stone_estimator.db.models import StripeWebhookEventRow, TenantBillingRow
from stone_estimator.db.session import (
    bind_tenant,
    get_session_factory,
    open_tenant_session,
    open_webhook_session,
)
from stone_estimator.stripe_api import (
    StripeNotConfigured,
    checkout_price_id,
    create_checkout_session,
    create_portal_session,
    stripe_configured,
)

UNLIMITED_STATUSES = frozenset({"grandfathered", "pro"})
CREDIT_STATUSES = frozenset({"free", "canceled", "past_due"})
PAYMENT_REQUIRED = (
    "This shop needs Shop Pro at $29/month or a $4.99 Single-Quote Pass "
    "before generating or saving a new quote."
)
BILLING_UNCONFIGURED = "Billing not configured yet."


class PaymentRequired(Exception):
    """The shop cannot generate or save another quote."""


@dataclass(frozen=True)
class Entitlement:
    plan_status: str | None
    quote_credits: int
    unlimited: bool
    can_generate: bool
    stripe_customer_id: str | None = None


def load_billing(session: Session, tenant_id: str) -> TenantBillingRow | None:
    return session.scalar(select(TenantBillingRow).where(TenantBillingRow.tenant_id == tenant_id))


def entitlement_from_row(row: TenantBillingRow | None) -> Entitlement:
    if row is None:
        return Entitlement(
            plan_status=None,
            quote_credits=0,
            unlimited=True,
            can_generate=True,
        )
    unlimited = row.plan_status in UNLIMITED_STATUSES
    credits = max(0, int(row.quote_credits or 0))
    return Entitlement(
        plan_status=row.plan_status,
        quote_credits=credits,
        unlimited=unlimited,
        can_generate=unlimited or credits > 0,
        stripe_customer_id=row.stripe_customer_id,
    )


def load_entitlement(tenant_id: str) -> Entitlement:
    factory = get_session_factory()
    with open_tenant_session(factory, tenant_id) as session:
        return entitlement_from_row(load_billing(session, tenant_id))


def require_quote_access(session: Session, tenant_id: str) -> Entitlement:
    entitlement = entitlement_from_row(load_billing(session, tenant_id))
    if not entitlement.can_generate:
        raise PaymentRequired(PAYMENT_REQUIRED)
    return entitlement


def consume_quote_credit(session: Session, tenant_id: str) -> None:
    """Decrement one credit for a newly saved quote. Unlimited plans are unchanged."""
    row = load_billing(session, tenant_id)
    entitlement = entitlement_from_row(row)
    if entitlement.unlimited:
        return
    if row is None:
        return
    now = datetime.now(UTC)
    result = session.execute(
        update(TenantBillingRow)
        .where(
            TenantBillingRow.tenant_id == tenant_id,
            TenantBillingRow.quote_credits > 0,
            TenantBillingRow.plan_status.in_(tuple(CREDIT_STATUSES)),
        )
        .values(quote_credits=TenantBillingRow.quote_credits - 1, updated_at=now)
    )
    if result.rowcount != 1:
        raise PaymentRequired(PAYMENT_REQUIRED)
    session.flush()


def start_checkout(
    *,
    settings: Settings,
    tenant_id: str,
    email: str,
    offer: str,
    base_url: str,
) -> str:
    if not stripe_configured(settings):
        raise StripeNotConfigured(BILLING_UNCONFIGURED)
    price_id = checkout_price_id(settings, offer)
    factory = get_session_factory()
    customer_id = None
    with open_tenant_session(factory, tenant_id) as session:
        row = load_billing(session, tenant_id)
        if row is not None:
            customer_id = row.stripe_customer_id
    mode = "subscription" if offer == "pro" else "payment"
    success = f"{base_url.rstrip('/')}/billing?checkout=success"
    cancel = f"{base_url.rstrip('/')}/billing?checkout=cancel"
    return create_checkout_session(
        settings,
        price_id=price_id,
        mode=mode,
        tenant_id=tenant_id,
        email=email,
        customer_id=customer_id,
        success_url=success,
        cancel_url=cancel,
        offer=offer,
    )


def start_portal(*, settings: Settings, tenant_id: str, base_url: str) -> str:
    if not stripe_configured(settings):
        raise StripeNotConfigured(BILLING_UNCONFIGURED)
    factory = get_session_factory()
    with open_tenant_session(factory, tenant_id) as session:
        row = load_billing(session, tenant_id)
        customer_id = row.stripe_customer_id if row is not None else None
    if not customer_id:
        raise ValueError("No Stripe customer is on file for this shop yet.")
    return create_portal_session(
        settings,
        customer_id=customer_id,
        return_url=f"{base_url.rstrip('/')}/billing",
    )


def process_stripe_event(event: dict) -> bool:
    """Apply a verified Stripe event once. Returns False when it was already processed."""
    event_id = str(event.get("id") or "").strip()
    event_type = str(event.get("type") or "").strip()
    if not event_id or not event_type:
        raise ValueError("stripe event is missing id or type")
    data = event.get("data") or {}
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict):
        obj = {}
    customer_id = _stripe_id(obj.get("customer"))
    subscription_id = _subscription_id(event_type, obj)
    factory = get_session_factory()
    try:
        with open_webhook_session(
            factory,
            event_id,
            customer_id=customer_id,
            subscription_id=subscription_id,
        ) as session:
            session.add(
                StripeWebhookEventRow(
                    event_id=event_id,
                    event_type=event_type,
                    processed_at=datetime.now(UTC),
                )
            )
            session.flush()
            _apply_event(session, event_type, obj)
    except IntegrityError:
        return False
    return True


def _apply_event(session: Session, event_type: str, obj: dict) -> None:
    if event_type == "checkout.session.completed":
        _apply_checkout(session, obj)
        return
    if event_type == "customer.subscription.updated":
        _apply_subscription(session, obj, deleted=False)
        return
    if event_type == "customer.subscription.deleted":
        _apply_subscription(session, obj, deleted=True)


def _apply_checkout(session: Session, obj: dict) -> None:
    tenant_id = _checkout_tenant_id(session, obj)
    if tenant_id is None:
        return
    bind_tenant(session, tenant_id)
    row = _ensure_billing(session, tenant_id)
    customer_id = _stripe_id(obj.get("customer"))
    if customer_id:
        row.stripe_customer_id = customer_id
    mode = str(obj.get("mode") or "")
    now = datetime.now(UTC)
    if mode == "subscription":
        if row.plan_status != "grandfathered":
            row.plan_status = "pro"
        subscription_id = _stripe_id(obj.get("subscription"))
        if subscription_id:
            row.stripe_subscription_id = subscription_id
    elif mode == "payment":
        session.execute(
            update(TenantBillingRow)
            .where(TenantBillingRow.tenant_id == tenant_id)
            .values(
                quote_credits=TenantBillingRow.quote_credits + 1,
                stripe_customer_id=customer_id or row.stripe_customer_id,
                updated_at=now,
            )
        )
        session.refresh(row)
    row.updated_at = now
    session.flush()


def _apply_subscription(session: Session, obj: dict, *, deleted: bool) -> None:
    row = _lookup_billing(session, obj)
    tenant_id = None if row is None else row.tenant_id
    if tenant_id is None:
        metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        raw = str(metadata.get("tenant_id") or "").strip()
        tenant_id = raw or None
    if tenant_id is None:
        return
    bind_tenant(session, tenant_id)
    row = _ensure_billing(session, tenant_id)
    if row.plan_status == "grandfathered":
        row.updated_at = datetime.now(UTC)
        session.flush()
        return
    customer_id = _stripe_id(obj.get("customer"))
    subscription_id = _stripe_id(obj.get("id"))
    if customer_id:
        row.stripe_customer_id = customer_id
    if subscription_id:
        row.stripe_subscription_id = subscription_id
    period_end = obj.get("current_period_end")
    if isinstance(period_end, int | float):
        row.current_period_end = datetime.fromtimestamp(int(period_end), tz=UTC)
    if deleted:
        row.plan_status = "canceled"
    else:
        status = str(obj.get("status") or "")
        mapped = _map_subscription_status(status)
        if mapped is not None:
            row.plan_status = mapped
    row.updated_at = datetime.now(UTC)
    session.flush()


def _map_subscription_status(status: str) -> str | None:
    if status in {"active", "trialing"}:
        return "pro"
    if status == "past_due":
        return "past_due"
    if status in {"canceled", "unpaid", "incomplete_expired"}:
        return "canceled"
    return None


def _checkout_tenant_id(session: Session, obj: dict) -> str | None:
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    raw = str(metadata.get("tenant_id") or obj.get("client_reference_id") or "").strip()
    if raw:
        return raw
    row = _lookup_billing(session, obj)
    return None if row is None else row.tenant_id


def _lookup_billing(session: Session, obj: dict) -> TenantBillingRow | None:
    subscription_id = _stripe_id(obj.get("subscription") or obj.get("id"))
    customer_id = _stripe_id(obj.get("customer"))
    if subscription_id:
        row = session.scalar(
            select(TenantBillingRow).where(
                TenantBillingRow.stripe_subscription_id == subscription_id
            )
        )
        if row is not None:
            return row
    if customer_id:
        return session.scalar(
            select(TenantBillingRow).where(TenantBillingRow.stripe_customer_id == customer_id)
        )
    return None


def _ensure_billing(session: Session, tenant_id: str) -> TenantBillingRow:
    row = load_billing(session, tenant_id)
    if row is not None:
        return row
    now = datetime.now(UTC)
    row = TenantBillingRow(
        tenant_id=tenant_id,
        plan_status="free",
        quote_credits=0,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _subscription_id(event_type: str, obj: dict) -> str | None:
    if event_type.startswith("customer.subscription."):
        return _stripe_id(obj.get("id"))
    return _stripe_id(obj.get("subscription"))


def _stripe_id(value: object) -> str | None:
    if isinstance(value, dict):
        value = value.get("id")
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None
