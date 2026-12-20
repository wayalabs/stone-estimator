"""HTML pages: product home, the estimator, and the saved-quote actions."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from stone_estimator.api.estimate import run_estimate_check
from stone_estimator.config import Settings, get_settings
from stone_estimator.ratelimit import enforce_public_rate_limit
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
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _page(request: Request, name: str, context: dict, *, status_code: int = 200):
    body = {
        "placeholders": {
            "name": PLACEHOLDER_NAME,
            "project": PLACEHOLDER_PROJECT,
            "address": PLACEHOLDER_ADDRESS,
        }
    }
    body.update(context)
    path = request.url.path
    body["on_estimate"] = path.startswith("/estimate")
    body["on_quotes"] = path.startswith("/quotes")
    body["on_home"] = path == "/"
    return templates.TemplateResponse(
        request,
        name,
        body,
        status_code=status_code,
        headers=_HTML_HEADERS,
    )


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


@router.get("/quotes")
def quotes_page(request: Request, settings: SettingsDep):
    return _page(request, "quotes.html", {"app_name": settings.app_name})


@router.get("/quotes/{quote_id}")
def quote_detail_page(quote_id: int, request: Request, settings: SettingsDep):
    return _page(
        request,
        "quote.html",
        {"app_name": settings.app_name, "quote_id": quote_id},
    )


@router.api_route("/estimate", methods=["GET", "POST"])
async def estimate(request: Request, settings: SettingsDep):
    pricing = request.method == "POST"
    state = prepare_form(
        await _raw_form(request),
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
