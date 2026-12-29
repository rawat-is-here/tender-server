import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors.base import BaseConnector
from app.connectors.registry import build_connector_for_source
from app.db.models import Source, SourceRun, utc_now
from app.db.session import SessionLocal
from app.ingestion.pipeline import PipelineSummary, run_source_poll
from app.notifications.mailer import EmailSender, SmtpEmailSender
from app.notifications.service import parse_recipients, retry_failed_notifications
from app.notifications.whatsapp import (
    MetaCloudWhatsAppSender,
    WhatsAppSender,
    parse_whatsapp_recipients,
)
from app.rules.engine import expire_closed_tenders

logger = logging.getLogger(__name__)


def build_smtp_sender() -> SmtpEmailSender:
    """Construct the production SMTP sender from application settings."""
    return SmtpEmailSender(
        host=settings.smtp_host,
        port=settings.smtp_port,
        use_tls=settings.smtp_use_tls,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender_address=settings.email_from,
    )


def build_whatsapp_sender() -> WhatsAppSender | None:
    """Construct the WhatsApp Cloud API sender if enabled and configured."""
    if not settings.whatsapp_enabled:
        return None
    if not settings.whatsapp_phone_number_id or not settings.whatsapp_access_token:
        return None
    return MetaCloudWhatsAppSender(
        api_url=settings.whatsapp_api_url,
        phone_number_id=settings.whatsapp_phone_number_id,
        access_token=settings.whatsapp_access_token,
        template_name=settings.whatsapp_template_name,
    )


def recover_stale_runs(db: Session, *, now: datetime | None = None) -> int:
    """Mark leftover RUNNING SourceRun rows from an interrupted crash/restart as INTERRUPTED."""
    finished_at = now or utc_now()
    stale = db.scalars(select(SourceRun).where(SourceRun.status == "RUNNING")).all()
    for run in stale:
        run.status = "INTERRUPTED"
        run.finished_at = finished_at
        run.error_category = "INTERRUPTED"
        run.error_message = "Process restarted while polling run was in progress."
    if stale:
        db.commit()
    return len(stale)


def run_all_sources_once(
    db: Session,
    *,
    email_sender: EmailSender,
    recipients: list[str],
    admin_recipients: list[str] | None = None,
    whatsapp_sender: WhatsAppSender | None = None,
    whatsapp_recipients: list[str] | None = None,
    max_pages_per_org: int = 3,
    connector_factory: Callable[[Source], BaseConnector] | None = None,
    now: datetime | None = None,
) -> list[PipelineSummary]:
    """Run all enabled portals once, isolating failures per portal."""
    sources = db.scalars(
        select(Source).where(Source.enabled.is_(True)).order_by(Source.id.asc())
    ).all()
    summaries: list[PipelineSummary] = []

    for source in sources:
        try:
            connector = (
                connector_factory(source)
                if connector_factory is not None
                else build_connector_for_source(source, max_pages_per_org=max_pages_per_org)
            )
            summary = run_source_poll(
                db,
                source=source,
                connector=connector,
                email_sender=email_sender,
                recipients=recipients,
                admin_recipients=admin_recipients,
                whatsapp_sender=whatsapp_sender,
                whatsapp_recipients=whatsapp_recipients,
                now=now,
            )
            summaries.append(summary)
        except Exception as exc:
            logger.exception("Unexpected error polling source %s", source.code)
            summaries.append(
                PipelineSummary(
                    source_code=source.code,
                    status="FAILED",
                    error_category="UNKNOWN",
                    error_message=str(exc)[:1000],
                )
            )
    return summaries


def poll_single_source_job(source_code: str) -> PipelineSummary | None:
    """Scheduled job entry point for polling a single enabled portal."""
    recipients = parse_recipients(settings.email_recipients)
    admin_recipients = parse_recipients(settings.admin_alert_emails)
    sender = build_smtp_sender()
    wa_sender = build_whatsapp_sender()
    wa_recipients = parse_whatsapp_recipients(settings.whatsapp_recipients) if wa_sender else []

    try:
        with SessionLocal() as db:
            source = db.scalar(select(Source).where(Source.code == source_code))
            if source is None or not source.enabled:
                return None
            connector = build_connector_for_source(
                source,
                max_pages_per_org=settings.max_pages_per_org,
            )
            summary = run_source_poll(
                db,
                source=source,
                connector=connector,
                email_sender=sender,
                recipients=recipients,
                admin_recipients=admin_recipients,
                whatsapp_sender=wa_sender,
                whatsapp_recipients=wa_recipients,
            )
            retry_failed_notifications(
                db,
                email_sender=sender,
                whatsapp_sender=wa_sender,
                limit=10,
            )
            if expire_closed_tenders(db) > 0:
                db.commit()
            return summary
    except Exception:
        logger.exception("Scheduled poll job crashed for source %s", source_code)
        return None


def daily_digest_job() -> int:
    """Deadline reminders (7/3/1-day) and daily digest are disabled; only new/updated alerts send."""
    return 0


def build_scheduler(db: Session) -> BackgroundScheduler:
    """Create and configure APScheduler jobs for all enabled sources and the daily digest."""
    tz = ZoneInfo(settings.timezone)
    scheduler = BackgroundScheduler(timezone=tz)

    sources = db.scalars(
        select(Source).where(Source.enabled.is_(True)).order_by(Source.id.asc())
    ).all()
    boot_now = datetime.now(tz)
    for idx, source in enumerate(sources):
        scheduler.add_job(
            poll_single_source_job,
            trigger=IntervalTrigger(minutes=source.poll_interval_mins, jitter=30, timezone=tz),
            next_run_time=boot_now + timedelta(seconds=5 + idx * 2),
            args=[source.code],
            id=f"poll_{source.code}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )

    scheduler.add_job(
        daily_digest_job,
        trigger=CronTrigger(
            hour=settings.daily_digest_hour,
            minute=settings.daily_digest_minute,
            timezone=tz,
        ),
        id="daily_digest",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    return scheduler
