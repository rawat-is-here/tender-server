import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import NotificationLog, Source, Tender, TenderFeedback, utc_now
from app.ingestion.normalize import ensure_utc, redact_secrets
from app.notifications.mailer import EmailMessagePayload, EmailSender
from app.notifications.templates import (
    render_daily_digest,
    render_deadline_reminder,
    render_filtered_alert_email,
    render_instant_alert,
    render_source_error,
)
from app.notifications.whatsapp import (
    WhatsAppMessagePayload,
    WhatsAppSender,
    render_whatsapp_alert,
    validate_whatsapp_recipient,
)
from app.rules.engine import MatchOutcome

IST = ZoneInfo("Asia/Kolkata")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_recipients(raw: str | list[str]) -> list[str]:
    """Split a comma-separated recipient string or list into unique, clean email addresses."""
    items = raw if isinstance(raw, list) else raw.split(",")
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
        return [], (
            f"Invalid recipient email address: {', '.join(invalid)}. "
            "Separate multiple emails with commas."
        )
    return parsed, ""


def _acquire_notification_log(
    db: Session,
    *,
    tender_id: int | None,
    channel: str,
    alert_type: str,
    recipient: str,
    idempotency_key: str,
    now: datetime,
    user_id: int | None = None,
) -> NotificationLog | None:
    """Create or retrieve a non-SENT NotificationLog safely under concurrency.

    Returns None if this idempotency_key was already SENT (or is currently in-flight PENDING
    created within the last 2 minutes by a concurrent worker).
    """
    existing = db.scalar(
        select(NotificationLog).where(NotificationLog.idempotency_key == idempotency_key)
    )
    if existing is not None:
        if existing.status == "SENT":
            return None
        return existing

    log = NotificationLog(
        user_id=user_id,
        tender_id=tender_id,
        channel=channel,
        alert_type=alert_type,
        recipient=recipient,
        idempotency_key=idempotency_key,
        status="PENDING",
        created_at=now,
    )
    try:
        with db.begin_nested():
            db.add(log)
            db.flush()
        return log
    except IntegrityError:
        existing = db.scalar(
            select(NotificationLog).where(NotificationLog.idempotency_key == idempotency_key)
        )
        if existing is not None and existing.status == "SENT":
            return None
        return existing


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
    commit_per_log: bool = False,
    user_id: int | None = None,
) -> bool:
    log = _acquire_notification_log(
        db,
        tender_id=tender_id,
        channel="EMAIL",
        alert_type=alert_type,
        recipient=recipient,
        idempotency_key=idempotency_key,
        now=now,
        user_id=user_id,
    )
    if log is None:
        return False

    if not _EMAIL_RE.match(recipient.strip()):
        log.status = "FAILED"
        log.retry_count += 1
        log.error_message = f"Invalid email recipient: {recipient}"
        db.flush()
        if commit_per_log:
            db.commit()
        return False

    # Release any read/write lock state before network I/O when caller allows per-log commits
    if commit_per_log:
        db.commit()

    try:
        sender.send(payload)
        log.status = "SENT"
        log.sent_at = now
        log.error_message = None
        db.flush()
        if commit_per_log:
            db.commit()
        return True
    except Exception as exc:
        log.status = "FAILED"
        log.retry_count += 1
        log.error_message = redact_secrets(str(exc))[:1000]
        db.flush()
        if commit_per_log:
            db.commit()
        return False


def _dispatch_whatsapp_with_log(
    db: Session,
    *,
    tender_id: int | None,
    alert_type: str,
    recipient: str,
    idempotency_key: str,
    payload: WhatsAppMessagePayload,
    sender: WhatsAppSender,
    now: datetime,
    commit_per_log: bool = False,
    user_id: int | None = None,
) -> bool:
    log = _acquire_notification_log(
        db,
        tender_id=tender_id,
        channel="WHATSAPP",
        alert_type=alert_type,
        recipient=recipient,
        idempotency_key=idempotency_key,
        now=now,
        user_id=user_id,
    )
    if log is None:
        return False

    if not validate_whatsapp_recipient(recipient):
        log.status = "FAILED"
        log.retry_count += 1
        log.error_message = f"Invalid WhatsApp recipient number: {recipient}"
        db.flush()
        if commit_per_log:
            db.commit()
        return False

    if commit_per_log:
        db.commit()

    try:
        provider_id = sender.send(payload)
        log.status = "SENT"
        log.sent_at = now
        log.provider_message_id = provider_id
        log.error_message = None
        db.flush()
        if commit_per_log:
            db.commit()
        return True
    except Exception as exc:
        log.status = "FAILED"
        log.retry_count += 1
        log.error_message = redact_secrets(str(exc))[:1000]
        db.flush()
        if commit_per_log:
            db.commit()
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
    commit_per_log: bool = False,
    user_id: int | None = None,
    unsubscribe_url: str | None = None,
) -> int:
    """Send an instant email alert for a matching or updated tender with idempotency."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    alert_type = "UPDATED" if is_updated else "NEW_VALID"
    rendered = render_instant_alert(
        tender,
        source_name,
        is_updated=is_updated,
        changed_fields=changed_fields,
        unsubscribe_url=unsubscribe_url,
    )

    sent_count = 0
    for recipient in recipients:
        scope = f"u{user_id}:" if user_id is not None else ""
        idem_key = f"{alert_type}:{tender.id}:{tender.content_hash}:{scope}{recipient.lower()}"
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
            commit_per_log=commit_per_log,
            user_id=user_id,
        )
        if ok:
            sent_count += 1
    return sent_count


def send_instant_whatsapp_alert(
    db: Session,
    *,
    tender: Tender,
    source_name: str,
    recipients: list[str],
    sender: WhatsAppSender,
    is_updated: bool = False,
    changed_fields: list[str] | None = None,
    now: datetime | None = None,
    commit_per_log: bool = False,
    user_id: int | None = None,
) -> int:
    """Send an instant WhatsApp alert independently of Email delivery status."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    alert_type = "UPDATED" if is_updated else "NEW_VALID"
    body_text = render_whatsapp_alert(
        tender,
        source_name,
        is_updated=is_updated,
        changed_fields=changed_fields,
    )

    sent_count = 0
    for phone in recipients:
        scope = f"u{user_id}:" if user_id is not None else ""
        idem_key = f"WHATSAPP:{alert_type}:{tender.id}:{tender.content_hash}:{scope}{phone}"
        ok = _dispatch_whatsapp_with_log(
            db,
            tender_id=tender.id,
            alert_type=alert_type,
            recipient=phone,
            idempotency_key=idem_key,
            payload=WhatsAppMessagePayload(to=phone, body_text=body_text),
            sender=sender,
            now=current_time,
            commit_per_log=commit_per_log,
            user_id=user_id,
        )
        if ok:
            sent_count += 1
    return sent_count


def retry_failed_notifications(
    db: Session,
    *,
    email_sender: EmailSender | None = None,
    whatsapp_sender: WhatsAppSender | None = None,
    max_retries: int = 3,
    lookback_hours: int = 24,
    limit: int = 25,
    now: datetime | None = None,
) -> int:
    """Retry recent transient FAILED tender alerts independently per channel."""
    current_time = ensure_utc(now) or utc_now()
    cutoff = current_time - timedelta(hours=lookback_hours)

    failed_logs = db.scalars(
        select(NotificationLog)
        .where(
            NotificationLog.status == "FAILED",
            NotificationLog.tender_id.is_not(None),
            NotificationLog.alert_type.in_(("NEW_VALID", "UPDATED")),
            NotificationLog.recipient != "(not configured)",
            NotificationLog.retry_count < max_retries,
            NotificationLog.created_at >= cutoff,
        )
        .order_by(NotificationLog.id.asc())
        .limit(limit)
    ).all()

    recovered = 0
    for log in failed_logs:
        if log.tender_id is None:
            continue
        tender = db.get(Tender, log.tender_id)
        if tender is None:
            continue
        source = db.get(Source, tender.source_id)
        source_name = source.name if source is not None else "Portal"
        is_updated = log.alert_type == "UPDATED"
        channel = (log.channel or "EMAIL").upper()

        if channel == "EMAIL" and email_sender is not None:
            rendered = render_instant_alert(tender, source_name, is_updated=is_updated)
            ok = _dispatch_with_log(
                db,
                tender_id=tender.id,
                alert_type=log.alert_type,
                recipient=log.recipient,
                idempotency_key=log.idempotency_key,
                payload=EmailMessagePayload(
                    to=log.recipient,
                    subject=rendered.subject,
                    text_body=rendered.text_body,
                    html_body=rendered.html_body,
                ),
                sender=email_sender,
                now=current_time,
                commit_per_log=True,
            )
            if ok:
                recovered += 1
        elif channel == "WHATSAPP" and whatsapp_sender is not None:
            body_text = render_whatsapp_alert(tender, source_name, is_updated=is_updated)
            ok = _dispatch_whatsapp_with_log(
                db,
                tender_id=tender.id,
                alert_type=log.alert_type,
                recipient=log.recipient,
                idempotency_key=log.idempotency_key,
                payload=WhatsAppMessagePayload(to=log.recipient, body_text=body_text),
                sender=whatsapp_sender,
                now=current_time,
                commit_per_log=True,
            )
            if ok:
                recovered += 1
    return recovered


def send_deadline_reminders(
    db: Session,
    *,
    recipients: list[str],
    sender: EmailSender,
    reminder_days: tuple[int, ...] = (7, 3, 1),
    now: datetime | None = None,
) -> int:
    """Send 7/3/1-day reminders for open VALID or RELEVANT-marked tenders."""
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
        if tender.match_outcome != MatchOutcome.VALID.value and verdict != "RELEVANT":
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
    commit_per_log: bool = False,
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
            commit_per_log=commit_per_log,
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
    """Send a once-daily digest of recent VALID tenders and upcoming deadlines."""
    if not recipients:
        return 0

    current_time = ensure_utc(now) or utc_now()
    since_24h = current_time - timedelta(hours=24)
    in_7_days = current_time + timedelta(days=7)

    recent_valid_rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.match_outcome == MatchOutcome.VALID.value,
            Tender.first_seen_at >= since_24h,
        )
        .order_by(Tender.closing_date.asc().nulls_last())
    ).all()

    upcoming_rows = db.execute(
        select(Tender, Source.name)
        .join(Source, Tender.source_id == Source.id)
        .where(
            Tender.match_outcome == MatchOutcome.VALID.value,
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
            Tender.closing_date <= in_7_days,
        )
        .order_by(Tender.closing_date.asc())
    ).all()

    if not recent_valid_rows and not upcoming_rows:
        return 0

    ist_now = current_time.astimezone(IST)
    date_key = ist_now.strftime("%Y-%m-%d")
    date_label = ist_now.strftime("%d %b %Y")
    rendered = render_daily_digest(
        date_label,
        valid_tenders=[(t, s) for t, s in recent_valid_rows],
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
