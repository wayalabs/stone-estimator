"""The unauthenticated estimate stays customer-facing: no cost build-up, no cost-plus."""

import pytest
from fastapi.testclient import TestClient

from stone_estimator.api.estimate import run_estimate_check
from stone_estimator.config import Settings, get_settings
from stone_estimator.main import create_app
from stone_estimator.pipeline.models import QuoteRequest
from tests.conftest import DATA_DIR
from tests.test_api_quotes import World, _auth, _payload, world  # noqa: F401
from tests.test_web import _form

COST_PLUS = {
    "pricing_mode": "cost_plus",
    "slab_unit_cost_cents": 90_000,
    "slab_count": 2,
    "rate_cents_per_sq_ft": None,
}
LEAK_WORDS = ("Handling", "Slab cost", "Fabricator and installer", "internal_breakdown")


def _settings(**kw: object) -> Settings:
    return Settings(data_dir=DATA_DIR, **kw)


def _client(**kw: object) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: _settings(**kw)
    return TestClient(app)


def _body(tenant: str = "example", **kw: object) -> dict:
    return _payload(tenant, addons={}, **kw)


def test_core_returns_build_up_only_when_keyed() -> None:
    request = QuoteRequest.model_validate(_body("example", **COST_PLUS))
    keyed = run_estimate_check(request, _settings(), keyed=True)
    anonymous = run_estimate_check(request, _settings(), keyed=False)
    assert keyed.internal_breakdown
    assert anonymous.internal_breakdown == []
    assert anonymous.total_cents == keyed.total_cents


@pytest.mark.parametrize(
    "extra",
    [
        COST_PLUS,
        {"slab_unit_cost_cents": 90_000},
        {"supplier_tax_bps": 725},
    ],
)
def test_anonymous_cost_inputs_are_refused(extra: dict) -> None:
    response = _client().post("/v1/estimate/check", json=_body("example", **extra))
    assert response.status_code == 403
    assert "API key" in response.json()["detail"]
    assert not any(word in response.text for word in LEAK_WORDS)


def test_anonymous_rate_estimate_has_no_build_up() -> None:
    response = _client().post("/v1/estimate/check", json=_body("t001"))
    assert response.status_code == 200
    assert "internal_breakdown" not in response.json()
    assert response.json()["total_cents"] > 0


def test_keyed_cost_plus_returns_build_up(world: World) -> None:  # noqa: F811
    response = world.client.post(
        "/v1/estimate/check",
        json=_body("tenant-a", **COST_PLUS),
        headers=_auth(world.keys["tenant-a"]),
    )
    assert response.status_code == 200
    assert response.json()["internal_breakdown"]


def test_key_for_another_tenant_is_refused(world: World) -> None:  # noqa: F811
    response = world.client.post(
        "/v1/estimate/check",
        json=_body("tenant-b", **COST_PLUS),
        headers=_auth(world.keys["tenant-a"]),
    )
    assert response.status_code == 403
    assert not any(word in response.text for word in LEAK_WORDS)


def test_bad_key_is_401_not_anonymous(world: World) -> None:  # noqa: F811
    response = world.client.post(
        "/v1/estimate/check",
        json=_body("tenant-a"),
        headers=_auth("sek.tenant-a." + "x" * 43),
    )
    assert response.status_code == 401


def test_public_rate_limit_returns_429_with_retry_after() -> None:
    client = _client(public_estimate_rate_limit=3)
    for _ in range(3):
        assert client.post("/v1/estimate/check", json=_body()).status_code == 200
    blocked = client.post("/v1/estimate/check", json=_body())
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_rate_limit_counts_each_forwarded_client_separately() -> None:
    client = _client(public_estimate_rate_limit=1, client_ip_header="X-Forwarded-For")
    first = {"X-Forwarded-For": "203.0.113.1"}
    second = {"X-Forwarded-For": "203.0.113.2"}
    assert client.post("/v1/estimate/check", json=_body(), headers=first).status_code == 200
    assert client.post("/v1/estimate/check", json=_body(), headers=first).status_code == 429
    assert client.post("/v1/estimate/check", json=_body(), headers=second).status_code == 200


def test_missing_configured_client_header_is_an_error() -> None:
    client = _client(public_estimate_rate_limit=5, client_ip_header="X-Forwarded-For")
    assert client.post("/v1/estimate/check", json=_body()).status_code == 400


def test_limit_of_zero_is_an_explicit_off_switch() -> None:
    client = _client(public_estimate_rate_limit=0)
    for _ in range(40):
        assert client.post("/v1/estimate/check", json=_body()).status_code == 200


def test_keyed_requests_are_not_rate_limited(world: World) -> None:  # noqa: F811
    headers = _auth(world.keys["tenant-a"])
    for _ in range(35):
        response = world.client.post("/v1/estimate/check", json=_body("tenant-a"), headers=headers)
        assert response.status_code == 200


def test_web_form_is_rate_limited() -> None:
    client = _client(public_estimate_rate_limit=2)
    codes = [
        client.post("/estimate", data=_form(), headers={"Origin": "http://testserver"}).status_code
        for _ in range(3)
    ]
    assert codes[:2] == [200, 200]
    assert codes[2] == 429
