"""Shop user CLI: create, list, and disable. Passwords are never stored in the clear."""

from pathlib import Path

from stone_estimator.config import get_settings
from stone_estimator.db import (
    Base,
    create_tenant,
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.users import authenticate_shop_user, main


def test_cli_creates_lists_and_disables_a_shop_user(tmp_path: Path, monkeypatch, capsys) -> None:
    url = f"sqlite:///{tmp_path / 'users.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    with open_tenant_session(make_session_factory(engine), "tenant-a") as session:
        create_tenant(session, "tenant-a", "Tenant A")
    engine.dispose()
    try:
        missing = main(
            ["create", "--tenant", "missing", "--email", "a@example.com", "--password", "password1"]
        )
        assert missing == 1
        assert capsys.readouterr().out == ""

        created = main(
            [
                "create",
                "--tenant",
                "tenant-a",
                "--email",
                "Owner@Example.COM",
                "--password",
                "password1",
            ]
        )
        assert created == 0
        captured = capsys.readouterr()
        assert "email=owner@example.com" in captured.out
        assert "password1" not in captured.out
        assert "password1" not in captured.err
        db_bytes = Path(tmp_path / "users.db").read_bytes()
        assert b"password1" not in db_bytes

        listed = main(["list", "--tenant", "tenant-a"])
        assert listed == 0
        listing = capsys.readouterr().out
        assert "owner@example.com" in listing
        assert "active" in listing
        assert "password1" not in listing

        user = authenticate_shop_user("owner@example.com", "password1")
        assert user is not None
        assert user.tenant_id == "tenant-a"

        disabled = main(["disable", "--tenant", "tenant-a", "--email", "owner@example.com"])
        assert disabled == 0
        assert authenticate_shop_user("owner@example.com", "password1") is None
        listed_again = main(["list", "--tenant", "tenant-a"])
        assert listed_again == 0
        assert "disabled" in capsys.readouterr().out
    finally:
        dispose_engine()
        get_settings.cache_clear()
