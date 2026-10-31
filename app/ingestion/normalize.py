import hashlib
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_DATETIME_FORMATS = (
    "%d-%b-%Y %I:%M %p",
    "%d-%b-%Y %H:%M:%S",
    "%d-%b-%Y %H:%M",
    "%d-%m-%Y %I:%M %p",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %I:%M %p",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d-%b-%Y",
    "%d-%m-%Y",
    "%d/%m/%Y",
)

_EMPTY_MARKERS = {"", "na", "n/a", "null", "none", "-"}
_24H_WITH_MERIDIEM_RE = re.compile(r"^(.+\s(?:1[3-9]|2[0-3]):\d{2})\s+(?:AM|PM)$", re.I)


def clean_text(value: str | None) -> str:
    """Collapse internal whitespace/newlines and strip surrounding spaces."""
    if not value:
        return ""
    return " ".join(value.split())


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalise naive or non-UTC datetimes to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_indian_datetime(raw: str | None) -> datetime | None:
    """Parse common Indian procurement portal timestamps into UTC.

    Naive timestamps from portals are interpreted as IST (Asia/Kolkata).
    Returns None for blank, unknown, or unparseable values.
    """
    cleaned = clean_text(raw)
    if cleaned.lower() in _EMPTY_MARKERS:
        return None

    m_24 = _24H_WITH_MERIDIEM_RE.match(cleaned)
    if m_24:
        cleaned = m_24.group(1)

    for fmt in _DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(cleaned, fmt)
            return parsed.replace(tzinfo=IST).astimezone(UTC)
        except ValueError:
            continue

    try:
        iso_parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if iso_parsed.tzinfo is None:
            return iso_parsed.replace(tzinfo=IST).astimezone(UTC)
        return iso_parsed.astimezone(UTC)
    except ValueError:
        pass

    try:
        rfc_dt = parsedate_to_datetime(cleaned)
        if rfc_dt.tzinfo is None:
            return rfc_dt.replace(tzinfo=IST).astimezone(UTC)
        return rfc_dt.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def parse_amount(raw: object) -> float | None:
    """Parse numeric or formatted currency amounts into float rupees (None if missing/invalid)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val >= 0 else None
    cleaned = clean_text(str(raw))
    if not cleaned or cleaned.lower() in _EMPTY_MARKERS:
        return None
    stripped = re.sub(r"[^0-9.\-]", "", cleaned.replace(",", ""))
    if not stripped:
        return None
    try:
        val = float(stripped)
        return val if val >= 0 else None
    except ValueError:
        return None


def compute_content_hash(title: str, closing_date: datetime | None) -> str:
    """Compute a stable SHA-256 fingerprint over normalised title and closing date."""
    norm_title = clean_text(title).lower()
    closing_utc = ensure_utc(closing_date)
    closing_part = closing_utc.isoformat() if closing_utc is not None else ""
    payload = f"{norm_title}|{closing_part}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
