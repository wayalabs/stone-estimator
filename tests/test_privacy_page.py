"""The privacy page is public, names the operator, and matches what the app does."""

from fastapi.testclient import TestClient

from stone_estimator.config import Settings, get_settings
from stone_estimator.main import create_app
from tests.conftest import DATA_DIR


def _client(**settings: object) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=DATA_DIR, **settings)
    return TestClient(app)


def test_privacy_page_names_the_operator_and_is_linked_from_every_page() -> None:
    client = _client()
    page = client.get("/privacy")
    assert page.status_code == 200
    assert "Wayalabs LLC" in page.text
    assert "Cincinnati, Ohio" in page.text
    assert "laws of the State of Ohio" in page.text
    assert "Waya Labs" not in page.text
    assert "Privacy policy" in page.text
    assert "cookies" in page.text
    for path in ("/", "/estimate", "/quotes", "/privacy"):
        assert 'href="/privacy"' in client.get(path).text


def test_contact_shows_only_when_configured() -> None:
    assert "mailto:" not in _client().get("/privacy").text
    configured = _client(privacy_contact="privacy@example.com").get("/privacy")
    assert 'href="mailto:privacy@example.com"' in configured.text


def test_privacy_page_sets_no_cookies_and_no_secrets() -> None:
    response = _client().get("/privacy")
    assert "set-cookie" not in response.headers
    assert "<script" not in response.text
