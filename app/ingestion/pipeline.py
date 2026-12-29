import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors.base import BaseConnector, ConnectorError
from app.db.models import NotificationLog, Source, SourceRun, Tender, User, utc_now
from app.db.tender_filters import TenderFilterCriteria, get_alert_config, matches_alert_criteria
from app.db.users import get_active_alert_users
from app.db.websites_catalog import WEBSITES_CATALOG
from app.ingestion.dedup import UpsertAction, upsert_tender
from app.ingestion.normalize import ensure_utc, redact_secrets
from app.notifications.mailer import EmailSender
from app.notifications.service import (
    parse_recipients,
    send_instant_alert,
    send_instant_whatsapp_alert,
    send_source_error_alert,
)
from app.notifications.whatsapp import WhatsAppSender, parse_whatsapp_recipients
from app.rules.engine import MatchOutcome, RuleSet, evaluate_and_save_tender, load_ruleset

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PipelineSummary:
    source_code: str
    status: str
    records_found: int = 0
    new_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    skipped_count: int = 0
    valid_tenders: int = 0
    expired_count: int = 0
    emails_sent: int = 0
    whatsapp_sent: int = 0
    error_category: str | None = None
    error_message: str | None = None


def _classify_exception(exc: Exception) -> str:
    if isinstance(exc, ConnectorError):
        return exc.category
    if isinstance(exc, httpx.HTTPStatusError):
        return "HTTP_ERROR"
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError, OSError)):
        return "NETWORK"
    if isinstance(exc, OperationalError):
        return "DB_ERROR"
    return "UNKNOWN"


def run_source_poll(
    db: Session,
    *,
    source: Source,
    connector: BaseConnector,
    email_sender: EmailSender,
    recipients: list[str],
    admin_recipients: list[str] | None = None,
    whatsapp_sender: WhatsAppSender | None = None,
    whatsapp_recipients: list[str] | None = None,
    failure_threshold: int = 3,
    ruleset: RuleSet | None = None,
    now: datetime | None = None,
) -> PipelineSummary:
    """Fetch, deduplicate, evaluate, persist, and alert for a single procurement source."""
    current_time = ensure_utc(now) or utc_now()
    summary = PipelineSummary(source_code=source.code, status="RUNNING")
    is_subsequent_poll = source.last_success_at is not None
    if is_subsequent_poll:
        last_ok = ensure_utc(source.last_success_at)
        assert last_ok is not None
        # Outage-recovery sliding window: never miss tenders published while monitor was down
        fresh_publish_cutoff = min(
            current_time - timedelta(hours=24),
            last_ok - timedelta(hours=2),
        )
    else:
        fresh_publish_cutoff = current_time - timedelta(hours=24)

    try:
        # Step 1: Perform all network fetch & parsing BEFORE opening a DB write transaction.
        raw_payload = connector.fetch_listings()
        items = connector.parse_listings(raw_payload)
        partial_errors = list(getattr(raw_payload, "partial_errors", []) or [])

        # Step 2: Persist SourceRun, Tenders, TenderHistory, and rule evaluations quickly,
        # then COMMIT before any slow SMTP/WhatsApp network I/O to avoid SQLite write lock timeouts.
        run = SourceRun(source_id=source.id, started_at=current_time, status="RUNNING")
        db.add(run)
        db.flush()

        active_rules = ruleset or load_ruleset(db)
        has_registered_users = db.scalar(select(User.id).limit(1)) is not None
        active_user_targets = get_active_alert_users(db) if has_registered_users else []
        user_target_specs = [
            (
                u.id,
                parse_recipients(pref.alert_recipients or u.email),
                TenderFilterCriteria.from_dict(pref.alert_filters_json),  # type: ignore[arg-type]
                pref.unsubscribe_token or "",
                parse_whatsapp_recipients(pref.whatsapp_recipients)
                if (pref.whatsapp_enabled and whatsapp_sender is not None)
                else [],
            )
            for u, pref in active_user_targets
        ]
        alert_config = get_alert_config(db)
        alert_recipients = parse_recipients(alert_config.recipients) or recipients
        wa_targets = (
            whatsapp_recipients
            if whatsapp_recipients is not None
            else (parse_whatsapp_recipients(settings.whatsapp_recipients) if settings.whatsapp_enabled else [])
        )
        summary.records_found = len(items)

        pending_alerts: list[
            tuple[Tender, bool, list[str], int | None, list[str], str | None, list[str]]
        ] = []
        base_url = settings.public_base_url.strip().rstrip("/")

        for item in items:
            upsert_res = upsert_tender(db, source, item, now=current_time)
            is_stale_slide = False
            if upsert_res.action == UpsertAction.NEW:
                pub_utc = ensure_utc(upsert_res.tender.publish_date)
                is_stale_slide = (
                    is_subsequent_poll
                    and pub_utc is not None
                    and pub_utc < fresh_publish_cutoff
                )
                if is_stale_slide:
                    summary.skipped_count += 1
                else:
                    summary.new_count += 1
            elif upsert_res.action == UpsertAction.UPDATED:
                summary.updated_count += 1
            else:
                summary.unchanged_count += 1
                continue

            eval_res = evaluate_and_save_tender(
                upsert_res.tender,
                active_rules,
                now=current_time,
            )

            if eval_res.outcome == MatchOutcome.VALID:
                summary.valid_tenders += 1
            else:
                summary.expired_count += 1

            # Instant alerts apply to valid new tenders or title/deadline updates matching Set Alert filters
            is_title_or_deadline_update = (
                upsert_res.action != UpsertAction.UPDATED
                or any(f in ("title", "closing_date") for f in upsert_res.changed_fields)
            )
            if is_stale_slide or not is_title_or_deadline_update or eval_res.outcome != MatchOutcome.VALID:
                continue

            if has_registered_users:
                for uid, u_recipients, u_criteria, unsub_tok, u_wa_targets in user_target_specs:
                    if not (u_recipients or u_wa_targets):
                        continue
                    if matches_alert_criteria(
                        upsert_res.tender,
                        source.code,
                        list(WEBSITES_CATALOG),
                        u_criteria,
                        now=current_time,
                    ):
                        unsub_url = (
                            f"{base_url}/alerts/unsubscribe?token={unsub_tok}"
                            if base_url and unsub_tok
                            else None
                        )
                        pending_alerts.append(
                            (
                                upsert_res.tender,
                                upsert_res.action == UpsertAction.UPDATED,
                                list(upsert_res.changed_fields),
                                uid,
                                u_recipients,
                                unsub_url,
                                u_wa_targets,
                            )
                        )
            elif alert_config.enabled and matches_alert_criteria(
                upsert_res.tender,
                source.code,
                list(WEBSITES_CATALOG),
                alert_config.filters,
                now=current_time,
            ):
                if alert_recipients or (whatsapp_sender is not None and wa_targets):
                    pending_alerts.append(
                        (
                            upsert_res.tender,
                            upsert_res.action == UpsertAction.UPDATED,
                            list(upsert_res.changed_fields),
                            None,
                            alert_recipients,
                            None,
                            wa_targets,
                        )
                    )
                elif is_subsequent_poll:
                    alert_type = "UPDATED" if upsert_res.action == UpsertAction.UPDATED else "NEW_VALID"
                    idem_key = f"{alert_type}:{upsert_res.tender.id}:{upsert_res.tender.content_hash}:NO_RECIPIENT"
                    existing_missing = db.query(NotificationLog).filter_by(idempotency_key=idem_key).first()
                    if existing_missing is None:
                        db.add(
                            NotificationLog(
                                tender_id=upsert_res.tender.id,
                                channel="EMAIL",
                                alert_type=alert_type,
                                recipient="(not configured)",
                                idempotency_key=idem_key,
                                status="FAILED",
                                error_message="No recipient email configured on Set Alert and EMAIL_RECIPIENTS fallback is empty.",
                                created_at=current_time,
                            )
                        )
                        db.flush()

        finished_time = utc_now() if now is None else current_time
        run.finished_at = finished_time
        run.records_found = summary.records_found
        run.new_count = summary.new_count
        run.updated_count = summary.updated_count
        run.skipped_count = summary.skipped_count

        if partial_errors:
            partial_msg = redact_secrets("; ".join(partial_errors))[:1000]
            run.status = "PARTIAL"
            run.error_category = "PARTIAL"
            run.error_message = partial_msg
            # Never advance the success watermark or reset failures on an incomplete/partial scan
            source.last_error = partial_msg
            summary.status = "PARTIAL"
            summary.error_category = "PARTIAL"
            summary.error_message = partial_msg
        else:
            run.status = "SUCCESS"
            source.last_success_at = finished_time
            source.last_error = None
            source.consecutive_failures = 0
            summary.status = "SUCCESS"

        db.commit()

        # Step 3: Dispatch Email & WhatsApp notifications independently outside the DB write lock.
        for tender, is_updated, changed_fields, target_uid, target_emails, unsub_url, target_wa in pending_alerts:
            if target_emails:
                summary.emails_sent += send_instant_alert(
                    db,
                    tender=tender,
                    source_name=source.name,
                    recipients=target_emails,
                    sender=email_sender,
                    is_updated=is_updated,
                    changed_fields=changed_fields,
                    now=current_time,
                    commit_per_log=True,
                    user_id=target_uid,
                    unsubscribe_url=unsub_url,
                )
            if whatsapp_sender is not None and target_wa:
                summary.whatsapp_sent += send_instant_whatsapp_alert(
                    db,
                    tender=tender,
                    source_name=source.name,
                    recipients=target_wa,
                    sender=whatsapp_sender,
                    is_updated=is_updated,
                    changed_fields=changed_fields,
                    now=current_time,
                    commit_per_log=True,
                    user_id=target_uid,
                )

        return summary

    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            logger.exception("Rollback failed after error polling source %s", source.code)

        category = _classify_exception(exc)
        err_text = redact_secrets(str(exc))[:1000]
        failed_at = utc_now() if now is None else current_time
        try:
            failed_run = SourceRun(
                source_id=source.id,
                started_at=current_time,
                finished_at=failed_at,
                status="FAILED",
                error_category=category,
                error_message=err_text,
            )
            db.add(failed_run)

            managed_source = db.get(Source, source.id)
            if managed_source is not None:
                managed_source.consecutive_failures += 1
                managed_source.last_error = err_text
            db.commit()

            if managed_source is not None and admin_recipients:
                send_source_error_alert(
                    db,
                    source=managed_source,
                    error_message=err_text,
                    admin_recipients=admin_recipients,
                    sender=email_sender,
                    failure_threshold=failure_threshold,
                    now=failed_at,
                    commit_per_log=True,
                )
        except Exception:
            logger.exception("Failed to record SourceRun failure for %s", source.code)
            try:
                db.rollback()
            except Exception:
                pass

        summary.status = "FAILED"
        summary.error_category = category
        summary.error_message = err_text
        return summary
