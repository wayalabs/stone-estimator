"""Inch intake: exact square feet, per-piece round-up, and price-book rates."""

from decimal import Decimal

from stone_estimator.config import Settings
from stone_estimator.pipeline.pricing import job_sq_ft, piece_sq_ft, round_sq_ft
from stone_estimator.web.forms import inches_to_sq_ft, prepare_form
from tests.conftest import DATA_DIR


def test_inches_to_sq_ft_and_round_half_up() -> None:
    assert inches_to_sq_ft(Decimal("96"), Decimal("25.5")) == Decimal("17")
    assert inches_to_sq_ft(Decimal("120"), Decimal("25.5")) == Decimal("21.25")
    assert inches_to_sq_ft(Decimal("120"), Decimal("4")) == Decimal("120") * Decimal("4") / Decimal(
        144
    )
    assert piece_sq_ft(96, 25.5) == 17
    assert piece_sq_ft(120, 25.5) == 21  # 21.25 rounds half up to 21
    assert piece_sq_ft(120, 4) == 3  # 3.333... rounds to 3
    assert round_sq_ft(Decimal("10.49")) == 10
    assert round_sq_ft(Decimal("10.50")) == 11


def _job(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {
        "tenant_id": "example",
        "piece_length_in": ["120", "48"],
        "piece_depth_in": ["25.5", "36"],
        "piece_label": ["Run", "Island"],
        "backsplash_height_in": "4",
        "area": "Kitchen",
        "material_category": "quartz",
        "thickness": "3cm",
        "customer_type": "homeowner",
        "customer_relationship": "repeat",
        "installed_price": "55.00",
        "quartz_disclosure_acknowledged": "true",
    }
    body.update(extra)
    return body


def test_form_converts_pieces_and_backsplash() -> None:
    state = prepare_form(_job(), Settings(data_dir=DATA_DIR), price=True)
    assert state.errors == []
    assert state.request is not None
    pieces = state.request.pieces
    assert [(piece.label, piece.length_in, piece.depth_in) for piece in pieces] == [
        ("Run", 120.0, 25.5),
        ("Island", 48.0, 36.0),
        ("Backsplash", 168.0, 4.0),
    ]
    # 21.25 + 12 + 4.666... = 37.916..., rounded half up once to 38.
    assert job_sq_ft(state.request) == Decimal(38)
    assert state.size_note.startswith("38 sq ft.")
    assert "21.25" in state.size_note
    assert "4.67" in state.size_note
    assert state.request.rate_cents_per_sq_ft == 5500


def test_example_book_price_is_loaded() -> None:
    state = prepare_form(
        {},
        Settings(data_dir=DATA_DIR),
        price=False,
        prefill_book_price=True,
    )
    assert state.errors == []
    quartz = next(price for price in state.book_prices if price.category == "quartz")
    assert quartz.min_dollars == "50.00"
    assert quartz.max_dollars == "60.00"
    assert state.values["installed_price"] == "50.00"
    assert state.price_filled is True
    sink = next(addon for addon in state.addons if addon.code == "kitchen_sink_cutout")
    assert sink.unit_price == "$100.00"
    assert "example" in state.price_books
    assert "t001" in state.price_books


def test_t001_book_price_is_loaded_without_internal_rates() -> None:
    state = prepare_form(
        {"tenant_id": "t001"},
        Settings(data_dir=DATA_DIR),
        price=False,
        prefill_book_price=True,
    )
    assert state.errors == []
    quartz = next(price for price in state.book_prices if price.category == "quartz")
    marble = next(price for price in state.book_prices if price.category == "marble")
    assert quartz.min_dollars == "60.00"
    assert quartz.max_dollars == "78.00"
    assert marble.min_dollars == "72.00"
    assert marble.max_dollars == "160.00"
    assert state.values["installed_price"] == "60.00"
    assert state.price_list_id == "2026-11"
    sink = next(addon for addon in state.addons if addon.code == "kitchen_sink_cutout")
    assert sink.unit_price == "$200.00"
    blob = repr(state.book_prices) + repr(state.addons) + repr(state.values)
    assert "slab_markup" not in blob
    assert "cost_plus" not in blob
    assert "min_profit" not in blob


def test_blank_trailing_piece_row_is_ignored() -> None:
    state = prepare_form(
        _job(
            piece_length_in=["120", ""],
            piece_depth_in=["25.5", "25.5"],
            piece_label=["Run", ""],
            backsplash_height_in="0",
        ),
        Settings(data_dir=DATA_DIR),
        price=True,
    )
    assert state.errors == []
    assert state.request is not None
    assert [(piece.label, piece.length_in, piece.depth_in) for piece in state.request.pieces] == [
        ("Run", 120.0, 25.5)
    ]


def test_missing_price_book_is_an_error() -> None:
    state = prepare_form(
        {"tenant_id": "missing-book"},
        Settings(data_dir=DATA_DIR),
        price=False,
        prefill_book_price=True,
    )
    assert any("No price book" in error for error in state.errors)
    assert state.book_prices == []
    assert state.addons == []
