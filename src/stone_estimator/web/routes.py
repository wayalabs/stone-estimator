"""HTML pages: product home, the estimator, shop sign-in, and saved quotes."""

from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from stone_estimator.api.estimate import run_estimate_check
from stone_estimator.billing import (
    BILLING_UNCONFIGURED,
    load_entitlement,
    process_stripe_event,
    start_checkout,
    start_portal,
)
from stone_estimator.config import Settings, get_settings
from stone_estimator.csrf import enforce_same_origin, request_origin, safe_next_path
from stone_estimator.db.deps import raise_if_database_unavailable
from stone_estimator.mail import (
    MAIL_UNAVAILABLE,
    MailNotConfigured,
    get_email_sender,
    require_mail_ready,
    reset_link_base,
)
from stone_estimator.password_reset import (
    INVALID_LINK,
    NEUTRAL_MESSAGE,
    consume_password_reset,
    request_password_reset,
    reset_token_is_usable,
)
from stone_estimator.passwords import normalize_email
from stone_estimator.ratelimit import (
    enforce_login_rate_limit,
    enforce_public_rate_limit,
    enforce_reset_rate_limit,
)
from stone_estimator.sessions import (
    SessionSecretError,
    clear_session_cookie,
    issue_session_token,
    read_request_session,
    session_secret,
    set_session_cookie,
)
from stone_estimator.signup import SignupError, signup_shop
from stone_estimator.stripe_api import (
    StripeNotConfigured,
    StripeRequestError,
    StripeSignatureError,
    stripe_configured,
    verify_webhook_signature,
)
from stone_estimator.users import authenticate_shop_user, load_active_user
from stone_estimator.web.forms import (
    PLACEHOLDER_ADDRESS,
    PLACEHOLDER_NAME,
    PLACEHOLDER_PROJECT,
    prepare_form,
    resolve_estimate_tenant_id,
)
from stone_estimator.web.paths import SOURCE_STATIC, static_directory, templates_directory
from stone_estimator.web.present import present_check

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=templates_directory())
SettingsDep = Annotated[Settings, Depends(get_settings)]

_HTML_HEADERS = {
    "Cache-Control": "no-store",
}


def _page(
    request: Request,
    name: str,
    context: dict,
    *,
    status_code: int = 200,
    extra_headers: dict[str, str] | None = None,
):
    body = {
        "placeholders": {
            "name": PLACEHOLDER_NAME,
            "project": PLACEHOLDER_PROJECT,
            "address": PLACEHOLDER_ADDRESS,
        }
    }
    body.update(context)
    path = request.url.path
    user = body.get("shop_user")
    if user is None and "shop_user" not in body:
        user = current_shop_user(request)
        body["shop_user"] = user
    body["on_estimate"] = path.startswith("/estimate")
    body["on_quotes"] = path.startswith("/quotes")
    body["on_home"] = path == "/"
    body["on_signup"] = path.startswith("/signup")
    body["on_signin"] = path.startswith("/login")
    body["on_login"] = (
        path.startswith("/login")
        or path.startswith("/signup")
        or path.startswith("/forgot-password")
        or path.startswith("/reset-password")
    )
    body["on_billing"] = path.startswith("/billing")
    focused = bool(body.get("focused_shell"))
    if path == "/" or path.startswith(("/login", "/signup", "/forgot-password", "/reset-password")):
        focused = True
    body["focused_shell"] = focused
    if "onboard_step" not in body:
        if path == "/" or path.startswith("/signup"):
            body["onboard_step"] = 1
        elif path.startswith("/billing") and focused:
            body["onboard_step"] = 2
        else:
            body["onboard_step"] = None
    headers = dict(_HTML_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return templates.TemplateResponse(
        request,
        name,
        body,
        status_code=status_code,
        headers=headers,
    )


def current_shop_user(request: Request, settings: Settings | None = None):
    """The signed-in shop user, or None when the cookie is missing or stale."""
    try:
        claims = read_request_session(request)
    except SessionSecretError:
        return None
    if claims is None:
        return None
    cfg = settings or get_settings()
    if cfg.demo_tenant_blocked(claims.tenant_id):
        return None
    try:
        user = load_active_user(claims.user_id, claims.tenant_id)
    except Exception:
        return None
    if user is not None and cfg.demo_tenant_blocked(user.tenant_id):
        return None
    return user


def _login_redirect(next_path: str) -> RedirectResponse:
    target = "/login?next=" + quote(safe_next_path(next_path), safe="/?=&")
    return RedirectResponse(target, status_code=303)


async def _raw_form(request: Request) -> dict[str, str | list[str]]:
    """Keep repeated fields (one value per piece) instead of keeping only the last."""
    if request.method == "POST":
        form = await request.form()
        pairs = form.multi_items()
    else:
        pairs = request.query_params.multi_items()
    grouped: dict[str, str | list[str]] = {}
    for key, value in pairs:
        if not isinstance(value, str):
            continue
        current = grouped.get(key)
        if current is None:
            grouped[key] = value
        elif isinstance(current, list):
            current.append(value)
        else:
            grouped[key] = [current, value]
    return grouped


@router.get("/")
def home(request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is not None:
        return RedirectResponse("/estimate", status_code=303)
    return _page(
        request,
        "home.html",
        {
            "app_name": settings.app_name,
            "shop_user": None,
            "focused_shell": True,
            "onboard_step": 1,
        },
    )


@router.get("/privacy")
def privacy(request: Request, settings: SettingsDep):
    return _page(
        request,
        "privacy.html",
        {
            "app_name": settings.app_name,
            "operator_name": settings.operator_name,
            "privacy_contact": settings.privacy_contact,
        },
    )


@router.get("/login")
def login_page(
    request: Request,
    settings: SettingsDep,
    next: str | None = None,
    reset: str | None = None,
):
    nxt = safe_next_path(next)
    user = current_shop_user(request, settings)
    if user is not None:
        return RedirectResponse(nxt, status_code=303)
    notice = None
    if reset == "1":
        notice = "Password updated. Sign in with your new password."
    return _page(
        request,
        "login.html",
        {
            "app_name": settings.app_name,
            "next_path": nxt,
            "error": None,
            "notice": notice,
            "email": "",
            "shop_user": None,
            "focused_shell": True,
        },
    )


@router.post("/login")
async def login_submit(request: Request, settings: SettingsDep):
    form = await request.form()
    email = str(form.get("email") or "")[:320]
    password = str(form.get("password") or "")[:200]
    nxt = safe_next_path(str(form.get("next") or "") or None)
    try:
        enforce_same_origin(request)
        enforce_login_rate_limit(request, settings)
        session_secret(settings)
    except HTTPException as exc:
        return _page(
            request,
            "login.html",
            {
                "app_name": settings.app_name,
                "next_path": nxt,
                "error": exc.detail if isinstance(exc.detail, str) else "Sign-in failed.",
                "notice": None,
                "email": email,
                "shop_user": None,
                "focused_shell": True,
            },
            status_code=exc.status_code,
            extra_headers=dict(exc.headers) if exc.headers else None,
        )
    except SessionSecretError:
        return _page(
            request,
            "login.html",
            {
                "app_name": settings.app_name,
                "next_path": nxt,
                "error": "Sign-in is not configured.",
                "notice": None,
                "email": email,
                "shop_user": None,
                "focused_shell": True,
            },
            status_code=503,
        )
    try:
        user = authenticate_shop_user(email, password)
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    if user is None or settings.demo_tenant_blocked(user.tenant_id):
        return _page(
            request,
            "login.html",
            {
                "app_name": settings.app_name,
                "next_path": nxt,
                "error": "Email or password is incorrect.",
                "notice": None,
                "email": email,
                "shop_user": None,
                "focused_shell": True,
            },
            status_code=401,
        )
    token = issue_session_token(user.id, user.tenant_id, settings=settings)
    response = RedirectResponse(nxt, status_code=303)
    set_session_cookie(response, request, token, settings=settings)
    return response


@router.post("/logout")
def logout(request: Request, settings: SettingsDep):
    try:
        enforce_same_origin(request)
    except HTTPException:
        return RedirectResponse("/", status_code=303)
    response = RedirectResponse("/", status_code=303)
    clear_session_cookie(response, request, settings=settings)
    return response


def _forgot_page(
    request: Request,
    settings: Settings,
    *,
    error: str | None = None,
    notice: str | None = None,
    email: str = "",
    status_code: int = 200,
    extra_headers: dict[str, str] | None = None,
):
    return _page(
        request,
        "forgot_password.html",
        {
            "app_name": settings.app_name,
            "error": error,
            "notice": notice,
            "email": email,
            "shop_user": None,
            "focused_shell": True,
        },
        status_code=status_code,
        extra_headers=extra_headers,
    )


def _reset_page(
    request: Request,
    settings: Settings,
    *,
    token: str,
    error: str | None = None,
    usable: bool,
    status_code: int = 200,
    extra_headers: dict[str, str] | None = None,
):
    return _page(
        request,
        "reset_password.html",
        {
            "app_name": settings.app_name,
            "error": error,
            "token": token if usable else "",
            "usable": usable,
            "shop_user": None,
            "focused_shell": True,
        },
        status_code=status_code,
        extra_headers=extra_headers,
    )


@router.get("/forgot-password")
def forgot_password_page(request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is not None:
        return RedirectResponse("/estimate", status_code=303)
    return _forgot_page(request, settings)


@router.post("/forgot-password")
async def forgot_password_submit(request: Request, settings: SettingsDep):
    form = await request.form()
    email = str(form.get("email") or "")[:320]
    try:
        enforce_same_origin(request)
        enforce_reset_rate_limit(request, settings)
        require_mail_ready(settings)
        normalize_email(email)
        base_url = reset_link_base(settings, request_origin(request))
    except HTTPException as exc:
        return _forgot_page(
            request,
            settings,
            error=exc.detail if isinstance(exc.detail, str) else "That request could not be sent.",
            email=email,
            status_code=exc.status_code,
            extra_headers=dict(exc.headers) if exc.headers else None,
        )
    except MailNotConfigured:
        return _forgot_page(
            request,
            settings,
            error=MAIL_UNAVAILABLE,
            email=email,
            status_code=503,
        )
    except ValueError:
        return _forgot_page(
            request,
            settings,
            error="Enter a valid email address.",
            email=email,
            status_code=422,
        )
    try:
        request_password_reset(
            email,
            settings=settings,
            sender=get_email_sender(settings),
            base_url=base_url,
        )
    except MailNotConfigured:
        return _forgot_page(
            request,
            settings,
            error=MAIL_UNAVAILABLE,
            email=email,
            status_code=503,
        )
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    return _forgot_page(request, settings, notice=NEUTRAL_MESSAGE, email="")


@router.get("/reset-password")
def reset_password_page(request: Request, settings: SettingsDep, token: str | None = None):
    raw = (token or "").strip()
    try:
        enforce_reset_rate_limit(request, settings)
        usable = bool(raw) and reset_token_is_usable(raw, settings=settings)
    except HTTPException as exc:
        return _reset_page(
            request,
            settings,
            token="",
            error=exc.detail if isinstance(exc.detail, str) else INVALID_LINK,
            usable=False,
            status_code=exc.status_code,
            extra_headers=dict(exc.headers) if exc.headers else None,
        )
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    if not usable:
        return _reset_page(
            request,
            settings,
            token="",
            error=INVALID_LINK,
            usable=False,
            status_code=400,
        )
    return _reset_page(request, settings, token=raw, usable=True)


@router.post("/reset-password")
async def reset_password_submit(request: Request, settings: SettingsDep):
    form = await request.form()
    token = str(form.get("token") or "").strip()[:128]
    password = str(form.get("password") or "")[:200]
    confirmation = str(form.get("password_confirm") or "")[:200]
    try:
        enforce_same_origin(request)
        enforce_reset_rate_limit(request, settings)
    except HTTPException as exc:
        usable = False
        try:
            usable = bool(token) and reset_token_is_usable(token, settings=settings)
        except Exception:
            usable = False
        return _reset_page(
            request,
            settings,
            token=token,
            error=exc.detail if isinstance(exc.detail, str) else "That request could not be sent.",
            usable=usable,
            status_code=exc.status_code,
            extra_headers=dict(exc.headers) if exc.headers else None,
        )
    try:
        consume_password_reset(token, password, confirmation, settings=settings)
    except ValueError as exc:
        message = str(exc) if str(exc) else INVALID_LINK
        usable = message != INVALID_LINK
        if usable:
            try:
                usable = reset_token_is_usable(token, settings=settings)
            except Exception as db_exc:
                raise_if_database_unavailable(db_exc)
                raise
        return _reset_page(
            request,
            settings,
            token=token,
            error=message,
            usable=usable,
            status_code=400 if message == INVALID_LINK else 422,
        )
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    return RedirectResponse("/login?reset=1", status_code=303)


@router.get("/quotes")
def quotes_page(request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is None:
        return _login_redirect("/quotes")
    return _page(request, "quotes.html", {"app_name": settings.app_name, "shop_user": user})


@router.get("/quotes/{quote_id}")
def quote_detail_page(quote_id: int, request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is None:
        return _login_redirect(f"/quotes/{quote_id}")
    return _page(
        request,
        "quote.html",
        {"app_name": settings.app_name, "quote_id": quote_id, "shop_user": user},
    )


@router.api_route("/estimate", methods=["GET", "POST"])
async def estimate(request: Request, settings: SettingsDep):
    pricing = request.method == "POST"
    raw = await _raw_form(request)
    user = current_shop_user(request, settings)
    # Production is a shop tool: signed-out visitors never see a price book.
    if settings.database_config_required and user is None:
        return _login_redirect("/estimate")
    csrf_error = None
    if pricing:
        try:
            enforce_same_origin(request)
        except HTTPException as exc:
            csrf_error = exc
            pricing = False
    requested = raw.get("tenant_id", "")
    if isinstance(requested, list):
        requested = requested[-1] if requested else ""
    if not isinstance(requested, str):
        requested = ""
    raw = dict(raw)
    raw["tenant_id"] = resolve_estimate_tenant_id(
        requested.strip(),
        settings,
        session_tenant_id=user.tenant_id if user is not None else None,
    )
    state = prepare_form(
        raw,
        settings,
        price=pricing,
        prefill_book_price=not pricing,
    )
    result = None
    status_code = 200
    if csrf_error is not None:
        state.errors.append(
            csrf_error.detail
            if isinstance(csrf_error.detail, str)
            else "That estimate could not be priced."
        )
        status_code = 403
    if pricing and user is not None:
        try:
            entitlement = load_entitlement(user.tenant_id)
        except Exception as exc:
            raise_if_database_unavailable(exc)
            raise
        if not entitlement.can_generate:
            return RedirectResponse("/billing?needed=1", status_code=303)
    if pricing and state.request is not None and not state.errors:
        try:
            enforce_public_rate_limit(request, settings)
            checked = run_estimate_check(state.request, settings, keyed=False)
        except HTTPException as exc:
            if isinstance(exc.detail, str):
                detail = exc.detail
            else:
                detail = "That estimate could not be priced."
            state.errors.append(detail)
            status_code = exc.status_code if exc.status_code < 500 else 200
        else:
            if not checked.valid:
                state.errors.extend(checked.errors or ["That estimate could not be priced."])
            else:
                result = present_check(checked)
    if pricing and state.errors and status_code not in {403, 429}:
        status_code = 422
    return _page(
        request,
        "estimate.html",
        {
            "app_name": settings.app_name,
            "values": state.values,
            "pieces": state.pieces,
            "addons": state.addons,
            "book_prices": [price.as_dict() for price in state.book_prices],
            "price_books": state.price_books,
            "price_list_id": state.price_list_id,
            "size_note": state.size_note,
            "price_filled": state.price_filled,
            "errors": state.errors,
            "result": result,
            "request_payload": state.payload if result is not None else None,
            "shop_user": user,
        },
        status_code=status_code,
    )


def _signup_page(
    request: Request,
    settings: Settings,
    *,
    error: str | None = None,
    shop_name: str = "",
    email: str = "",
    status_code: int = 200,
    extra_headers: dict[str, str] | None = None,
):
    return _page(
        request,
        "signup.html",
        {
            "app_name": settings.app_name,
            "error": error,
            "shop_name": shop_name,
            "email": email,
            "shop_user": None,
            "focused_shell": True,
            "onboard_step": 1,
        },
        status_code=status_code,
        extra_headers=extra_headers,
    )


@router.get("/signup")
def signup_page(
    request: Request,
    settings: SettingsDep,
    shop_name: str | None = None,
    email: str | None = None,
):
    user = current_shop_user(request, settings)
    if user is not None:
        return RedirectResponse("/estimate", status_code=303)
    return _signup_page(
        request,
        settings,
        shop_name=(shop_name or "")[:200],
        email=(email or "")[:320],
    )


@router.post("/signup")
async def signup_submit(request: Request, settings: SettingsDep):
    form = await request.form()
    shop_name = str(form.get("shop_name") or "")[:200]
    email = str(form.get("email") or "")[:320]
    password = str(form.get("password") or "")[:200]
    confirmation = str(form.get("password_confirm") or "")[:200]
    try:
        enforce_same_origin(request)
        enforce_login_rate_limit(request, settings)
        session_secret(settings)
    except HTTPException as exc:
        return _signup_page(
            request,
            settings,
            error=exc.detail if isinstance(exc.detail, str) else "Signup failed.",
            shop_name=shop_name,
            email=email,
            status_code=exc.status_code,
            extra_headers=dict(exc.headers) if exc.headers else None,
        )
    except SessionSecretError:
        return _signup_page(
            request,
            settings,
            error="Sign-in is not configured.",
            shop_name=shop_name,
            email=email,
            status_code=503,
        )
    try:
        created = signup_shop(shop_name, email, password, confirmation, settings=settings)
    except (SignupError, ValueError) as exc:
        return _signup_page(
            request,
            settings,
            error=str(exc),
            shop_name=shop_name,
            email=email,
            status_code=422,
        )
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    token = issue_session_token(created["id"], created["tenant_id"], settings=settings)
    try:
        entitlement = load_entitlement(created["tenant_id"])
        target = "/estimate" if entitlement.can_generate else "/billing"
    except Exception:
        target = "/billing"
    response = RedirectResponse(target, status_code=303)
    set_session_cookie(response, request, token, settings=settings)
    return response


def _plan_label(plan_status: str | None) -> str:
    labels = {
        None: "Existing shop",
        "free": "Free",
        "pro": "Shop Pro",
        "grandfathered": "Shop Pro",
        "past_due": "Past due",
        "canceled": "Canceled",
    }
    return labels.get(plan_status, "Free")


def _billing_page(
    request: Request,
    settings: Settings,
    user,
    *,
    error: str | None = None,
    notice: str | None = None,
    status_code: int = 200,
):
    entitlement = load_entitlement(user.tenant_id)
    needed = request.query_params.get("needed") == "1" or not entitlement.can_generate
    checkout = request.query_params.get("checkout")
    if notice is None and checkout == "success":
        notice = "Payment received. Access updates as soon as Stripe confirms it."
    if notice is None and checkout == "cancel":
        notice = "Checkout was canceled. You can choose a plan whenever you are ready."
    onboarding = (
        entitlement.plan_status == "free"
        and entitlement.quote_credits == 0
        and not entitlement.can_generate
    )
    return _page(
        request,
        "billing.html",
        {
            "app_name": settings.app_name,
            "shop_user": user,
            "error": error,
            "notice": notice,
            "needed": needed and not entitlement.can_generate,
            "billing_configured": stripe_configured(settings),
            "plan_label": _plan_label(entitlement.plan_status),
            "quote_credits": entitlement.quote_credits,
            "stripe_customer_id": entitlement.stripe_customer_id,
            "focused_shell": onboarding,
            "onboarding": onboarding,
            "onboard_step": 2 if onboarding else None,
        },
        status_code=status_code,
    )


@router.get("/billing")
def billing_page(request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is None:
        return _login_redirect("/billing")
    try:
        return _billing_page(request, settings, user)
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise


@router.post("/billing/checkout")
async def billing_checkout(request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is None:
        return _login_redirect("/billing")
    form = await request.form()
    offer = str(form.get("offer") or "").strip()
    try:
        enforce_same_origin(request)
        base_url = reset_link_base(settings, request_origin(request))
        url = start_checkout(
            settings=settings,
            tenant_id=user.tenant_id,
            email=user.email,
            offer=offer,
            base_url=base_url,
        )
    except HTTPException as exc:
        return _billing_page(
            request,
            settings,
            user,
            error=exc.detail if isinstance(exc.detail, str) else "Checkout could not start.",
            status_code=exc.status_code,
        )
    except StripeNotConfigured:
        return _billing_page(request, settings, user, error=BILLING_UNCONFIGURED, status_code=503)
    except (StripeRequestError, ValueError) as exc:
        return _billing_page(request, settings, user, error=str(exc), status_code=400)
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    return RedirectResponse(url, status_code=303)


@router.post("/billing/portal")
def billing_portal(request: Request, settings: SettingsDep):
    user = current_shop_user(request, settings)
    if user is None:
        return _login_redirect("/billing")
    try:
        enforce_same_origin(request)
        base_url = reset_link_base(settings, request_origin(request))
        url = start_portal(settings=settings, tenant_id=user.tenant_id, base_url=base_url)
    except HTTPException as exc:
        return _billing_page(
            request,
            settings,
            user,
            error=exc.detail
            if isinstance(exc.detail, str)
            else "The billing portal could not start.",
            status_code=exc.status_code,
        )
    except StripeNotConfigured:
        return _billing_page(request, settings, user, error=BILLING_UNCONFIGURED, status_code=503)
    except (StripeRequestError, ValueError) as exc:
        return _billing_page(request, settings, user, error=str(exc), status_code=400)
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    return RedirectResponse(url, status_code=303)


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request, settings: SettingsDep):
    payload = await request.body()
    try:
        event = verify_webhook_signature(
            payload,
            request.headers.get("stripe-signature"),
            settings.stripe_webhook_secret,
        )
        process_stripe_event(event)
    except StripeSignatureError:
        return JSONResponse({"detail": "invalid signature"}, status_code=400)
    except ValueError:
        return JSONResponse({"detail": "invalid payload"}, status_code=400)
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    return JSONResponse({"received": True})


def mount_web(app: FastAPI) -> None:
    """Register pages and static files.

    ``StaticFiles(directory=SOURCE_STATIC)`` is the path Vercel promotes.
    ``static_directory()`` falls back to the installed package when the
    checkout path is not the working directory.
    """
    app.include_router(router)
    if Path(SOURCE_STATIC).is_dir():
        app.mount("/static", StaticFiles(directory=SOURCE_STATIC), name="static")
    else:
        app.mount("/static", StaticFiles(directory=str(static_directory())), name="static")
