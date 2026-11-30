from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.db.models import Source, TenderFeedback
from app.ingestion.dedup import IncomingTender, upsert_tender
from app.notifications.mailer import InMemoryEmailSender
from app.notifications.service import send_deadline_reminders
from app.rules.engine import MatchOutcome


def test_deadline_reminders_7_3_1_days_and_feedback_filtering(db_session: Session) -> None:
    # 18 Dec 2026 09:00 IST == 18 Dec 2026 03:30 UTC
    now = datetime(2026, 12, 18, 3, 30, tzinfo=UTC)
    src = Source(code="etenders", name="CPPP", base_url="https://etenders.gov.in", target_organisations=[])
    db_session.add(src)
    db_session.flush()

    # High match closing in 7 days (25 Dec) -> SHOULD remind
    t7 = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-7D",
            title="NHAI 4-Laning Highway",
            official_url="https://etenders.gov.in/7",
            authority="NHAI",
            raw_closing_date="25-Dec-2026 03:00 PM",
        ),
        now=now,
    ).tender
    t7.match_outcome = MatchOutcome.HIGH_MATCH.value

    # Possible match closing in 3 days (21 Dec) marked RELEVANT -> SHOULD remind
    t3 = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-3D",
            title="State Bridge Construction",
            official_url="https://etenders.gov.in/3",
            authority="PWD",
            raw_closing_date="21-Dec-2026 03:00 PM",
        ),
        now=now,
    ).tender
    t3.match_outcome = MatchOutcome.POSSIBLE_MATCH.value
    db_session.add(TenderFeedback(tender_id=t3.id, verdict="RELEVANT"))

    # High match closing in 1 day (19 Dec) marked NOT_RELEVANT -> MUST NOT remind
    t1_rejected = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-1D-REJ",
            title="NHAI User Fee",
            official_url="https://etenders.gov.in/1",
            authority="NHAI",
            raw_closing_date="19-Dec-2026 03:00 PM",
        ),
        now=now,
    ).tender
    t1_rejected.match_outcome = MatchOutcome.HIGH_MATCH.value
    db_session.add(TenderFeedback(tender_id=t1_rejected.id, verdict="NOT_RELEVANT"))

    # High match closing in 5 days (23 Dec) -> NOT a 7/3/1 milestone today
    t5 = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-5D",
            title="NHAI Bypass",
            official_url="https://etenders.gov.in/5",
            authority="NHAI",
            raw_closing_date="23-Dec-2026 03:00 PM",
        ),
        now=now,
    ).tender
    t5.match_outcome = MatchOutcome.HIGH_MATCH.value
    db_session.flush()

    sender = InMemoryEmailSender()
    sent = send_deadline_reminders(db_session, recipients=["bids@example.com"], sender=sender, now=now)
    assert sent == 2
    subjects = [m.subject for m in sender.sent_messages]
    assert any("[DEADLINE REMINDER - 7 DAYS]" in s for s in subjects)
    assert any("[DEADLINE REMINDER - 3 DAYS]" in s for s in subjects)

    # Re-running same day sends 0 duplicates
    assert send_deadline_reminders(db_session, recipients=["bids@example.com"], sender=sender, now=now) == 0
