from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import NotificationLog, Source
from app.ingestion.dedup import IncomingTender, upsert_tender
from app.notifications.mailer import InMemoryEmailSender
from app.notifications.service import send_daily_digest, send_instant_alert
from app.rules.engine import MatchOutcome


def test_send_instant_alert_is_idempotent_and_logs_failures(db_session: Session) -> None:
    src = Source(code="etenders", name="CPPP", base_url="https://etenders.gov.in", target_organisations=[])
    db_session.add(src)
    db_session.flush()

    res = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="2026_NHAI_999",
            title="4-Laning of NH-130 (EPC)",
            official_url="https://etenders.gov.in/FrontEndTenderDetailsExternal?tnid=xyz",
            authority="National Highways Authority of India",
            raw_closing_date="04-Jan-2027 03:00 PM",
        ),
    )
    res.tender.match_outcome = MatchOutcome.HIGH_MATCH.value
    res.tender.match_reasons = {"summary": "Priority authority (NHAI) + EPC", "days_left": 10, "urgent": False}
    db_session.flush()

    sender = InMemoryEmailSender(fail_on_recipient="bad@example.com")
    recipients = ["team@example.com", "bad@example.com"]

    sent_first = send_instant_alert(
        db_session,
        tender=res.tender,
        source_name=src.name,
        recipients=recipients,
        sender=sender,
    )
    assert sent_first == 1
    assert len(sender.sent_messages) == 1
    assert "[NEW TENDER]" in sender.sent_messages[0].subject

    # Retry with bad recipient fixed: team@example.com must NOT receive a duplicate
    sender.fail_on_recipient = None
    sent_retry = send_instant_alert(
        db_session,
        tender=res.tender,
        source_name=src.name,
        recipients=recipients,
        sender=sender,
    )
    assert sent_retry == 1
    assert len(sender.sent_messages) == 2
    assert sender.sent_messages[1].to == "bad@example.com"

    logs = db_session.scalars(select(NotificationLog)).all()
    assert len(logs) == 2
    assert all(log.status == "SENT" for log in logs)


def test_send_daily_digest_includes_possible_matches_and_upcoming_high(db_session: Session) -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    src = Source(code="etenders", name="CPPP", base_url="https://etenders.gov.in", target_organisations=[])
    db_session.add(src)
    db_session.flush()

    r1 = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-POSS",
            title="Construction of ROB",
            official_url="https://etenders.gov.in/1",
            authority="Local PWD",
            raw_closing_date="28-Dec-2026 03:00 PM",
        ),
        now=now - timedelta(hours=2),
    )
    r1.tender.match_outcome = MatchOutcome.POSSIBLE_MATCH.value

    r2 = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-URGENT",
            title="NHAI Expressway Package",
            official_url="https://etenders.gov.in/2",
            authority="NHAI",
            raw_closing_date="22-Dec-2026 03:00 PM",
        ),
        now=now - timedelta(days=2),
    )
    r2.tender.match_outcome = MatchOutcome.HIGH_MATCH.value
    db_session.flush()

    sender = InMemoryEmailSender()
    sent = send_daily_digest(db_session, recipients=["lead@example.com"], sender=sender, now=now)
    assert sent == 1
    assert "1 Possible, 1 Upcoming Deadlines" in sender.sent_messages[0].subject

    # Calling again the same IST day sends 0 duplicates
    assert send_daily_digest(db_session, recipients=["lead@example.com"], sender=sender, now=now) == 0


def test_rotating_smtp_sender_fails_over_to_backup_account() -> None:
    from app.notifications.mailer import EmailMessagePayload, RotatingSmtpEmailSender

    primary = InMemoryEmailSender(fail_on_recipient="bids@example.com")
    backup = InMemoryEmailSender()
    rotating = RotatingSmtpEmailSender([primary, backup])

    msg = EmailMessagePayload(
        to="bids@example.com",
        subject="[NEW TENDER] Test",
        text_body="body",
        html_body="<p>body</p>",
    )
    rotating.send(msg)
    assert len(primary.sent_messages) == 0
    assert len(backup.sent_messages) == 1

    # Subsequent sends stick to the working backup sender first
    msg2 = EmailMessagePayload(
        to="other@example.com",
        subject="[NEW TENDER] Test 2",
        text_body="body",
        html_body="<p>body</p>",
    )
    rotating.send(msg2)
    assert len(primary.sent_messages) == 0
    assert len(backup.sent_messages) == 2
