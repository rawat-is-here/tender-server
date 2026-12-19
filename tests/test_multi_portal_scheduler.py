import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.registry import build_connector_for_source
from app.db.models import NotificationLog, Source
from app.db.seed import seed_from_configs
from app.notifications.mailer import InMemoryEmailSender
from app.scheduler.jobs import build_scheduler, run_all_sources_once

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
PORTAL_CODES = ["etenders", "up", "maha", "mp"]


@pytest.mark.parametrize("portal_code", PORTAL_CODES)
def test_all_five_portals_parse_saved_fixtures(db_session: Session, portal_code: str) -> None:
    seed_from_configs(db_session)
    source = db_session.scalar(select(Source).where(Source.code == portal_code))
    assert source is not None

    sample = json.loads((FIXTURES_DIR / f"{portal_code}_orgwise_sample.json").read_text(encoding="utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/home/getToken"):
            return httpx.Response(200, text="Server is up")
        return httpx.Response(200, json=sample)

    connector = build_connector_for_source(
        source,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    items = connector.parse_listings(connector.fetch_listings())
    assert len(items) == 10
    assert all(item.official_url.startswith(source.base_url) for item in items)


def test_malformed_rows_are_skipped_safely() -> None:
    from app.connectors.base import RawPortalPayload
    from app.connectors.gepnic import GePNICConnector

    conn = GePNICConnector(
        source_code="up",
        base_url="https://etender.up.nic.in",
        target_organisations=["UPEIDA"],
    )
    raw = RawPortalPayload(
        source_code="up",
        items=[
            "not-a-dict",  # type: ignore[list-item]
            {"tenderId": "", "tenderTitle": "Missing ID"},
            {"tenderId": "T-1", "tenderTitle": ""},
            {"tenderId": "T-2", "tenderTitle": "Valid Bridge Work", "workItemId": "w1"},
        ],
    )
    parsed = conn.parse_listings(raw)
    assert len(parsed) == 1
    assert parsed[0].original_tender_id == "T-2"


def test_one_failing_portal_does_not_block_other_four_and_triggers_admin_alert(
    db_session: Session,
) -> None:
    seed_from_configs(db_session)
    sender = InMemoryEmailSender()
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    def connector_factory(source: Source):
        if source.code == "mp":
            def fail_handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(503, text="Service Unavailable")

            return build_connector_for_source(
                source,
                client=httpx.Client(transport=httpx.MockTransport(fail_handler)),
            )

        sample_path = FIXTURES_DIR / f"{source.code}_orgwise_sample.json"
        if not sample_path.exists():
            sample_path = FIXTURES_DIR / "etenders_orgwise_sample.json"
        sample = json.loads(sample_path.read_text(encoding="utf-8"))

        def ok_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/home/getToken"):
                return httpx.Response(200, text="Server is up")
            if source.code in {"etenders", "up", "maha", "mp", "coalindia", "ntpc"}:
                return httpx.Response(200, json=sample)
            if source.code == "gem":
                return httpx.Response(200, json={"response": {"response": {"docs": []}}})
            if source.code == "nmdc":
                return httpx.Response(200, json={"data": [], "totalPages": 1})
            if source.code == "bse_notices":
                return httpx.Response(200, text="<rss><channel></channel></rss>")
            return httpx.Response(200, text="<html><body><table></table><a href='#'></a></body></html>")

        return build_connector_for_source(
            source,
            client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
        )

    # Simulate 3 consecutive runs where `mp` stays down (other GePNIC/HTML portals isolated)
    for run_num in range(1, 4):
        summaries = run_all_sources_once(
            db_session,
            email_sender=sender,
            recipients=["bids@example.com"],
            admin_recipients=["admin@example.com"],
            connector_factory=connector_factory,
            now=now,
        )
        assert len(summaries) == 16
        by_code = {s.source_code: s for s in summaries}
        assert by_code["mp"].status == "FAILED"
        for ok_code in ["etenders", "up", "maha"]:
            assert by_code[ok_code].status == "SUCCESS"
            if run_num == 1:
                assert by_code[ok_code].new_count == 10

    admin_logs = db_session.scalars(
        select(NotificationLog).where(NotificationLog.alert_type == "SOURCE_ERROR")
    ).all()
    assert len(admin_logs) == 1
    assert admin_logs[0].status == "SENT"
    assert any("[SOURCE ERROR]" in m.subject for m in sender.sent_messages)


def test_build_scheduler_registers_all_five_portals_and_digest(db_session: Session) -> None:
    seed_from_configs(db_session)
    scheduler = build_scheduler(db_session)
    job_ids = {job.id for job in scheduler.get_jobs()}
    assert job_ids == {
        "poll_etenders",
        "poll_up",
        "poll_maha",
        "poll_mp",
        "poll_coalindia",
        "poll_ntpc",
        "poll_seci",
        "poll_dfccil",
        "poll_nmcg",
        "poll_upeida_web",
        "poll_recpdcl",
        "poll_pfccl",
        "poll_bse_notices",
        "poll_gem",
        "poll_nhidcl",
        "poll_nmdc",
        "daily_digest",
    }


def test_daily_digest_job_disabled_so_no_deadline_or_digest_emails_sent() -> None:
    from app.scheduler.jobs import daily_digest_job

    assert daily_digest_job() == 0
