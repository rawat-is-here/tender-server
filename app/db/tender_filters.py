import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.config import settings
from app.db.models import AppSetting, Source, Tender, User, utc_now
from app.db.users import get_or_create_user_preference
from app.db.websites_catalog import (
    WebsiteEntry,
    build_website_sql_filter,
    get_website_by_slug,
    matches_website_entry,
)
from app.ingestion.normalize import ensure_utc, extract_amount_from_text
from app.rules.engine import _find_matches

IST = ZoneInfo("Asia/Kolkata")
ALERT_CONFIG_KEY = "alert_email_config"
FEED_FILTERS_KEY = "tenders_feed_filters"


def parse_source_filters(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse single, repeated, or comma-separated portal filter slugs/codes into a unique list."""
    if not raw:
        return []
    raw_items = [raw] if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def join_source_filters(raw: str | list[str] | tuple[str, ...] | None) -> str:
    """Normalize portal filter selections into a canonical comma-separated string."""
    return ",".join(parse_source_filters(raw))


def parse_table_dept_filters(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse single, repeated, or newline-delimited department selections without splitting on commas."""
    if not raw:
        return []
    raw_items = raw.splitlines() if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def join_table_dept_filters(raw: str | list[str] | tuple[str, ...] | None) -> str:
    """Normalize department filter selections into a newline-delimited string."""
    return "\n".join(parse_table_dept_filters(raw))


@dataclass(slots=True)
class TenderFilterCriteria:
    """Shared tender filtering criteria used on both Tenders Feed and Set Alert."""

    source: str = ""
    outcome: str = "ALL"
    q: str = ""
    dept: str = ""
    include_kw: str = ""
    exclude_kw: str = ""
    pub_from: str = ""
    pub_to: str = ""
    exp_lt: str = ""
    closing_days: str = ""
    include_expired: bool = False
    table_dept: str = ""
    table_q: str = ""

    def __post_init__(self) -> None:
        self.source = join_source_filters(self.source)
        self.table_dept = join_table_dept_filters(self.table_dept)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object] | None) -> "TenderFilterCriteria":
        if not isinstance(data, dict):
            return cls()
        return cls(
            source=str(data.get("source") or ""),
            outcome=str(data.get("outcome") or "ALL"),
            q=str(data.get("q") or ""),
            dept=str(data.get("dept") or ""),
            include_kw=str(data.get("include_kw") or ""),
            exclude_kw=str(data.get("exclude_kw") or ""),
            pub_from=str(data.get("pub_from") or ""),
            pub_to=str(data.get("pub_to") or ""),
            exp_lt=str(data.get("exp_lt") or ""),
            closing_days=str(data.get("closing_days") or ""),
            include_expired=bool(data.get("include_expired", False)),
            table_dept=join_table_dept_filters(data.get("table_dept")),  # type: ignore[arg-type]
            table_q=str(data.get("table_q") or ""),
        )


@dataclass(slots=True)
class AlertConfig:
    """Persisted Set Alert email criteria and recipient settings."""

    enabled: bool = True
    recipients: str = ""
    filters: TenderFilterCriteria = field(default_factory=TenderFilterCriteria)


def parse_ist_date(raw: str, *, end_of_day: bool = False) -> datetime | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError:
        return None
    if end_of_day:
        ist_dt = datetime(parsed.year, parsed.month, parsed.day, 23, 59, 59, 999999, tzinfo=IST)
    else:
        ist_dt = datetime(parsed.year, parsed.month, parsed.day, 0, 0, 0, 0, tzinfo=IST)
    return ist_dt.astimezone(UTC)


def parse_optional_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def parse_optional_float(raw: str) -> float | None:
    cleaned = raw.strip().replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def split_keywords(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def format_inr(amount: float | None) -> str:
    if amount is None:
        return ""
    if amount.is_integer():
        return f"₹{int(amount):,}"
    return f"₹{amount:,.2f}"


def non_reverse_bid_filter() -> ColumnElement[bool]:
    """Exclude GeM Reverse Bidding (GEM/.../R/...) entries from feeds and notifications."""
    return ~Tender.original_tender_id.ilike("GEM/%/R/%")


def _build_filtered_stmt(
    selected_websites: list[WebsiteEntry] | None,
    criteria: TenderFilterCriteria,
    current_time: datetime,
):
    """Build the SQLAlchemy Select statement for filtered tenders and return (stmt, expiry_error)."""
    stmt = (
        select(Tender, Source.code)
        .join(Source, Tender.source_id == Source.id)
        .where(non_reverse_bid_filter())
    )
    source_tokens = parse_source_filters(criteria.source)
    if selected_websites is not None:
        selected_slug_set = {w.slug for w in selected_websites}
        selected_source_codes = {code for w in selected_websites for code in w.source_codes}
        stmt = stmt.where(build_website_sql_filter(selected_websites))
        if source_tokens:
            source_conds = []
            for tok in source_tokens:
                if tok in selected_slug_set:
                    entry = get_website_by_slug(tok)
                    assert entry is not None
                    source_conds.append(build_website_sql_filter([entry]))
                elif tok in selected_source_codes:
                    source_conds.append(Source.code == tok)
            stmt = stmt.where(or_(*source_conds) if source_conds else false())
    elif source_tokens:
        source_conds = []
        for tok in source_tokens:
            entry = get_website_by_slug(tok)
            if entry is not None:
                source_conds.append(build_website_sql_filter([entry]))
            else:
                source_conds.append(Source.code == tok)
        stmt = stmt.where(or_(*source_conds) if source_conds else false())

    if criteria.outcome == "VALID":
        if criteria.include_expired:
            stmt = stmt.where(
                or_(
                    Tender.match_outcome == "VALID",
                    and_(
                        Tender.match_outcome == "EXPIRED",
                        Tender.closing_date.is_not(None),
                        Tender.closing_date < current_time,
                    ),
                )
            )
        else:
            stmt = stmt.where(Tender.match_outcome == "VALID")
    elif criteria.outcome == "EXPIRED":
        if criteria.include_expired:
            stmt = stmt.where(
                Tender.match_outcome == "EXPIRED",
                or_(Tender.closing_date.is_(None), Tender.closing_date >= current_time),
            )
        else:
            stmt = stmt.where(
                or_(
                    Tender.match_outcome == "EXPIRED",
                    and_(
                        Tender.closing_date.is_not(None),
                        Tender.closing_date < current_time,
                    ),
                )
            )
    elif criteria.outcome and criteria.outcome != "ALL":
        stmt = stmt.where(Tender.match_outcome == criteria.outcome)

    if not criteria.include_expired and criteria.outcome != "EXPIRED":
        stmt = stmt.where(or_(Tender.closing_date.is_(None), Tender.closing_date >= current_time))

    if criteria.q.strip():
        like_pat = f"%{criteria.q.strip()}%"
        stmt = stmt.where(
            or_(
                Tender.title.ilike(like_pat),
                Tender.original_tender_id.ilike(like_pat),
                Tender.reference_no.ilike(like_pat),
            )
        )

    if criteria.dept.strip():
        stmt = stmt.where(Tender.authority.ilike(f"%{criteria.dept.strip()}%"))

    table_dept_tokens = parse_table_dept_filters(criteria.table_dept)
    if table_dept_tokens:
        dept_conds = []
        for td_clean in table_dept_tokens:
            dept_conds.append(Tender.authority == td_clean)
            dept_conds.append(Tender.authority.ilike(f"{td_clean}||%"))
        stmt = stmt.where(or_(*dept_conds))

    if criteria.table_q.strip():
        for word in criteria.table_q.strip().split():
            word_pat = f"%{word}%"
            stmt = stmt.where(
                or_(
                    Tender.authority.ilike(word_pat),
                    Tender.title.ilike(word_pat),
                    Tender.reference_no.ilike(word_pat),
                )
            )

    pub_from_dt = parse_ist_date(criteria.pub_from, end_of_day=False)
    pub_to_dt = parse_ist_date(criteria.pub_to, end_of_day=True)
    if pub_from_dt is not None:
        stmt = stmt.where(Tender.publish_date.is_not(None), Tender.publish_date >= pub_from_dt)
    if pub_to_dt is not None:
        stmt = stmt.where(Tender.publish_date.is_not(None), Tender.publish_date <= pub_to_dt)

    exp_lt_dt = parse_ist_date(criteria.exp_lt, end_of_day=False)
    closing_days_val = parse_optional_int(criteria.closing_days)
    has_exp_lt = exp_lt_dt is not None
    has_closing_days = closing_days_val is not None and closing_days_val >= 0
    expiry_error = ""
    if has_exp_lt and has_closing_days:
        expiry_error = (
            "Choose either Expiry Before (<) date or Closing Within (X Days) - both cannot be filled together."
        )
        stmt = stmt.where(false())
    elif has_exp_lt:
        stmt = stmt.where(Tender.closing_date.is_not(None), Tender.closing_date < exp_lt_dt)
    elif has_closing_days:
        stmt = stmt.where(
            Tender.closing_date.is_not(None),
            Tender.closing_date >= current_time,
            Tender.closing_date <= current_time + timedelta(days=closing_days_val),
        )

    return stmt.order_by(Tender.first_seen_at.desc(), Tender.id.desc()), expiry_error


def paginate_filtered_tenders(
    db: Session,
    selected_websites: list[WebsiteEntry] | None,
    criteria: TenderFilterCriteria,
    *,
    now: datetime | None = None,
    page: int = 1,
    per_page: int = 50,
) -> tuple[list[tuple[Tender, str]], int, str]:
    """Query one page of filtered tenders, returning (rows, total_count, expiry_error)."""
    current_time = ensure_utc(now) or utc_now()
    safe_page = max(1, page)
    safe_per_page = max(1, per_page)
    stmt, expiry_error = _build_filtered_stmt(selected_websites, criteria, current_time)

    include_terms = split_keywords(criteria.include_kw)
    exclude_terms = split_keywords(criteria.exclude_kw)

    if include_terms or exclude_terms:
        all_rows = list(db.execute(stmt).all())
        filtered: list[tuple[Tender, str]] = []
        for t, src_code in all_rows:
            if exclude_terms and _find_matches(t.title, exclude_terms):
                continue
            if include_terms and not _find_matches(t.title, include_terms):
                continue
            filtered.append((t, src_code))
        total_count = len(filtered)
        start = (safe_page - 1) * safe_per_page
        return filtered[start : start + safe_per_page], total_count, expiry_error

    total_count = int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    offset = (safe_page - 1) * safe_per_page
    paged_rows = list(db.execute(stmt.offset(offset).limit(safe_per_page)).all())
    return [(t, src_code) for t, src_code in paged_rows], total_count, expiry_error


def query_filtered_tenders(
    db: Session,
    selected_websites: list[WebsiteEntry] | None,
    criteria: TenderFilterCriteria,
    *,
    now: datetime | None = None,
    limit: int = 200,
) -> tuple[list[tuple[Tender, str]], str]:
    """Query tenders matching `criteria` (and `selected_websites` if provided), returning (rows, expiry_error)."""
    rows, _total, expiry_error = paginate_filtered_tenders(
        db,
        selected_websites,
        criteria,
        now=now,
        page=1,
        per_page=limit,
    )
    return rows, expiry_error


def matches_alert_criteria(
    tender: Tender,
    source_code: str,
    selected_websites: list[WebsiteEntry] | None,
    criteria: TenderFilterCriteria,
    *,
    now: datetime | None = None,
) -> bool:
    """In-memory predicate evaluating whether a tender matches the saved Set Alert criteria."""
    if (tender.original_tender_id or "").upper().startswith("GEM/") and "/R/" in (tender.original_tender_id or "").upper():
        return False
    current_time = ensure_utc(now) or utc_now()
    if selected_websites is not None and not any(
        matches_website_entry(w, source_code, tender.authority) for w in selected_websites
    ):
        return False

    source_tokens = parse_source_filters(criteria.source)
    if source_tokens:
        def _matches_token(tok: str) -> bool:
            entry = get_website_by_slug(tok)
            if entry is not None:
                if selected_websites is not None and entry not in selected_websites:
                    return False
                return matches_website_entry(entry, source_code, tender.authority)
            return source_code == tok

        if not any(_matches_token(tok) for tok in source_tokens):
            return False

    if criteria.outcome == "VALID":
        if tender.match_outcome != "VALID":
            return False
    elif criteria.outcome and criteria.outcome != "ALL":
        if tender.match_outcome != criteria.outcome:
            return False

    closing_utc = ensure_utc(tender.closing_date)
    if not criteria.include_expired and closing_utc is not None and closing_utc < current_time:
        return False

    if criteria.q.strip():
        needle = criteria.q.strip().lower()
        hay = " ".join(
            [tender.title or "", tender.original_tender_id or "", tender.reference_no or ""]
        ).lower()
        if needle not in hay:
            return False

    if criteria.dept.strip():
        if criteria.dept.strip().lower() not in (tender.authority or "").lower():
            return False

    publish_utc = ensure_utc(tender.publish_date)
    pub_from_dt = parse_ist_date(criteria.pub_from, end_of_day=False)
    pub_to_dt = parse_ist_date(criteria.pub_to, end_of_day=True)
    if pub_from_dt is not None and (publish_utc is None or publish_utc < pub_from_dt):
        return False
    if pub_to_dt is not None and (publish_utc is None or publish_utc > pub_to_dt):
        return False

    exp_lt_dt = parse_ist_date(criteria.exp_lt, end_of_day=False)
    closing_days_val = parse_optional_int(criteria.closing_days)
    if exp_lt_dt is not None and closing_days_val is not None and closing_days_val >= 0:
        return False
    if exp_lt_dt is not None and (closing_utc is None or closing_utc >= exp_lt_dt):
        return False
    if closing_days_val is not None and closing_days_val >= 0:
        if closing_utc is None or closing_utc < current_time or closing_utc > current_time + timedelta(days=closing_days_val):
            return False

    exclude_terms = split_keywords(criteria.exclude_kw)
    if exclude_terms and _find_matches(tender.title, exclude_terms):
        return False
    include_terms = split_keywords(criteria.include_kw)
    if include_terms and not _find_matches(tender.title, include_terms):
        return False

    return True


def count_filtered_outcomes(
    db: Session,
    selected_websites: list[WebsiteEntry] | None,
    criteria: TenderFilterCriteria,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Return dynamic Valid and Expired tender counts respecting all active filters."""
    current_time = ensure_utc(now) or utc_now()
    include_terms = split_keywords(criteria.include_kw)
    exclude_terms = split_keywords(criteria.exclude_kw)

    if include_terms or exclude_terms:
        # Single-pass query when keyword regex filters are active instead of scanning 2-3x.
        # Keep expired rows in the base query so Python classifies them into VALID vs EXPIRED.
        base_stmt, _ = _build_filtered_stmt(
            selected_websites, replace(criteria, outcome="ALL", include_expired=True), current_time
        )
        rows = db.execute(
            base_stmt.with_only_columns(Tender.title, Tender.match_outcome, Tender.closing_date)
        ).all()
        valid_count = 0
        expired_count = 0
        for title, outcome, closing_dt in rows:
            if exclude_terms and _find_matches(title, exclude_terms):
                continue
            if include_terms and not _find_matches(title, include_terms):
                continue
            closing_utc = ensure_utc(closing_dt)
            is_expired = closing_utc is not None and closing_utc < current_time
            if outcome == "VALID":
                if not criteria.include_expired and is_expired:
                    expired_count += 1
                else:
                    valid_count += 1
            elif outcome == "EXPIRED":
                if criteria.include_expired and is_expired:
                    valid_count += 1
                elif not criteria.include_expired or not is_expired:
                    expired_count += 1
        return {"VALID": valid_count, "EXPIRED": expired_count}

    _, valid_count, _ = paginate_filtered_tenders(
        db,
        selected_websites,
        replace(criteria, outcome="VALID"),
        now=current_time,
        page=1,
        per_page=1,
    )
    _, expired_count, _ = paginate_filtered_tenders(
        db,
        selected_websites,
        replace(criteria, outcome="EXPIRED"),
        now=current_time,
        page=1,
        per_page=1,
    )
    return {"VALID": valid_count, "EXPIRED": expired_count}


def get_saved_feed_filters(
    db: Session,
    *,
    user: User | None = None,
) -> tuple[TenderFilterCriteria, int] | None:
    """Load persisted Tenders Feed filter criteria and page size, if saved."""
    if user is not None:
        pref = get_or_create_user_preference(db, user)
        parsed = pref.feed_filters_json
        if isinstance(parsed, dict):
            crit = TenderFilterCriteria.from_dict(parsed.get("filters"))  # type: ignore[arg-type]
            per_page = int(parsed.get("per_page") or 50)
            return crit, per_page
        return None

    row = db.scalar(select(AppSetting).where(AppSetting.key == FEED_FILTERS_KEY))
    if row is None or not row.value_json:
        return None
    try:
        parsed = json.loads(row.value_json)
        if isinstance(parsed, dict):
            crit = TenderFilterCriteria.from_dict(parsed.get("filters"))  # type: ignore[arg-type]
            per_page = int(parsed.get("per_page") or 50)
            return crit, per_page
    except (ValueError, TypeError):
        pass
    return None


def save_saved_feed_filters(
    db: Session,
    criteria: TenderFilterCriteria,
    per_page: int,
    *,
    user: User | None = None,
) -> None:
    """Persist Tenders Feed filter criteria and page size."""
    now = utc_now()
    payload = {"filters": criteria.to_dict(), "per_page": per_page}
    if user is not None:
        pref = get_or_create_user_preference(db, user, now=now)
        pref.feed_filters_json = payload
        pref.updated_at = now
        db.commit()
        return

    encoded = json.dumps(payload)
    row = db.scalar(select(AppSetting).where(AppSetting.key == FEED_FILTERS_KEY))
    if row is None:
        db.add(AppSetting(key=FEED_FILTERS_KEY, value_json=encoded, updated_at=now))
    else:
        row.value_json = encoded
        row.updated_at = now
    db.commit()


def clear_saved_feed_filters(db: Session, *, user: User | None = None) -> None:
    """Remove saved Tenders Feed filter criteria."""
    if user is not None:
        pref = get_or_create_user_preference(db, user)
        if pref.feed_filters_json is not None:
            pref.feed_filters_json = None
            pref.updated_at = utc_now()
            db.commit()
        return

    row = db.scalar(select(AppSetting).where(AppSetting.key == FEED_FILTERS_KEY))
    if row is not None:
        db.delete(row)
        db.commit()


def get_alert_config(db: Session, *, user: User | None = None) -> AlertConfig:
    """Load persisted Set Alert configuration."""
    if user is not None:
        pref = get_or_create_user_preference(db, user)
        return AlertConfig(
            enabled=bool(pref.alerts_enabled),
            recipients=str(pref.alert_recipients or user.email),
            filters=TenderFilterCriteria.from_dict(pref.alert_filters_json),  # type: ignore[arg-type]
        )

    row = db.scalar(select(AppSetting).where(AppSetting.key == ALERT_CONFIG_KEY))
    if row is None or not row.value_json:
        return AlertConfig(enabled=True, recipients="")
    try:
        parsed = json.loads(row.value_json)
        if isinstance(parsed, dict):
            return AlertConfig(
                enabled=bool(parsed.get("enabled", True)),
                recipients=str(parsed.get("recipients") or ""),
                filters=TenderFilterCriteria.from_dict(parsed.get("filters")),  # type: ignore[arg-type]
            )
    except ValueError:
        pass
    return AlertConfig(enabled=True, recipients="")


def save_alert_config(
    db: Session,
    config: AlertConfig,
    *,
    user: User | None = None,
) -> AlertConfig:
    """Persist Set Alert configuration."""
    now = utc_now()
    if user is not None:
        pref = get_or_create_user_preference(db, user, now=now)
        pref.alerts_enabled = bool(config.enabled)
        pref.alert_recipients = config.recipients.strip()
        pref.alert_filters_json = config.filters.to_dict()
        pref.updated_at = now
        db.commit()
        return config

    encoded = json.dumps(
        {
            "enabled": config.enabled,
            "recipients": config.recipients.strip(),
            "filters": config.filters.to_dict(),
        }
    )
    row = db.scalar(select(AppSetting).where(AppSetting.key == ALERT_CONFIG_KEY))
    if row is None:
        db.add(AppSetting(key=ALERT_CONFIG_KEY, value_json=encoded, updated_at=now))
    else:
        row.value_json = encoded
        row.updated_at = now
    db.commit()
    return config
