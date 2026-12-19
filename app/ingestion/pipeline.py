from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.connectors.base import BaseConnector
from app.db.models import NotificationLog, Source, SourceRun, utc_now
from app.db.tender_filters import get_alert_config, matches_alert_criteria
from app.db.websites_catalog import WEBSITES_CATALOG
from app.ingestion.dedup import UpsertAction, upsert_tender
from app.ingestion.normalize import ensure_utc
from app.notifications.mailer import EmailSender
from app.notifications.service import parse_recipients, send_instant_alert, send_source_error_alert
from app.rules.engine import MatchOutcome, RuleSet, evaluate_and_save_tender, load_ruleset


@dataclass(slots=True)
class PipelineSummary:
    source_code: str
    status: str
    records_found: int = 0
    new_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    high_matches: int = 0
    possible_matches: int = 0
    ignored_count: int = 0
    emails_sent: int = 0
    error_message: str | None = None


def run_source_poll(
    db: Session,
    *,
    source: Source,
    connector: BaseConnector,
    email_sender: EmailSender,
    recipients: list[str],
    admin_recipients: list[str] | None = None,
    failure_threshold: int = 3,
    ruleset: RuleSet | None = None,
    now: datetime | None = None,
) -> PipelineSummary:
    """Fetch, deduplicate, evaluate, and alert for a single procurement source."""
    current_time = ensure_utc(now) or utc_now()
    summary = PipelineSummary(source_code=source.code, status="RUNNING")
    is_subsequent_poll = source.last_success_at is not None
    fresh_publish_cutoff = current_time - timedelta(hours=24)

    try:
        # Perform network fetch/parse BEFORE opening a SQLite write transaction.
        raw_payload = connector.fetch_listings()
        items = connector.parse_listings(raw_payload)
        run = SourceRun(source_id=source.id, started_at=current_time, status="RUNNING")
        db.add(run)
        db.flush()
        active_rules = ruleset or load_ruleset(db)
        alert_config = get_alert_config(db)
        alert_recipients = parse_recipients(alert_config.recipients) or recipients
        summary.records_found = len(items)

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
                if not is_stale_slide:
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
            # Instant email alerts cover all portals; older tenders sliding past the 150-row
            # cap on subsequent polls are saved to DB without inflating New counts or alerting.
            should_alert = (
                not is_stale_slide
                and alert_config.enabled
                and matches_alert_criteria(
                    upsert_res.tender,
                    source.code,
                    list(WEBSITES_CATALOG),
                    alert_config.filters,
                    now=current_time,
                )
            )
            if eval_res.outcome == MatchOutcome.HIGH_MATCH:
                summary.high_matches += 1
                if should_alert:
                    if alert_recipients:
                        summary.emails_sent += send_instant_alert(
                            db,
                            tender=upsert_res.tender,
                            source_name=source.name,
                            recipients=alert_recipients,
                            sender=email_sender,
                            is_updated=(upsert_res.action == UpsertAction.UPDATED),
                            changed_fields=upsert_res.changed_fields,
                            now=current_time,
                        )
                    elif is_subsequent_poll:
                        alert_type = "UPDATED" if upsert_res.action == UpsertAction.UPDATED else "NEW_HIGH"
                        idem_key = f"{alert_type}:{upsert_res.tender.id}:{upsert_res.tender.content_hash}:NO_RECIPIENT"
                        existing_missing = db.query(NotificationLog).filter_by(idempotency_key=idem_key).first()
                        if existing_missing is None:
                            db.add(
                                NotificationLog(
                                    tender_id=upsert_res.tender.id,
                                    alert_type=alert_type,
                                    recipient="(not configured)",
                                    idempotency_key=idem_key,
                                    status="FAILED",
                                    error_message="No recipient email configured on Set Alert and EMAIL_RECIPIENTS fallback is empty.",
                                    created_at=current_time,
                                )
                            )
                            db.flush()
            elif eval_res.outcome == MatchOutcome.POSSIBLE_MATCH:
                summary.possible_matches += 1
            else:
                summary.ignored_count += 1

        finished_time = utc_now() if now is None else current_time
        run.status = "SUCCESS"
        run.finished_at = finished_time
        run.records_found = summary.records_found
        run.new_count = summary.new_count
        run.updated_count = summary.updated_count

        source.last_success_at = finished_time
        source.last_error = None
        source.consecutive_failures = 0
        summary.status = "SUCCESS"
        db.commit()
        return summary

    except Exception as exc:
        db.rollback()
        err_text = str(exc)[:1000]
        failed_at = utc_now() if now is None else current_time
        failed_run = SourceRun(
            source_id=source.id,
            started_at=current_time,
            finished_at=failed_at,
            status="FAILED",
            error_message=err_text,
        )
        db.add(failed_run)

        managed_source = db.get(Source, source.id)
        if managed_source is not None:
            managed_source.consecutive_failures += 1
            managed_source.last_error = err_text
            db.flush()
            if admin_recipients:
                send_source_error_alert(
                    db,
                    source=managed_source,
                    error_message=err_text,
                    admin_recipients=admin_recipients,
                    sender=email_sender,
                    failure_threshold=failure_threshold,
                    now=failed_at,
                )
        db.commit()

        summary.status = "FAILED"
        summary.error_message = err_text
        return summary
