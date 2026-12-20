"""HTML pages: product home, the estimator, shop sign-in, and saved quotes."""

from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from stone_estimator.api.estimate import run_estimate_check
from stone_estimator.config import Settings, get_settings
from stone_estimator.csrf import enforce_same_origin, safe_next_path
from stone_estimator.db.deps import raise_if_database_unavailable
from stone_estimator.ratelimit import enforce_login_rate_limit, enforce_public_rate_limit
from stone_estimator.sessions import (
    SessionSecretError,
    clear_session_cookie,
    issue_session_token,
    read_request_session,
    session_secret,
    set_session_cookie,
)
from stone_estimator.users import authenticate_shop_user, load_active_user
from stone_estimator.web.forms import (
    PLACEHOLDER_ADDRESS,
    PLACEHOLDER_NAME,
    PLACEHOLDER_PROJECT,
    prepare_form,
)
from stone_estimator.web.paths import SOURCE_STATIC, static_directory, templates_directory
from stone_estimator.web.present import present_check

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=templates_directory())
SettingsDep = Annotated[Settings, Depends(get_settings)]

_HTML_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    # same-origin keeps the URL off other sites and still lets Chrome send a
    # real Origin on form POST. no-referrer makes that Origin the string "null".
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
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
    body["on_login"] = path.startswith("/login")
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


def current_shop_user(request: Request):
    """The signed-in shop user, or None when the cookie is missing or stale."""
    try:
        claims = read_request_session(request)
    except SessionSecretError:
        return None
    if claims is None:
        return None
    try:
        return load_active_user(claims.user_id, claims.tenant_id)
    except Exception:
        return None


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
    return _page(request, "home.html", {"app_name": settings.app_name})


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
def login_page(request: Request, settings: SettingsDep, next: str | None = None):
    nxt = safe_next_path(next)
    user = current_shop_user(request)
    if user is not None:
        return RedirectResponse(nxt, status_code=303)
    return _page(
        request,
        "login.html",
        {
            "app_name": settings.app_name,
            "next_path": nxt,
            "error": None,
            "email": "",
            "shop_user": None,
        },
    )


@router.post("/login")
async def login_submit(request: Request, settings: SettingsDep):
    form = await request.form()
    email = str(form.get("email") or "")
    password = str(form.get("password") or "")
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
                "email": email,
                "shop_user": None,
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
                "email": email,
                "shop_user": None,
            },
            status_code=503,
        )
    try:
        user = authenticate_shop_user(email, password)
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    if user is None:
        return _page(
            request,
            "login.html",
            {
                "app_name": settings.app_name,
                "next_path": nxt,
                "error": "Email or password is incorrect.",
                "email": email,
                "shop_user": None,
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


@router.get("/quotes")
def quotes_page(request: Request, settings: SettingsDep):
    user = current_shop_user(request)
    if user is None:
        return _login_redirect("/quotes")
    return _page(request, "quotes.html", {"app_name": settings.app_name, "shop_user": user})


@router.get("/quotes/{quote_id}")
def quote_detail_page(quote_id: int, request: Request, settings: SettingsDep):
    user = current_shop_user(request)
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
    user = current_shop_user(request)
    if user is not None:
        raw = dict(raw)
        raw["tenant_id"] = user.tenant_id
    state = prepare_form(
        raw,
        settings,
        price=pricing,
        prefill_book_price=not pricing,
    )
    result = None
    status_code = 200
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
    if pricing and state.errors and status_code != 429:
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
