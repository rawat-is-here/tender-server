import hashlib
import io
import ipaddress
import logging
import math
import re
import socket
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)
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
    "%d.%m.%Y %I:%M %p",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d %B %Y %I:%M %p",
    "%d %B %Y %H:%M:%S",
    "%d %B %Y %H:%M",
    "%d-%B-%Y %I:%M %p",
    "%d-%B-%Y %H:%M:%S",
    "%d-%B-%Y %H:%M",
    "%d-%m-%y %I:%M %p",
    "%d-%m-%y %H:%M",
    "%d/%m/%y %I:%M %p",
    "%d/%m/%y %H:%M",
    "%d-%b-%Y",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d.%m.%Y",
    "%d %B %Y",
    "%d-%B-%Y",
    "%d-%m-%y",
    "%d/%m/%y",
)

_EMPTY_MARKERS = {"", "na", "n/a", "null", "none", "-", "--"}
_24H_WITH_MERIDIEM_RE = re.compile(
    r"^(.+\s(?:1[3-9]|2[0-3]):\d{2}(?::\d{2})?)\s+(?:AM|PM)$", re.I
)
_TZ_SUFFIX_RE = re.compile(r"\s+(?:IST|HRS\.?|HOURS?)\s*$", re.I)
_URL_USERINFO_RE = re.compile(r"(https?://)([^/@\s]+):([^/@\s]+)@", re.I)
_SECRET_KV_RE = re.compile(
    r"((?:token|access_token|api_key|apikey|secret|password|passwd|auth)=)([^\s&'\"]+)",
    re.I,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]+", re.I)


def clean_text(value: str | None) -> str:
    """Collapse internal whitespace/newlines and strip surrounding spaces."""
    if not value:
        return ""
    return " ".join(value.split())


def redact_secrets(text: str | None) -> str:
    """Redact credentials, tokens, and URL userinfo from error/log text."""
    if not text:
        return ""
    masked = _URL_USERINFO_RE.sub(r"\1***:***@", text)
    masked = _SECRET_KV_RE.sub(r"\1***", masked)
    masked = _BEARER_RE.sub(r"\1***", masked)
    return masked


def sanitize_http_url(url: str | None, fallback: str = "") -> str:
    """Ensure a URL uses http/https and contains no control characters (blocks javascript:/data: XSS)."""
    cleaned = clean_text(url)
    if not cleaned:
        return fallback
    if any(ord(ch) < 32 for ch in cleaned):
        return fallback
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return fallback
    return cleaned


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_safe_fetch_url(url: str) -> str:
    """Validate that a remote URL is http/https and does not resolve to private/loopback/link-local IPs."""
    safe = sanitize_http_url(url)
    if not safe:
        raise ValueError("Unsafe or invalid URL scheme")
    parsed = urlparse(safe)
    host = parsed.hostname
    if not host:
        raise ValueError("URL is missing hostname")
    if host.lower() in ("localhost", "localhost.localdomain"):
        raise ValueError(f"Blocked loopback host: {host}")

    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise ValueError(f"Blocked non-public IP address: {host}")
        return safe

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve hostname {host}: {exc}") from exc

    if not infos:
        raise ValueError(f"Hostname resolved to no addresses: {host}")

    for info in infos:
        addr_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr_str.split("%")[0])
        except ValueError:
            continue
        if _is_disallowed_ip(ip_obj):
            raise ValueError(f"Blocked SSRF destination {host} -> {addr_str}")
    return safe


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

    # Normalise common portal quirks like "12 January 2027 & 03:00 PM" or trailing "IST"/"hrs"
    cleaned = cleaned.replace(" & ", " ")
    cleaned = _TZ_SUFFIX_RE.sub("", cleaned).strip()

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


_PARSE_UNIT_RE = re.compile(
    r"^\s*(?:(?:rs\.?|inr|₹)\s*)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(crores?|cr\.?|lakhs?|lacs?)\b",
    re.I,
)
_PARSE_NUMBER_RE = re.compile(r"(?<![0-9.])(-?[0-9][0-9,]*(?:\.[0-9]+)?)")


def parse_amount(raw: object) -> float | None:
    """Parse numeric or formatted currency amounts into float rupees (None if missing/invalid)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            return None
        return val
    cleaned = clean_text(str(raw))
    if not cleaned or cleaned.lower() in _EMPTY_MARKERS:
        return None

    m_unit = _PARSE_UNIT_RE.match(cleaned)
    if m_unit:
        num = parse_amount(m_unit.group(1))
        if num is None:
            return None
        unit = m_unit.group(2).lower()
        mult = 1e7 if unit.startswith("cr") else 1e5
        return num * mult

    # Strip trailing "/-" (common Indian notation: "Rs. 5,00,000/-") and currency prefixes
    norm = re.sub(r"/-\s*$", "", cleaned)
    norm = re.sub(r"^\s*(?:rs\.?|inr|₹)\s*[:\-]?\s*", "", norm, flags=re.I)
    m_num = _PARSE_NUMBER_RE.search(norm)
    if not m_num:
        return None
    try:
        val = float(m_num.group(1).replace(",", ""))
        if not math.isfinite(val) or val < 0:
            return None
        return val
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


def _extract_amount_single(cleaned: str) -> float | None:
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


def extract_amount_from_text(text: str | None) -> float | None:
    """Extract an estimated rupee amount from tender title/description text."""
    cleaned = clean_text(text)
    if not cleaned:
        return None
    label_match = _PDF_LABEL_LINE_RE.search(cleaned)
    if label_match:
        prioritized = _extract_amount_single(cleaned[label_match.start() :])
        if prioritized is not None:
            return prioritized
    return _extract_amount_single(cleaned)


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
    """Download a direct PDF URL (e.g. GeM bid PDF or portal NIT PDF) with SSRF checks and extract its amount."""
    if not url:
        return None
    lower = url.lower()
    if not (".pdf" in lower or "showbiddocument" in lower):
        return None
    try:
        current_url = validate_safe_fetch_url(url)
        with httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as client:
            resp: httpx.Response | None = None
            for _hop in range(4):
                resp = client.get(current_url)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        return None
                    current_url = validate_safe_fetch_url(urljoin(current_url, loc))
                    continue
                break
            if resp is None:
                return None
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            content = resp.content[:max_bytes]
            if "pdf" not in ctype and not content.lstrip().startswith(b"%PDF-"):
                return None
            return extract_amount_from_pdf_bytes(content)
    except Exception as exc:
        logger.debug("PDF amount fetch skipped/failed for %s: %s", redact_secrets(url), exc)
        return None


def compute_content_hash(title: str, closing_date: datetime | None) -> str:
    """Compute a stable SHA-256 fingerprint over normalised title and closing date."""
    norm_title = clean_text(title).lower()
    closing_utc = ensure_utc(closing_date)
    closing_part = closing_utc.isoformat() if closing_utc is not None else ""
    payload = f"{norm_title}|{closing_part}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
