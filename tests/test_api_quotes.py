"""Quote routes: API-key auth, tenant isolation, approval, and a reproducible PDF."""

import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import select

from stone_estimator.config import get_settings
from stone_estimator.db import (
    Base,
    create_tenant,
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.db.models import ApiKeyRow
from stone_estimator.db.session import get_session_factory
from stone_estimator.keys import generate_api_key, hash_api_key, issue_api_key, revoke_api_key
from stone_estimator.main import create_app
from stone_estimator.pipeline.render import money
from tests.conftest import DATA_DIR


@dataclass
class World:
    client: TestClient
    keys: dict[str, str]
    data_dir: Path

    def __repr__(self) -> str:
        return f"World(tenants={sorted(self.keys)}, data_dir={self.data_dir})"


def _stage(root: Path) -> Path:
    data = root / "data"
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    book = (DATA_DIR / "tenants" / "example" / "pricebook.yaml").read_text(encoding="utf-8")
    brand = (DATA_DIR / "tenants" / "example" / "branding.yaml").read_text(encoding="utf-8")
    for tenant_id in ("tenant-a", "tenant-b"):
        dest = data / "tenants" / tenant_id
        dest.mkdir(parents=True)
        (dest / "pricebook.yaml").write_text(
            book.replace("tenant_id: example", f"tenant_id: {tenant_id}", 1),
            encoding="utf-8",
        )
        (dest / "branding.yaml").write_text(brand, encoding="utf-8")
    return data


def _payload(tenant_id: str, **overrides: object) -> dict:
    body = {
        "tenant_id": tenant_id,
        "customer": {"name": "Test Customer"},
        "project_name": "Test project",
        "project_address": "1 Example St",
        "project_state": "OH",
        "quote_date": "2026-11-17",
        "material_category": "quartz",
        "material_name": "Example White",
        "thickness": "3cm",
        "sq_ft_override": 40,
        "rate_cents_per_sq_ft": 5500,
        "addons": {"kitchen_sink_cutout": 1},
        "quartz_disclosure_acknowledged": True,
    }
    body.update(overrides)
    return body


def _auth(raw: str) -> dict[str, str]:
    return {"X-API-Key": raw}


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _pdf_text(pdf: bytes) -> str:
    return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = _stage(tmp_path)
    url = f"sqlite:///{tmp_path / 'app.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data_dir))
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    keys: dict[str, str] = {}
    factory = make_session_factory(engine)
    for tenant_id in ("tenant-a", "tenant-b"):
        with open_tenant_session(factory, tenant_id) as session:
            create_tenant(session, tenant_id, tenant_id)
            _row, raw = issue_api_key(session, tenant_id, "test")
            keys[tenant_id] = raw
    engine.dispose()
    app = create_app()
    with TestClient(app) as client:
        yield World(client=client, keys=keys, data_dir=data_dir)
    dispose_engine()
    get_settings.cache_clear()


def test_health_stays_public(world: World) -> None:
    assert world.client.get("/health").status_code == 200
    assert world.client.get("/health").json()["status"] == "ok"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v1/quotes"),
        ("post", "/v1/quotes"),
        ("get", "/v1/quotes/1"),
        ("post", "/v1/quotes/1/approve"),
        ("get", "/v1/quotes/1/pdf"),
    ],
)
def test_quote_routes_require_a_key(world: World, method: str, path: str) -> None:
    kwargs = {"json": _payload("tenant-a")} if method == "post" and path == "/v1/quotes" else {}
    response = getattr(world.client, method)(path, **kwargs)
    assert response.status_code == 401
    assert response.json()["detail"] == "invalid API key"


def test_bad_and_revoked_keys_are_401(world: World) -> None:
    bad = world.client.get("/v1/quotes", headers=_auth("sek.tenant-a." + "b" * 40))
    assert bad.status_code == 401
    assert bad.json()["detail"] == "invalid API key"

    tampered = world.keys["tenant-a"].replace("sek.tenant-a.", "sek.tenant-b.", 1)
    assert world.client.get("/v1/quotes", headers=_auth(tampered)).status_code == 401

    raw = world.keys["tenant-a"]
    assert world.client.get("/v1/quotes", headers=_auth(raw)).status_code == 200
    factory = get_session_factory()
    with open_tenant_session(factory, "tenant-a") as session:
        row = session.scalar(select(ApiKeyRow).where(ApiKeyRow.key_hash == hash_api_key(raw)))
        assert row is not None
        revoke_api_key(session, "tenant-a", row.id)
    revoked = world.client.get("/v1/quotes", headers=_auth(raw))
    assert revoked.status_code == 401
    assert revoked.json()["detail"] == "invalid API key"
    assert raw not in revoked.text


def test_configured_env_key_is_accepted_without_printing_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = generate_api_key("tenant-a")
    monkeypatch.setenv("STONE_ESTIMATOR_API_KEY", raw)
    get_settings.cache_clear()
    listed = world.client.get("/v1/quotes", headers=_auth(raw))
    assert listed.status_code == 200
    assert raw not in listed.text
    factory = get_session_factory()
    with open_tenant_session(factory, "tenant-a") as session:
        row = session.scalar(select(ApiKeyRow).where(ApiKeyRow.key_hash == hash_api_key(raw)))
        assert row is not None
        assert row.key_hash != raw
        assert raw not in row.key_prefix
    other = world.client.get("/v1/quotes", headers=_auth(generate_api_key("tenant-a")))
    assert other.status_code == 401


def test_saved_total_matches_check_and_keeps_inputs(world: World) -> None:
    body = _payload("tenant-a")
    check = world.client.post("/v1/estimate/check", json=body)
    assert check.status_code == 200
    saved = world.client.post("/v1/quotes", headers=_auth(world.keys["tenant-a"]), json=body)
    assert saved.status_code == 201
    record = saved.json()
    assert record["status"] == "draft"
    assert record["quote"]["approved"] is False
    assert record["total_cents"] == check.json()["total_cents"]
    assert record["quote"]["total_cents"] == check.json()["total_cents"]
    assert record["price_list_id"] == check.json()["price_list_id"]
    assert record["quote"]["price_list_id"] == check.json()["price_list_id"]
    assert record["quote"]["request"]["sq_ft_override"] == 40
    assert record["quote"]["request"]["material_name"] == "Example White"
    assert record["quote"]["request"]["rate_cents_per_sq_ft"] == 5500
    listed = world.client.get("/v1/quotes", headers=_auth(world.keys["tenant-a"]))
    assert [row["id"] for row in listed.json()] == [record["id"]]
    assert listed.json()[0]["total_cents"] == record["total_cents"]


def test_snapshot_unchanged_after_price_book_edit(world: World) -> None:
    body = _payload("tenant-a")
    saved = world.client.post("/v1/quotes", headers=_auth(world.keys["tenant-a"]), json=body)
    assert saved.status_code == 201
    original = saved.json()["total_cents"]
    quote_id = saved.json()["id"]

    path = world.data_dir / "tenants" / "tenant-a" / "pricebook.yaml"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("unit_price_cents: 10000", "unit_price_cents: 20000", 1),
        encoding="utf-8",
    )
    again = world.client.get(f"/v1/quotes/{quote_id}", headers=_auth(world.keys["tenant-a"]))
    assert again.json()["total_cents"] == original
    assert again.json()["quote"]["total_cents"] == original
    recheck = world.client.post("/v1/estimate/check", json=body)
    assert recheck.json()["total_cents"] != original


def test_tenant_isolation_on_read_approve_and_pdf(world: World) -> None:
    created = world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-b"]),
        json=_payload("tenant-b"),
    )
    assert created.status_code == 201
    quote_id = created.json()["id"]
    other = _auth(world.keys["tenant-a"])

    assert world.client.get("/v1/quotes", headers=other).json() == []
    assert world.client.get(f"/v1/quotes/{quote_id}", headers=other).status_code == 404
    denied = world.client.post(f"/v1/quotes/{quote_id}/approve", headers=other)
    assert denied.status_code == 404
    pdf = world.client.get(f"/v1/quotes/{quote_id}/pdf", headers=other)
    assert pdf.status_code == 404
    assert not pdf.content.startswith(b"%PDF")

    still = world.client.get(f"/v1/quotes/{quote_id}", headers=_auth(world.keys["tenant-b"]))
    assert still.status_code == 200
    assert still.json()["status"] == "draft"


def test_mismatched_tenant_in_body_is_not_saved(world: World) -> None:
    response = world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-a"]),
        json=_payload("tenant-b"),
    )
    assert response.status_code == 403
    assert world.client.get("/v1/quotes", headers=_auth(world.keys["tenant-a"])).json() == []
    assert world.client.get("/v1/quotes", headers=_auth(world.keys["tenant-b"])).json() == []


def test_unapproved_pdf_requires_draft_and_approved_pdf_renders(world: World) -> None:
    saved = world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-a"]),
        json=_payload("tenant-a"),
    )
    quote_id = saved.json()["id"]
    total = saved.json()["total_cents"]
    headers = _auth(world.keys["tenant-a"])

    refused = world.client.get(f"/v1/quotes/{quote_id}/pdf", headers=headers)
    assert refused.status_code == 409
    assert not refused.content.startswith(b"%PDF")

    draft = world.client.get(f"/v1/quotes/{quote_id}/pdf?draft=true", headers=headers)
    assert draft.status_code == 200
    assert draft.headers["content-type"] == "application/pdf"
    assert draft.content.startswith(b"%PDF")
    draft_text = _pdf_text(draft.content)
    assert "DRAFT" in draft_text
    assert money(total) in draft_text

    approved = world.client.post(f"/v1/quotes/{quote_id}/approve", headers=headers)
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    assert approved.json()["quote"]["approved"] is True
    assert approved.json()["approved_by_key_id"] is not None
    again = world.client.post(f"/v1/quotes/{quote_id}/approve", headers=headers)
    assert again.status_code == 200
    assert _instant(again.json()["approved_at"]) == _instant(approved.json()["approved_at"])
    assert again.json()["approved_by_key_id"] == approved.json()["approved_by_key_id"]

    pdf = world.client.get(f"/v1/quotes/{quote_id}/pdf", headers=headers)
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")
    approved_text = _pdf_text(pdf.content)
    assert "DRAFT" not in approved_text
    assert money(total) in approved_text
    assert len(PdfReader(BytesIO(pdf.content)).pages) == 1


def test_high_severity_flag_blocks_approval(world: World) -> None:
    saved = world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-a"]),
        json=_payload("tenant-a", sq_ft_override=500),
    )
    assert saved.status_code == 201
    assert any(flag["severity"] == "high" for flag in saved.json()["quote"]["flags"])
    quote_id = saved.json()["id"]
    denied = world.client.post(
        f"/v1/quotes/{quote_id}/approve",
        headers=_auth(world.keys["tenant-a"]),
    )
    assert denied.status_code == 409
    still = world.client.get(f"/v1/quotes/{quote_id}", headers=_auth(world.keys["tenant-a"]))
    assert still.json()["status"] == "draft"
