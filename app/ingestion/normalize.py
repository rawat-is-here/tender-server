import hashlib
import io
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx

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


_AMOUNT_UNIT_RE = re.compile(
    r"(?:(?:rs\.?|inr|₹|estimated\s+(?:bid\s+)?(?:cost|value)|tender\s+value|approx\.?\s+cost|put\s+to\s+tender)\s*[:\-]?\s*)?"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(crores?|cr\.?|lakhs?|lacs?)\b",
    re.I,
)
_AMOUNT_LABELED_RUPEES_RE = re.compile(
    r"(?:estimated\s+(?:bid\s+)?(?:cost|value)|tender\s+value(?:\s+in\s*(?:₹|rs\.?|inr))?|approx\.?\s+cost|put\s+to\s+tender|rs\.?|inr|₹)"
    r"\s*[:\-]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.I,
)
_PDF_LABEL_LINE_RE = re.compile(
    r"(?:estimated\s+(?:bid\s+)?(?:cost|value)|tender\s+value|approx\.?\s+cost|put\s+to\s+tender)",
    re.I,
)


def extract_amount_from_text(text: str | None) -> float | None:
    """Extract an estimated rupee amount from tender title/description text."""
    cleaned = clean_text(text)
    if not cleaned:
        return None
    unit_match = _AMOUNT_UNIT_RE.search(cleaned)
    if unit_match:
        num = parse_amount(unit_match.group(1))
        if num is not None:
            unit = unit_match.group(2).lower()
            mult = 1e7 if unit.startswith("cr") else 1e5
            return num * mult

    for m in _AMOUNT_LABELED_RUPEES_RE.finditer(cleaned):
        raw_num = m.group(1)
        num = parse_amount(raw_num)
        # Require >= 1000 or comma formatting to avoid mistaking small codes/years for rupees
        if num is not None and (num >= 1000 or "," in raw_num):
            return num
    return None


def extract_amount_from_pdf_bytes(pdf_bytes: bytes, *, max_pages: int = 3) -> float | None:
    """Deterministically extract estimated tender value from a digital text PDF (no AI needed)."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF-"):
        return None
    from app.ingestion.budget_extractor import TenderDocument, extract_tender_budget

    res = extract_tender_budget(
        "PDF",
        documents=[TenderDocument(filename="document.pdf", doc_type="NIT", content_bytes=pdf_bytes)],
    )
    if res.budget_amount_inr is not None:
        return float(res.budget_amount_inr)

    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages_text = [
            (page.extract_text() or "")
            for page in reader.pages[:max_pages]
        ]
    except Exception:
        return None

    full_text = "\n".join(pages_text)
    for line in full_text.splitlines():
        if _PDF_LABEL_LINE_RE.search(line):
            found = extract_amount_from_text(line)
            if found is not None:
                return found
    return extract_amount_from_text(full_text)


def fetch_amount_from_pdf_url(
    url: str | None,
    *,
    timeout_seconds: int = 10,
    max_bytes: int = 5 * 1024 * 1024,
) -> float | None:
    """Download a direct PDF URL (e.g. GeM bid PDF or portal NIT PDF) and extract its amount."""
    if not url:
        return None
    lower = url.lower()
    if not (".pdf" in lower or "showbiddocument" in lower):
        return None
    try:
        with httpx.Client(timeout=timeout_seconds, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
            resp = client.get(url)
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            content = resp.content[:max_bytes]
            if "pdf" not in ctype and not content.lstrip().startswith(b"%PDF-"):
                return None
            return extract_amount_from_pdf_bytes(content)
    except Exception:
        return None


def compute_content_hash(title: str, closing_date: datetime | None) -> str:
    """Compute a stable SHA-256 fingerprint over normalised title and closing date."""
    norm_title = clean_text(title).lower()
    closing_utc = ensure_utc(closing_date)
    closing_part = closing_utc.isoformat() if closing_utc is not None else ""
    payload = f"{norm_title}|{closing_part}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
