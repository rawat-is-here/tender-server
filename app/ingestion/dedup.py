from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Source, Tender, TenderHistory, utc_now
from app.ingestion.normalize import (
    clean_text,
    compute_content_hash,
    ensure_utc,
    parse_indian_datetime,
    sanitize_http_url,
)


class UpsertAction(StrEnum):
    NEW = "NEW"
    UNCHANGED = "UNCHANGED"
    UPDATED = "UPDATED"


@dataclass(slots=True)
class IncomingTender:
    """Normalized connector output before persistence and deduplication."""

    original_tender_id: str
    title: str
    official_url: str
    reference_no: str | None = None
    authority: str | None = None
    raw_publish_date: str | None = None
    raw_closing_date: str | None = None
    raw_opening_date: str | None = None
    work_item_id: str | None = None
    estimated_value: float | None = None
    status: str = "ACTIVE"


@dataclass(slots=True)
class UpsertResult:
    action: UpsertAction
    tender: Tender
    changed_fields: list[str] = field(default_factory=list)


def _record_history(
    db: Session,
    *,
    tender: Tender,
    changed_at: datetime,
    change_type: str,
    field_name: str,
    old_value: str | None,
    new_value: str | None,
) -> None:
    db.add(
        TenderHistory(
            tender_id=tender.id,
            changed_at=changed_at,
            change_type=change_type,
            field_name=field_name,
            old_value=old_value,
            new_value=new_value,
        )
    )


def upsert_tender(
    db: Session,
    source: Source,
    item: IncomingTender,
    now: datetime | None = None,
) -> UpsertResult:
    """Insert a new tender or detect meaningful field/deadline/status changes while preserving history."""
    current_time = ensure_utc(now) or utc_now()
    tender_id = clean_text(item.original_tender_id)
    title = clean_text(item.title)
    official_url = sanitize_http_url(item.official_url)

    if not tender_id:
        raise ValueError("original_tender_id must not be empty")
    if not title:
        raise ValueError("title must not be empty")
    if not official_url:
        raise ValueError("official_url must be a valid http/https URL")

    authority = clean_text(item.authority) or None
    reference_no = clean_text(item.reference_no) or None
    work_item_id = clean_text(item.work_item_id) or None
    incoming_status = clean_text(item.status).upper() or "ACTIVE"

    publish_dt = parse_indian_datetime(item.raw_publish_date)
    closing_dt = parse_indian_datetime(item.raw_closing_date)
    opening_dt = parse_indian_datetime(item.raw_opening_date)
    new_hash = compute_content_hash(title, closing_dt)

    existing = db.scalar(
        select(Tender).where(
            Tender.source_id == source.id,
            Tender.original_tender_id == tender_id,
        )
    )

    if existing is None:
        tender = Tender(
            source_id=source.id,
            original_tender_id=tender_id,
            reference_no=reference_no,
            authority=authority,
            title=title,
            publish_date=publish_dt,
            closing_date=closing_dt,
            opening_date=opening_dt,
            raw_publish_date=clean_text(item.raw_publish_date) or None,
            raw_closing_date=clean_text(item.raw_closing_date) or None,
            raw_opening_date=clean_text(item.raw_opening_date) or None,
            official_url=official_url,
            work_item_id=work_item_id,
            estimated_value=item.estimated_value,
            content_hash=new_hash,
            status=incoming_status,
            match_outcome="PENDING",
            first_seen_at=current_time,
            last_seen_at=current_time,
            last_updated_at=current_time,
        )
        try:
            with db.begin_nested():
                db.add(tender)
                db.flush()
            return UpsertResult(action=UpsertAction.NEW, tender=tender)
        except IntegrityError:
            # Concurrent worker inserted the same (source_id, original_tender_id) first
            existing = db.scalar(
                select(Tender).where(
                    Tender.source_id == source.id,
                    Tender.original_tender_id == tender_id,
                )
            )
            if existing is None:
                raise

    existing.last_seen_at = current_time
    # Backfill auxiliary fields if previously missing without triggering a content update
    if authority and not existing.authority:
        existing.authority = authority
    if reference_no and not existing.reference_no:
        existing.reference_no = reference_no
    if work_item_id and not existing.work_item_id:
        existing.work_item_id = work_item_id
    if publish_dt and not existing.publish_date:
        existing.publish_date = publish_dt
        existing.raw_publish_date = clean_text(item.raw_publish_date) or None
    if opening_dt and not existing.opening_date:
        existing.opening_date = opening_dt
        existing.raw_opening_date = clean_text(item.raw_opening_date) or None
    if item.estimated_value is not None and existing.estimated_value is None:
        existing.estimated_value = item.estimated_value
    if closing_dt and not existing.closing_date:
        existing.closing_date = closing_dt
        existing.raw_closing_date = clean_text(item.raw_closing_date) or None
        existing.content_hash = compute_content_hash(existing.title, closing_dt)

    # Preserve existing closing_date if a transient glitchy scrape omits closing_date
    effective_closing = closing_dt if closing_dt is not None else ensure_utc(existing.closing_date)
    effective_hash = compute_content_hash(title, effective_closing)

    old_closing = ensure_utc(existing.closing_date)

    title_changed = clean_text(existing.title).lower() != title.lower()
    closing_changed = effective_closing != old_closing

    if effective_hash == existing.content_hash and not title_changed and not closing_changed:
        if official_url and existing.official_url != official_url:
            existing.official_url = official_url
        if opening_dt:
            existing.opening_date = opening_dt
            existing.raw_opening_date = clean_text(item.raw_opening_date) or None
        if item.estimated_value is not None:
            existing.estimated_value = item.estimated_value
        if incoming_status in ("CANCELLED", "REOPENED", "CLOSED", "ACTIVE"):
            existing.status = incoming_status
        db.flush()
        return UpsertResult(action=UpsertAction.UNCHANGED, tender=existing)

    changed_fields: list[str] = []
    if title_changed:
        _record_history(
            db,
            tender=existing,
            changed_at=current_time,
            change_type="TITLE_UPDATED",
            field_name="title",
            old_value=existing.title,
            new_value=title,
        )
        changed_fields.append("title")
        existing.title = title

    if closing_changed:
        if old_closing is None:
            c_type = "DEADLINE_SET"
        elif effective_closing is not None and effective_closing > old_closing:
            c_type = "DEADLINE_EXTENDED"
        else:
            c_type = "DEADLINE_REDUCED"
        _record_history(
            db,
            tender=existing,
            changed_at=current_time,
            change_type=c_type,
            field_name="closing_date",
            old_value=old_closing.isoformat() if old_closing else None,
            new_value=effective_closing.isoformat() if effective_closing else None,
        )
        changed_fields.append("closing_date")
        existing.previous_closing_date = old_closing
        existing.closing_date = effective_closing
        existing.raw_closing_date = clean_text(item.raw_closing_date) or existing.raw_closing_date

    if authority:
        existing.authority = authority
    if reference_no:
        existing.reference_no = reference_no
    if opening_dt:
        existing.opening_date = opening_dt
        existing.raw_opening_date = clean_text(item.raw_opening_date) or None
    if item.estimated_value is not None:
        existing.estimated_value = item.estimated_value
    if incoming_status in ("CANCELLED", "REOPENED", "CLOSED", "ACTIVE"):
        existing.status = incoming_status
    existing.official_url = official_url
    existing.content_hash = effective_hash
    existing.last_updated_at = current_time
    # Reset outcome so Smart Checks re-evaluate updated title or deadline
    existing.match_outcome = "PENDING"
    existing.match_reasons = None

    db.flush()
    return UpsertResult(
        action=UpsertAction.UPDATED,
        tender=existing,
        changed_fields=changed_fields,
    )
