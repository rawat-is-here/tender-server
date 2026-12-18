import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import NotificationLog, Source, Tender, TenderFeedback, utc_now
from app.ingestion.normalize import ensure_utc
from app.notifications.mailer import EmailMessagePayload, EmailSender
from app.notifications.templates import (
    render_daily_digest,
    render_deadline_reminder,
    render_filtered_alert_email,
    render_instant_alert,
    render_source_error,
)
from app.rules.engine import MatchOutcome

IST = ZoneInfo("Asia/Kolkata")


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_recipients(raw: str | list[str]) -> list[str]:
    """Split a comma-separated recipient string or list into unique, clean email addresses."""
    if isinstance(raw, list):
        items = raw
    else:
        items = raw.split(",")
    seen: set[str] = set()
    result: list[str] = []
    for addr in items:
        cleaned = addr.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            result.append(cleaned)
    return result


def validate_recipients(raw: str) -> tuple[list[str], str]:
    """Parse and validate comma-separated email addresses, returning (emails, error_message)."""
    parsed = parse_recipients(raw)
    invalid = [addr for addr in parsed if not _EMAIL_RE.match(addr)]
    if invalid:
        return [], f"Invalid recipient email address: {', '.join(invalid)}. Separate multiple emails with commas."
    return parsed, ""


def _already_sent(db: Session, idempotency_key: str) -> bool:
    existing = db.scalar(
        select(NotificationLog).where(NotificationLog.idempotency_key == idempotency_key)
    )
    return existing is not None and existing.status == "SENT"


def _dispatch_with_log(
    db: Session,
    *,
    tender_id: int | None,
    alert_type: str,
    recipient: str,
    idempotency_key: str,
    payload: EmailMessagePayload,
    sender: EmailSender,
    now: datetime,
) -> bool:
    if _already_sent(db, idempotency_key):
        return False

    log = db.scalar(
        select(NotificationLog).where(NotificationLog.idempotency_key == idempotency_key)
    )
    if log is None:
        log = NotificationLog(
            tender_id=tender_id,
            alert_type=alert_type,
            recipient=recipient,
            idempotency_key=idempotency_key,
            status="PENDING",
        )
        db.add(log)
        db.flush()

    try:
        sender.send(payload)
        log.status = "SENT"
        log.sent_at = now
        log.error_message = None
        db.flush()
        return True
    except Exception as exc:
        log.status = "FAILED"
        log.error_message = str(exc)[:1000]
        db.flush()
        return False


def send_instant_alert(
    db: Session,
    *,
    tender: Tender,
    source_name: str,
    recipients: list[str],
    sender: EmailSender,
    is_updated: bool = False,
    changed_fields: list[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Send an instant email alert for a HIGH_MATCH or UPDATED tender with idempotency."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    alert_type = "UPDATED" if is_updated else "NEW_HIGH"
    rendered = render_instant_alert(
        tender,
        source_name,
        is_updated=is_updated,
        changed_fields=changed_fields,
    )

    sent_count = 0
    for recipient in recipients:
        idem_key = f"{alert_type}:{tender.id}:{tender.content_hash}:{recipient.lower()}"
        ok = _dispatch_with_log(
            db,
            tender_id=tender.id,
            alert_type=alert_type,
            recipient=recipient,
            idempotency_key=idem_key,
            payload=EmailMessagePayload(
                to=recipient,
                subject=rendered.subject,
                text_body=rendered.text_body,
                html_body=rendered.html_body,
            ),
            sender=sender,
            now=current_time,
        )
        if ok:
            sent_count += 1
    return sent_count


def send_deadline_reminders(
    db: Session,
    *,
    recipients: list[str],
    sender: EmailSender,
    reminder_days: tuple[int, ...] = (7, 3, 1),
    now: datetime | None = None,
) -> int:
    """Send 7/3/1-day reminders for open HIGH_MATCH or RELEVANT-marked tenders."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    today_ist = current_time.astimezone(IST).date()

    rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
        )
    ).all()

    sent_count = 0
    for tender, source_name in rows:
        latest_fb = db.scalar(
            select(TenderFeedback)
            .where(TenderFeedback.tender_id == tender.id)
            .order_by(TenderFeedback.id.desc())
            .limit(1)
        )
        verdict = latest_fb.verdict if latest_fb is not None else None
        if verdict == "NOT_RELEVANT":
            continue
        if tender.match_outcome != MatchOutcome.HIGH_MATCH.value and verdict != "RELEVANT":
            continue

        closing_utc = ensure_utc(tender.closing_date)
        assert closing_utc is not None
        closing_ist_date = closing_utc.astimezone(IST).date()
        days_left = (closing_ist_date - today_ist).days
        if days_left not in reminder_days:
            continue

        rendered = render_deadline_reminder(tender, source_name, days_left)
        closing_stamp = closing_utc.strftime("%Y%m%dT%H%M")
        for recipient in recipients:
            idem_key = (
                f"DEADLINE_REMINDER:{tender.id}:{days_left}d:{closing_stamp}:{recipient.lower()}"
            )
            ok = _dispatch_with_log(
                db,
                tender_id=tender.id,
                alert_type="DEADLINE_REMINDER",
                recipient=recipient,
                idempotency_key=idem_key,
                payload=EmailMessagePayload(
                    to=recipient,
                    subject=rendered.subject,
                    text_body=rendered.text_body,
                    html_body=rendered.html_body,
                ),
                sender=sender,
                now=current_time,
            )
            if ok:
                sent_count += 1
    return sent_count


def send_source_error_alert(
    db: Session,
    *,
    source: Source,
    error_message: str,
    admin_recipients: list[str],
    sender: EmailSender,
    failure_threshold: int = 3,
    now: datetime | None = None,
) -> int:
    """Alert admins once per IST day when a portal reaches the failure threshold."""
    if not admin_recipients or source.consecutive_failures < failure_threshold:
        return 0

    current_time = ensure_utc(now) or utc_now()
    date_key = current_time.astimezone(IST).strftime("%Y-%m-%d")
    rendered = render_source_error(source, error_message)

    sent_count = 0
    for recipient in admin_recipients:
        idem_key = f"SOURCE_ERROR:{source.code}:{date_key}:{recipient.lower()}"
        ok = _dispatch_with_log(
            db,
            tender_id=None,
            alert_type="SOURCE_ERROR",
            recipient=recipient,
            idempotency_key=idem_key,
            payload=EmailMessagePayload(
                to=recipient,
                subject=rendered.subject,
                text_body=rendered.text_body,
                html_body=rendered.html_body,
            ),
            sender=sender,
            now=current_time,
        )
        if ok:
            sent_count += 1
    return sent_count


def send_deadline_reminders(
    db: Session,
    *,
    recipients: list[str],
    sender: EmailSender,
    reminder_days: tuple[int, ...] = (7, 3, 1),
    now: datetime | None = None,
) -> int:
    """Send 7/3/1-day reminders for open HIGH_MATCH or RELEVANT-marked tenders."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    today_ist = current_time.astimezone(IST).date()

    rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
        )
    ).all()

    sent_count = 0
    for tender, source_name in rows:
        latest_fb = db.scalar(
            select(TenderFeedback)
            .where(TenderFeedback.tender_id == tender.id)
            .order_by(TenderFeedback.id.desc())
            .limit(1)
        )
        verdict = latest_fb.verdict if latest_fb is not None else None
        if verdict == "NOT_RELEVANT":
            continue
        if tender.match_outcome != MatchOutcome.HIGH_MATCH.value and verdict != "RELEVANT":
            continue

        closing_utc = ensure_utc(tender.closing_date)
        assert closing_utc is not None
        closing_ist_date = closing_utc.astimezone(IST).date()
        days_left = (closing_ist_date - today_ist).days
        if days_left not in reminder_days:
            continue

        rendered = render_deadline_reminder(tender, source_name, days_left)
        closing_stamp = closing_utc.strftime("%Y%m%dT%H%M")
        for recipient in recipients:
            idem_key = (
                f"DEADLINE_REMINDER:{tender.id}:{days_left}d:{closing_stamp}:{recipient.lower()}"
            )
            ok = _dispatch_with_log(
                db,
                tender_id=tender.id,
                alert_type="DEADLINE_REMINDER",
                recipient=recipient,
                idempotency_key=idem_key,
                payload=EmailMessagePayload(
                    to=recipient,
                    subject=rendered.subject,
                    text_body=rendered.text_body,
                    html_body=rendered.html_body,
                ),
                sender=sender,
                now=current_time,
            )
            if ok:
                sent_count += 1
    return sent_count


def send_daily_digest(
    db: Session,
    *,
    recipients: list[str],
    sender: EmailSender,
    now: datetime | None = None,
) -> int:
    """Send a once-daily digest of recent POSSIBLE_MATCH tenders and upcoming deadlines."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    since_24h = current_time - timedelta(hours=24)
    in_7_days = current_time + timedelta(days=7)

    possible_rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.match_outcome == MatchOutcome.POSSIBLE_MATCH.value,
            Tender.first_seen_at >= since_24h,
        )
        .order_by(Tender.closing_date.asc().nulls_last())
    ).all()

    upcoming_rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.match_outcome == MatchOutcome.HIGH_MATCH.value,
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
            Tender.closing_date <= in_7_days,
        )
        .order_by(Tender.closing_date.asc())
    ).all()

    if not possible_rows and not upcoming_rows:
        return 0

    ist_now = current_time.astimezone(IST)
    date_key = ist_now.strftime("%Y-%m-%d")
    date_label = ist_now.strftime("%d %b %Y")
    rendered = render_daily_digest(
        date_label,
        possible_matches=[(t, s) for t, s in possible_rows],
        upcoming_deadlines=[(t, s) for t, s in upcoming_rows],
    )

    sent_count = 0
    for recipient in recipients:
        idem_key = f"DAILY_DIGEST:{date_key}:{recipient.lower()}"
        ok = _dispatch_with_log(
            db,
            tender_id=None,
            alert_type="DAILY_DIGEST",
            recipient=recipient,
            idempotency_key=idem_key,
            payload=EmailMessagePayload(
                to=recipient,
                subject=rendered.subject,
                text_body=rendered.text_body,
                html_body=rendered.html_body,
            ),
            sender=sender,
            now=current_time,
        )
        if ok:
            sent_count += 1
    return sent_count


def send_deadline_reminders(
    db: Session,
    *,
    recipients: list[str],
    sender: EmailSender,
    reminder_days: tuple[int, ...] = (7, 3, 1),
    now: datetime | None = None,
) -> int:
    """Send 7/3/1-day reminders for open HIGH_MATCH or RELEVANT-marked tenders."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    today_ist = current_time.astimezone(IST).date()

    rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
        )
    ).all()

    sent_count = 0
    for tender, source_name in rows:
        latest_fb = db.scalar(
            select(TenderFeedback)
            .where(TenderFeedback.tender_id == tender.id)
            .order_by(TenderFeedback.id.desc())
            .limit(1)
        )
        verdict = latest_fb.verdict if latest_fb is not None else None
        if verdict == "NOT_RELEVANT":
            continue
        if tender.match_outcome != MatchOutcome.HIGH_MATCH.value and verdict != "RELEVANT":
            continue

        closing_utc = ensure_utc(tender.closing_date)
        assert closing_utc is not None
        closing_ist_date = closing_utc.astimezone(IST).date()
        days_left = (closing_ist_date - today_ist).days
        if days_left not in reminder_days:
            continue

        rendered = render_deadline_reminder(tender, source_name, days_left)
        closing_stamp = closing_utc.strftime("%Y%m%dT%H%M")
        for recipient in recipients:
            idem_key = (
                f"DEADLINE_REMINDER:{tender.id}:{days_left}d:{closing_stamp}:{recipient.lower()}"
            )
            ok = _dispatch_with_log(
                db,
                tender_id=tender.id,
                alert_type="DEADLINE_REMINDER",
                recipient=recipient,
                idempotency_key=idem_key,
                payload=EmailMessagePayload(
                    to=recipient,
                    subject=rendered.subject,
                    text_body=rendered.text_body,
                    html_body=rendered.html_body,
                ),
                sender=sender,
                now=current_time,
            )
            if ok:
                sent_count += 1
    return sent_count


def send_source_error_alert(
    db: Session,
    *,
    source: Source,
    error_message: str,
    admin_recipients: list[str],
    sender: EmailSender,
    failure_threshold: int = 3,
    now: datetime | None = None,
) -> int:
    """Alert admins once per IST day when a portal reaches the failure threshold."""
    if not admin_recipients or source.consecutive_failures < failure_threshold:
        return 0

    current_time = ensure_utc(now) or utc_now()
    date_key = current_time.astimezone(IST).strftime("%Y-%m-%d")
    rendered = render_source_error(source, error_message)

    sent_count = 0
    for recipient in admin_recipients:
        idem_key = f"SOURCE_ERROR:{source.code}:{date_key}:{recipient.lower()}"
        ok = _dispatch_with_log(
            db,
            tender_id=None,
            alert_type="SOURCE_ERROR",
            recipient=recipient,
            idempotency_key=idem_key,
            payload=EmailMessagePayload(
                to=recipient,
                subject=rendered.subject,
                text_body=rendered.text_body,
                html_body=rendered.html_body,
            ),
            sender=sender,
            now=current_time,
        )
        if ok:
            sent_count += 1
    return sent_count


def send_deadline_reminders(
    db: Session,
    *,
    recipients: list[str],
    sender: EmailSender,
    reminder_days: tuple[int, ...] = (7, 3, 1),
    now: datetime | None = None,
) -> int:
    """Send 7/3/1-day reminders for open HIGH_MATCH or RELEVANT-marked tenders."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    today_ist = current_time.astimezone(IST).date()

    rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
        )
    ).all()

    sent_count = 0
    for tender, source_name in rows:
        latest_fb = db.scalar(
            select(TenderFeedback)
            .where(TenderFeedback.tender_id == tender.id)
            .order_by(TenderFeedback.id.desc())
            .limit(1)
        )
        verdict = latest_fb.verdict if latest_fb is not None else None
        if verdict == "NOT_RELEVANT":
            continue
        if tender.match_outcome != MatchOutcome.HIGH_MATCH.value and verdict != "RELEVANT":
            continue

        closing_utc = ensure_utc(tender.closing_date)
        assert closing_utc is not None
        closing_ist_date = closing_utc.astimezone(IST).date()
        days_left = (closing_ist_date - today_ist).days
        if days_left not in reminder_days:
            continue

        rendered = render_deadline_reminder(tender, source_name, days_left)
        closing_stamp = closing_utc.strftime("%Y%m%dT%H%M")
        for recipient in recipients:
            idem_key = (
                f"DEADLINE_REMINDER:{tender.id}:{days_left}d:{closing_stamp}:{recipient.lower()}"
            )
            ok = _dispatch_with_log(
                db,
                tender_id=tender.id,
                alert_type="DEADLINE_REMINDER",
                recipient=recipient,
                idempotency_key=idem_key,
                payload=EmailMessagePayload(
                    to=recipient,
                    subject=rendered.subject,
                    text_body=rendered.text_body,
                    html_body=rendered.html_body,
                ),
                sender=sender,
                now=current_time,
            )
            if ok:
                sent_count += 1
    return sent_count


def send_filtered_alert_email(
    db: Session,
    *,
    tenders: list[tuple[Tender, str]],
    recipients: list[str],
    sender: EmailSender,
    now: datetime | None = None,
) -> int:
    """Send an immediate alert email containing tenders matching Set Alert filters."""
    if not recipients or not tenders:
        return 0

    current_time = ensure_utc(now) or utc_now()
    ist_now = current_time.astimezone(IST)
    date_label = ist_now.strftime("%d %b %Y, %I:%M %p IST")
    rendered = render_filtered_alert_email(date_label, tenders)
    stamp = current_time.strftime("%Y%m%dT%H%M%S%f")

    sent_count = 0
    for recipient in recipients:
        idem_key = f"MANUAL_ALERT:{stamp}:{recipient.lower()}"
        ok = _dispatch_with_log(
            db,
            tender_id=None,
            alert_type="MANUAL_ALERT",
            recipient=recipient,
            idempotency_key=idem_key,
            payload=EmailMessagePayload(
                to=recipient,
                subject=rendered.subject,
                text_body=rendered.text_body,
                html_body=rendered.html_body,
            ),
            sender=sender,
            now=current_time,
        )
        if ok:
            sent_count += 1
    return sent_count
