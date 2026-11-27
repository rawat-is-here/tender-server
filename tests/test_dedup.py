from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from app.db.models import Source
from app.ingestion.dedup import IncomingTender, UpsertAction, upsert_tender


def _make_source(db: Session, code: str = "etenders") -> Source:
    src = Source(
        code=code,
        name="CPPP",
        base_url="https://etenders.gov.in",
        target_organisations=["National Highways Authority of India"],
    )
    db.add(src)
    db.flush()
    return src


def _sample_item(
    tender_id: str = "2026_NHAI_301671_1",
    title: str = "Construction of 4-Lane Bypass on NH-130 (EPC)",
    closing: str = "04-Jan-2027 03:00 PM",
) -> IncomingTender:
    return IncomingTender(
        original_tender_id=tender_id,
        title=title,
        official_url="https://etenders.gov.in/FrontEndTenderDetailsExternal?tnid=abc",
        reference_no="NHAI/RO/2026/01",
        authority="National Highways Authority of India||RO-Raipur",
        raw_publish_date="17-Dec-2026 06:55 PM",
        raw_closing_date=closing,
        raw_opening_date="05-Jan-2027 03:30 PM",
        work_item_id="abc",
    )


def test_upsert_new_unchanged_and_updated_on_deadline_extension(db_session: Session) -> None:
    src = _make_source(db_session)
    t0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)

    res1 = upsert_tender(db_session, src, _sample_item(), now=t0)
    assert res1.action == UpsertAction.NEW
    assert res1.tender.match_outcome == "PENDING"
    assert res1.tender.previous_closing_date is None

    # Re-ingesting identical item with whitespace variation is UNCHANGED
    res2 = upsert_tender(
        db_session,
        src,
        _sample_item(title="  Construction of  4-Lane Bypass on NH-130 (EPC) "),
        now=t1,
    )
    assert res2.action == UpsertAction.UNCHANGED
    assert res2.tender.id == res1.tender.id
    assert res2.changed_fields == []

    # Pretend Smart Checks had already classified it
    res2.tender.match_outcome = "HIGH_MATCH"
    db_session.flush()

    # Extending closing date triggers UPDATED, saves previous_closing_date, resets match_outcome
    res3 = upsert_tender(
        db_session,
        src,
        _sample_item(closing="18-Jan-2027 03:00 PM"),
        now=t2,
    )
    assert res3.action == UpsertAction.UPDATED
    assert res3.changed_fields == ["closing_date"]
    assert res3.tender.previous_closing_date is not None
    assert res3.tender.match_outcome == "PENDING"


def test_upsert_updated_on_title_change(db_session: Session) -> None:
    src = _make_source(db_session)
    upsert_tender(db_session, src, _sample_item())
    res = upsert_tender(
        db_session,
        src,
        _sample_item(title="Construction of 6-Lane Bypass on NH-130 (HAM)"),
    )
    assert res.action == UpsertAction.UPDATED
    assert res.changed_fields == ["title"]


def test_same_tender_id_across_different_sources_is_isolated(db_session: Session) -> None:
    s1 = _make_source(db_session, code="etenders")
    s2 = _make_source(db_session, code="up")

    r1 = upsert_tender(db_session, s1, _sample_item(tender_id="T-100"))
    r2 = upsert_tender(db_session, s2, _sample_item(tender_id="T-100"))
    assert r1.action == UpsertAction.NEW
    assert r2.action == UpsertAction.NEW
    assert r1.tender.id != r2.tender.id


def test_upsert_rejects_blank_required_fields(db_session: Session) -> None:
    src = _make_source(db_session)
    with pytest.raises(ValueError):
        upsert_tender(db_session, src, _sample_item(tender_id="  "))
