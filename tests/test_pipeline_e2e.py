import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.base import BaseConnector
from app.connectors.gepnic import GePNICConnector
from app.db.models import Source, SourceRun
from app.db.seed import seed_from_configs
from app.db.tender_filters import TenderFilterCriteria, matches_alert_criteria
from app.db.websites_catalog import apply_selected_websites
from app.ingestion.dedup import IncomingTender
from app.ingestion.pipeline import run_source_poll
from app.notifications.mailer import InMemoryEmailSender

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "etenders_orgwise_sample.json"


def test_portal1_vertical_slice_end_to_end_with_fixture(db_session: Session) -> None:
    seed_from_configs(db_session)
    source = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert source is not None

    sample_data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/home/getToken"):
            return httpx.Response(200, text="Server is up")
        return httpx.Response(200, json=sample_data)

    connector = GePNICConnector(
        source_code="etenders",
        base_url="https://etenders.gov.in",
        target_organisations=["National Highways Authority of India"],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    sender = InMemoryEmailSender()
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    first_run = run_source_poll(
        db_session,
        source=source,
        connector=connector,
        email_sender=sender,
        recipients=["bids@example.com"],
        now=now,
    )
    assert first_run.status == "SUCCESS"
    assert first_run.records_found == 10
    assert first_run.new_count == 10
    assert first_run.high_matches > 0
    assert first_run.emails_sent == first_run.high_matches

    # Re-running with unchanged listings must send 0 duplicate emails
    second_run = run_source_poll(
        db_session,
        source=source,
        connector=connector,
        email_sender=sender,
        recipients=["bids@example.com"],
        now=now,
    )
    assert second_run.status == "SUCCESS"
    assert second_run.new_count == 0
    assert second_run.unchanged_count == 10
    assert second_run.emails_sent == 0

    # Simulate deadline extension on the first tender -> triggers [UPDATED DEADLINE] email
    modified = json.loads(json.dumps(sample_data))
    modified["frontEndLatestActiveTendersList"][0]["closingDate"] = "25-Jan-2027 03:00 PM"
    connector_updated = GePNICConnector(
        source_code="etenders",
        base_url="https://etenders.gov.in",
        target_organisations=["National Highways Authority of India"],
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text="Server is up")
                if req.url.path.endswith("/home/getToken")
                else httpx.Response(200, json=modified)
            )
        ),
    )
    third_run = run_source_poll(
        db_session,
        source=source,
        connector=connector_updated,
        email_sender=sender,
        recipients=["bids@example.com"],
        now=now,
    )
    assert third_run.updated_count == 1
    assert third_run.emails_sent == 1
    assert "[UPDATED DEADLINE]" in sender.sent_messages[-1].subject

    runs = db_session.scalars(select(SourceRun)).all()
    assert len(runs) == 3


class _StubPortalConnector(BaseConnector):
    def __init__(self, items: list[IncomingTender]) -> None:
        self._items = items

    def health_check(self) -> bool:
        return True

    def fetch_listings(self) -> object:
        return self._items

    def parse_listings(self, raw_payload: object) -> list[IncomingTender]:
        return list(raw_payload)  # type: ignore[arg-type]


def test_instant_alerts_fire_for_unselected_portals(db_session: Session) -> None:
    seed_from_configs(db_session)
    # User selects only 3 websites for dashboard display; 4th website (nhidcl) is NOT selected.
    apply_selected_websites(db_session, ["gem", "nhai", "morth"])

    nhidcl_source = db_session.scalar(select(Source).where(Source.code == "nhidcl"))
    assert nhidcl_source is not None

    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    connector = _StubPortalConnector(
        [
            IncomingTender(
                original_tender_id="NHIDCL_UNSELECTED_001",
                title="Construction of two lane highway corridor in Assam",
                official_url="https://nhidcl.com/tender/001",
                authority="NHIDCL Guwahati",
                raw_publish_date="18-Dec-2026 01:30 PM",
                raw_closing_date="20-Jan-2027 04:30 PM",
            )
        ]
    )
    sender = InMemoryEmailSender()
    summary = run_source_poll(
        db_session,
        source=nhidcl_source,
        connector=connector,
        email_sender=sender,
        recipients=["bids@example.com"],
        now=now,
    )
    assert summary.status == "SUCCESS"
    assert summary.new_count == 1
    assert summary.emails_sent == 1
    assert len(sender.sent_messages) == 1
    assert "Construction of two lane highway corridor in Assam" in sender.sent_messages[0].html_body


def test_amount_check_runs_last_checks_title_first_then_pdf_fallback(db_session: Session) -> None:
    seed_from_configs(db_session)
    nhidcl_source = db_session.scalar(select(Source).where(Source.code == "nhidcl"))
    assert nhidcl_source is not None
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    from app.ingestion.dedup import upsert_tender

    # 1. Keyword fails -> pdf_amount_resolver must NOT be called (amount check has lowest priority)
    t_kw_fail = upsert_tender(
        db_session,
        nhidcl_source,
        IncomingTender(
            original_tender_id="AMT_1",
            title="Office stationery supply",
            official_url="https://nhidcl.com/amt1.pdf",
            raw_closing_date="20-Jan-2027 04:30 PM",
        ),
        now=now,
    ).tender
    pdf_calls: list[str] = []

    def _pdf_resolver(url: str) -> float | None:
        pdf_calls.append(url)
        return 100_000_000.0

    criteria = TenderFilterCriteria(include_kw="highway", amt_min="50000000")
    assert not matches_alert_criteria(t_kw_fail, "nhidcl", None, criteria, now=now, pdf_amount_resolver=_pdf_resolver)
    assert pdf_calls == []

    # 2. Keyword passes and title has amount -> pdf_amount_resolver is NOT called
    t_title_amt = upsert_tender(
        db_session,
        nhidcl_source,
        IncomingTender(
            original_tender_id="AMT_2",
            title="Highway package Rs. 12 Cr",
            official_url="https://nhidcl.com/amt2.pdf",
            raw_closing_date="20-Jan-2027 04:30 PM",
        ),
        now=now,
    ).tender
    assert matches_alert_criteria(t_title_amt, "nhidcl", None, criteria, now=now, pdf_amount_resolver=_pdf_resolver)
    assert t_title_amt.estimated_value == 120_000_000.0
    assert pdf_calls == []

    # 3. Keyword passes and title has no amount -> falls back to pdf_amount_resolver
    t_pdf_amt = upsert_tender(
        db_session,
        nhidcl_source,
        IncomingTender(
            original_tender_id="AMT_3",
            title="Highway construction package",
            official_url="https://nhidcl.com/amt3.pdf",
            raw_closing_date="20-Jan-2027 04:30 PM",
        ),
        now=now,
    ).tender
    assert matches_alert_criteria(t_pdf_amt, "nhidcl", None, criteria, now=now, pdf_amount_resolver=_pdf_resolver)
    assert t_pdf_amt.estimated_value == 100_000_000.0
    assert pdf_calls == ["https://nhidcl.com/amt3.pdf"]


def test_stale_sliding_tender_not_counted_as_new_or_emailed_on_subsequent_poll(
    db_session: Session,
) -> None:
    seed_from_configs(db_session)
    up_src = db_session.scalar(select(Source).where(Source.code == "up"))
    assert up_src is not None
    # Simulate a source that has already completed an earlier poll
    now = datetime(2026, 12, 19, 0, 30, tzinfo=UTC)
    up_src.last_success_at = now - timedelta(minutes=5)
    db_session.commit()

    connector = _StubPortalConnector(
        [
            # 3-day-old tender sliding up past the 150-row cap
            IncomingTender(
                original_tender_id="UP_OLD_SLIDE_1",
                title="Old Dec 16 road repair sliding up",
                official_url="https://etender.up.nic.in/#/FrontEndLatestActiveTendersOrgwise?org=PWD",
                authority="Chief Engineer Agra Zone PWD Agra UP",
                raw_publish_date="16-Dec-2026 09:00 AM",
                raw_closing_date="22-Dec-2026 12:30 PM",
            ),
            # Brand-new tender announced within the last 24h
            IncomingTender(
                original_tender_id="UP_FRESH_NEW_2",
                title="Brand new highway bypass announced today",
                official_url="https://etender.up.nic.in/#/FrontEndLatestActiveTendersOrgwise?org=PWD",
                authority="Chief Engineer Agra Zone PWD Agra UP",
                raw_publish_date="19-Dec-2026 05:30 AM",
                raw_closing_date="29-Dec-2026 05:00 PM",
            ),
        ]
    )
    sender = InMemoryEmailSender()
    summary = run_source_poll(
        db_session,
        source=up_src,
        connector=connector,
        email_sender=sender,
        recipients=["bids@example.com"],
        now=now,
    )
    assert summary.records_found == 2
    assert summary.new_count == 1
    assert summary.emails_sent == 1
    assert len(sender.sent_messages) == 1
    assert "UP_FRESH_NEW_2" in sender.sent_messages[0].text_body
    assert "UP_OLD_SLIDE_1" not in sender.sent_messages[0].text_body
