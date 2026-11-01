from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Source, Tender, utc_now
from app.ingestion.normalize import (
    clean_text,
    compute_content_hash,
    ensure_utc,
    parse_indian_datetime,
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


@dataclass(slots=True)
class UpsertResult:
    action: UpsertAction
    tender: Tender
    changed_fields: list[str] = field(default_factory=list)


def upsert_tender(
    db: Session,
    source: Source,
    item: IncomingTender,
    now: datetime | None = None,
) -> UpsertResult:
    """Insert a new tender or detect title/closing-date changes on an existing one."""
    current_time = ensure_utc(now) or utc_now()
    tender_id = clean_text(item.original_tender_id)
    title = clean_text(item.title)
    official_url = clean_text(item.official_url)

    if not tender_id:
        raise ValueError("original_tender_id must not be empty")
    if not title:
        raise ValueError("title must not be empty")
    if not official_url:
        raise ValueError("official_url must not be empty")

    authority = clean_text(item.authority) or None
    reference_no = clean_text(item.reference_no) or None
    work_item_id = clean_text(item.work_item_id) or None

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
            match_outcome="PENDING",
            first_seen_at=current_time,
            last_seen_at=current_time,
            last_updated_at=current_time,
        )
        db.add(tender)
        db.flush()
        return UpsertResult(action=UpsertAction.NEW, tender=tender)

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

    if new_hash == existing.content_hash:
        db.flush()
        return UpsertResult(action=UpsertAction.UNCHANGED, tender=existing)

    changed_fields: list[str] = []
    if clean_text(existing.title).lower() != title.lower():
        changed_fields.append("title")
        existing.title = title

    old_closing = ensure_utc(existing.closing_date)
    if old_closing != closing_dt:
        changed_fields.append("closing_date")
        existing.previous_closing_date = old_closing
        existing.closing_date = closing_dt
        existing.raw_closing_date = clean_text(item.raw_closing_date) or None

    if opening_dt:
        existing.opening_date = opening_dt
        existing.raw_opening_date = clean_text(item.raw_opening_date) or None
    if authority:
        existing.authority = authority
    if reference_no:
        existing.reference_no = reference_no
    if item.estimated_value is not None:
        existing.estimated_value = item.estimated_value
    existing.official_url = official_url
    existing.content_hash = new_hash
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
