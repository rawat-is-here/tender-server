import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.gepnic import GePNICConnector
from app.db.models import Source, SourceRun
from app.db.seed import seed_from_configs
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
