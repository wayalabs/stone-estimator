"""Tenant configuration stored in Postgres: the price book and the brand kit.

Both used to be files under ``STONE_ESTIMATOR_DATA_DIR``. A serverless host has no
private persistent disk, so production reads them from ``tenant_pricebooks`` and
``tenant_brand_files`` instead. Both tables are tenant-scoped with forced row-level
security, like ``supplier_catalogs``.

Where a tenant has rows, the rows win. Where it has none:

- production and Vercel (``Settings.database_config_required``): that is an error,
  not a fallback to whatever files were bundled with the app;
- anywhere else (local development, tests): the files are read, as before.

The price book payload holds private cost-plus settings. Nothing here formats it for
a customer-facing response.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from stone_estimator.config import Settings
from stone_estimator.db.models import Tenant, TenantBrandFileRow, TenantPricebookRow
from stone_estimator.db.repository import create_tenant
from stone_estimator.db.session import (
    get_session_factory,
    open_tenant_session,
    validate_tenant_id,
)
from stone_estimator.pipeline.models import BrandProfile, MaterialCategory
from stone_estimator.pipeline.pricebook import (
    PriceBook,
    PricingConfigError,
    load_pricebook,
    tenant_dir,
)
from stone_estimator.pipeline.render import (
    RenderError,
    brand_asset_problems,
    load_brand_profile,
)

logger = logging.getLogger(__name__)

BRANDING_FILE = "branding.yaml"
BRAND_FOLDER = "brand"
PRICEBOOK_FILE = "pricebook.yaml"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 12 * 1024 * 1024
ALLOWED_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".svg", ".ttf", ".otf"})
_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,119}$")


class TenantConfigError(ValueError):
    """A tenant config source can't be imported. The message lists every problem found."""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_database[T](
    settings: Settings, tenant_id: str, session: Session | None, reader: Callable[[Session], T]
) -> T | None:
    """Run ``reader`` against the database. Outside production a failure reads as no rows.

    Where config has to come from the database, the failure is raised instead.
    """
    try:
        if session is not None:
            return reader(session)
        with open_tenant_session(get_session_factory(), tenant_id) as own:
            return reader(own)
    except Exception:
        if settings.database_config_required or session is not None:
            raise
        logger.warning(
            "tenant config for %s is not readable from the database; reading files", tenant_id
        )
        return None


def _reject_demo_pricebook(settings: Settings, tenant_id: str) -> None:
    """Production never serves the bundled demo tenant, even if rows were imported."""
    if settings.demo_tenant_blocked(tenant_id):
        raise PricingConfigError(f"no price book for tenant {tenant_id!r}")


def _reject_demo_brand(settings: Settings, tenant_id: str) -> None:
    """Production never serves the bundled demo tenant, even if rows were imported."""
    if settings.demo_tenant_blocked(tenant_id):
        raise RenderError(f"no branding config for tenant {tenant_id!r}")


def load_tenant_pricebook(
    settings: Settings, tenant_id: str, session: Session | None = None
) -> PriceBook:
    """The tenant's price book from the database, or from files outside production."""
    try:
        validate_tenant_id(tenant_id)
    except ValueError as exc:
        raise PricingConfigError(f"invalid tenant id: {tenant_id!r}") from exc
    _reject_demo_pricebook(settings, tenant_id)
    payload = _read_database(
        settings,
        tenant_id,
        session,
        lambda s: s.scalar(
            select(TenantPricebookRow.payload).where(TenantPricebookRow.tenant_id == tenant_id)
        ),
    )
    if payload is None:
        if settings.database_config_required:
            raise PricingConfigError(f"no price book for tenant {tenant_id!r}")
        return load_pricebook(settings.data_dir, tenant_id)
    try:
        book = PriceBook.model_validate(payload)
    except ValidationError as exc:
        raise PricingConfigError(
            f"the stored price book for tenant {tenant_id!r} can't be read"
        ) from exc
    if book.tenant_id != tenant_id:
        raise PricingConfigError("price book tenant_id does not match its tenant")
    return book


def _stored_path_ok(path: str) -> bool:
    if path == BRANDING_FILE:
        return True
    folder, _, name = path.partition("/")
    return (
        folder == BRAND_FOLDER
        and "/" not in name
        and _ASSET_NAME.fullmatch(name) is not None
        and Path(name).suffix.lower() in ALLOWED_SUFFIXES
    )


def _parse_profile(data: bytes, tenant_id: str) -> BrandProfile:
    try:
        return BrandProfile.model_validate(yaml.safe_load(data.decode("utf-8")))
    except (ValidationError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise RenderError(f"the branding config for tenant {tenant_id!r} can't be read") from exc


@contextmanager
def tenant_brand(
    settings: Settings, tenant_id: str, session: Session | None = None
) -> Iterator[tuple[BrandProfile, Path]]:
    """The tenant's ``BrandProfile`` and a folder to render from.

    Database files are written to a temporary folder with the same layout as the
    tenant's data folder (``branding.yaml`` and ``brand/``), which is deleted after the
    render. The renderer is the same code for both sources.
    """
    try:
        validate_tenant_id(tenant_id)
    except ValueError as exc:
        raise RenderError(f"invalid tenant id: {tenant_id!r}") from exc
    _reject_demo_brand(settings, tenant_id)
    files = _read_database(
        settings,
        tenant_id,
        session,
        lambda s: {
            row.path: row.content
            for row in s.scalars(
                select(TenantBrandFileRow).where(TenantBrandFileRow.tenant_id == tenant_id)
            )
        },
    )
    if not files:
        if settings.database_config_required:
            raise RenderError(f"no branding config for tenant {tenant_id!r}")
        yield (
            load_brand_profile(settings.data_dir, tenant_id),
            tenant_dir(settings.data_dir, tenant_id),
        )
        return
    if BRANDING_FILE not in files:
        raise RenderError(f"no branding config for tenant {tenant_id!r}")
    bad = sorted(path for path in files if not _stored_path_ok(path))
    if bad:
        raise RenderError(f"the brand kit for tenant {tenant_id!r} holds an unsupported file")
    profile = _parse_profile(files[BRANDING_FILE], tenant_id)
    with tempfile.TemporaryDirectory(prefix="brand-") as tmp:
        root = Path(tmp)
        for path, content in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        missing = brand_path_problems(profile, root) + brand_asset_problems(profile, root)
        if missing:
            logger.error(
                "brand kit for tenant %r is missing referenced assets: %s",
                tenant_id,
                "; ".join(missing),
            )
        yield profile, root


@dataclass
class BrandKit:
    files: dict[str, bytes]
    skipped: list[str] = field(default_factory=list)


def collect_brand_kit(folder: Path) -> BrandKit:
    """Read ``branding.yaml`` and the files in ``brand/`` from a tenant data folder.

    Backups beside ``branding.yaml`` and unsupported file types are skipped and named.
    A file that is too large, a symlink, or a missing ``branding.yaml`` is an error.
    """
    problems: list[str] = []
    files: dict[str, bytes] = {}
    skipped: list[str] = []
    branding = folder / BRANDING_FILE
    if not branding.is_file():
        raise TenantConfigError(f"{BRANDING_FILE} is not in {folder}")
    candidates = [(BRANDING_FILE, branding)]
    assets = folder / BRAND_FOLDER
    if assets.is_dir():
        candidates.extend((f"{BRAND_FOLDER}/{p.name}", p) for p in sorted(assets.iterdir()))
    for relative, path in candidates:
        if path.is_symlink():
            problems.append(f"{relative} is a symlink")
            continue
        if not path.is_file():
            skipped.append(f"{relative} (not a file)")
            continue
        if relative != BRANDING_FILE:
            name = path.name
            if Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
                skipped.append(f"{relative} (unsupported type)")
                continue
            if _ASSET_NAME.fullmatch(name) is None:
                problems.append(f"{relative} has a file name that is not allowed")
                continue
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            problems.append(f"{relative} is {size} bytes; the limit is {MAX_FILE_BYTES}")
            continue
        files[relative] = path.read_bytes()
    total = sum(len(data) for data in files.values())
    if total > MAX_TOTAL_BYTES:
        problems.append(f"the brand kit is {total} bytes; the limit is {MAX_TOTAL_BYTES}")
    if problems:
        raise TenantConfigError("; ".join(problems))
    return BrandKit(files=files, skipped=skipped)


_ASSET_FIELDS = ("logo_path", "heading_font_file", "body_font_file", "body_bold_font_file")


def brand_path_problems(profile: BrandProfile, folder: Path) -> list[str]:
    """Logo and font paths that don't name a file inside ``<folder>/brand``.

    The renderer accepts absolute paths and the importer stores only files collected from
    ``brand/``, so an outside path would pass here and then vanish in production.
    """
    brand_root = (folder / BRAND_FOLDER).resolve()
    problems: list[str] = []
    for name in _ASSET_FIELDS:
        value = getattr(profile, name)
        if not value:
            continue
        raw = Path(value)
        if raw.is_absolute() or ".." in raw.parts:
            try:
                resolved = (raw if raw.is_absolute() else brand_root / raw).resolve()
            except (ValueError, OSError, RuntimeError) as exc:
                problems.append(f"{name} {value!r} is not a usable path: {exc}")
                continue
            if not resolved.is_relative_to(brand_root):
                problems.append(
                    f"{name} {value!r} resolves to {resolved}, outside the brand folder "
                    f"{brand_root}; copy the file into brand/ and name it relative to brand/"
                )
            elif raw.is_absolute():
                problems.append(
                    f"{name} {value!r} is an absolute path, which production cannot read; "
                    "name the file relative to brand/"
                )
            else:
                problems.append(f"{name} {value!r} contains '..'; name it relative to brand/")
    return problems


def validate_brand_kit(kit: BrandKit, folder: Path) -> BrandProfile:
    """Parse the profile and prove its logo and fonts are in ``brand/`` and load."""
    try:
        profile = BrandProfile.model_validate(
            yaml.safe_load(kit.files[BRANDING_FILE].decode("utf-8"))
        )
    except (ValidationError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise TenantConfigError(f"{BRANDING_FILE} is not a valid brand profile: {exc}") from exc
    outside = brand_path_problems(profile, folder)
    if outside:
        raise TenantConfigError("; ".join(outside))
    with tempfile.TemporaryDirectory(prefix="brand-check-") as tmp:
        root = Path(tmp)
        for path, content in kit.files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        problems = brand_asset_problems(profile, root)
    if problems:
        raise TenantConfigError("; ".join(problems))
    return profile


def read_pricebook_file(folder: Path, tenant_id: str) -> PriceBook:
    path = folder / PRICEBOOK_FILE
    if not path.is_file():
        raise TenantConfigError(f"{PRICEBOOK_FILE} is not in {folder}")
    try:
        book = PriceBook.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (ValidationError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise TenantConfigError(f"{PRICEBOOK_FILE} is not a valid price book: {exc}") from exc
    if book.tenant_id != tenant_id:
        raise TenantConfigError(
            f"{PRICEBOOK_FILE} is for tenant {book.tenant_id!r}, not {tenant_id!r}"
        )
    return book


def open_items(book: PriceBook) -> list[str]:
    """Gaps the book still has. Names only; no prices are filled in."""
    items: list[str] = []
    for price_list in book.price_lists:
        for category in MaterialCategory:
            band = price_list.materials.get(category)
            if band is None:
                items.append(f"price list {price_list.id}: no {category.value} band")
            elif band.min_cents_per_sq_ft is None or band.max_cents_per_sq_ft is None:
                items.append(f"price list {price_list.id}: {category.value} band is empty")
    if book.cost_plus is None:
        items.append("no cost-plus settings: good/better/best will be empty")
    if not book.confirmed_by_owner:
        items.append("confirmed_by_owner is false")
    return items


def _payload_digest(payload: dict) -> str:
    return _digest(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def store_pricebook(session: Session, tenant_id: str, book: PriceBook) -> str:
    """Upsert the price book. Returns ``created``, ``updated`` or ``unchanged``."""
    payload = book.model_dump(mode="json")
    if PriceBook.model_validate(payload) != book:
        raise TenantConfigError("the price book does not survive a save and reload")
    digest = _payload_digest(payload)
    row = session.scalar(
        select(TenantPricebookRow).where(TenantPricebookRow.tenant_id == tenant_id)
    )
    if row is None:
        session.add(TenantPricebookRow(tenant_id=tenant_id, payload=payload, sha256=digest))
        return "created"
    if row.sha256 == digest:
        return "unchanged"
    row.payload = payload
    row.sha256 = digest
    return "updated"


@dataclass
class BrandStoreResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0


def store_brand_kit(session: Session, tenant_id: str, kit: BrandKit) -> BrandStoreResult:
    """Make the stored brand files match the kit. Files no longer in the kit are deleted."""
    result = BrandStoreResult()
    rows = {
        row.path: row
        for row in session.scalars(
            select(TenantBrandFileRow).where(TenantBrandFileRow.tenant_id == tenant_id)
        )
    }
    for path, content in kit.files.items():
        digest = _digest(content)
        row = rows.pop(path, None)
        if row is None:
            session.add(
                TenantBrandFileRow(
                    tenant_id=tenant_id,
                    path=path,
                    content=content,
                    sha256=digest,
                    size_bytes=len(content),
                )
            )
            result.created += 1
        elif row.sha256 == digest:
            result.unchanged += 1
        else:
            row.content = content
            row.sha256 = digest
            row.size_bytes = len(content)
            result.updated += 1
    for row in rows.values():
        session.delete(row)
        result.removed += 1
    return result


def ensure_tenant(session: Session, tenant_id: str) -> None:
    """Create the tenant row if it is missing. The id is the name; no shop name is invented."""
    if session.get(Tenant, tenant_id) is None:
        create_tenant(session, tenant_id, tenant_id)
