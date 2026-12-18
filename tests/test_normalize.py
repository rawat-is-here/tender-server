from datetime import UTC, datetime

from app.ingestion.normalize import (
    clean_text,
    compute_content_hash,
    ensure_utc,
    extract_amount_from_text,
    parse_indian_datetime,
)


def test_clean_text_collapses_whitespace() -> None:
    assert clean_text("  4-Laning \n\t of   NH-130 \r\n ") == "4-Laning of NH-130"
    assert clean_text(None) == ""


def test_parse_indian_datetime_converts_ist_to_utc() -> None:
    # 17-Dec-2026 06:55 PM IST == 13:25 UTC
    dt = parse_indian_datetime("17-Dec-2026 06:55 PM")
    assert dt == datetime(2026, 12, 17, 13, 25, tzinfo=UTC)


def test_parse_indian_datetime_handles_slash_and_empty_markers() -> None:
    dt = parse_indian_datetime("04/01/2027 15:00")
    assert dt == datetime(2027, 1, 4, 9, 30, tzinfo=UTC)
    assert parse_indian_datetime("  ") is None
    assert parse_indian_datetime("N/A") is None
    assert parse_indian_datetime("invalid-date") is None


def test_ensure_utc_handles_naive_datetimes() -> None:
    naive = datetime(2026, 12, 20, 10, 0)
    assert ensure_utc(naive) == datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert ensure_utc(None) is None


def test_content_hash_stable_across_whitespace_and_case() -> None:
    dt = parse_indian_datetime("04-Jan-2027 03:00 PM")
    h1 = compute_content_hash("4-Laning   of Highway", dt)
    h2 = compute_content_hash("4-laning of highway", dt)
    assert h1 == h2

    extended = parse_indian_datetime("11-Jan-2027 03:00 PM")
    h3 = compute_content_hash("4-Laning of Highway", extended)
    assert h1 != h3


def test_extract_amount_from_text_parses_crore_lakh_and_rupees() -> None:
    assert extract_amount_from_text("4-laning EPC project worth Rs. 12.5 Cr in UP") == 125_000_000.0
    assert extract_amount_from_text("Road repair ₹ 45 Lakh work") == 4_500_000.0
    assert extract_amount_from_text("Estimated Bid Value: 2,50,00,000") == 25_000_000.0
    assert extract_amount_from_text("Routine road maintenance 2026") is None
