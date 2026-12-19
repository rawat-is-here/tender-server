import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.ingestion.dedup import IncomingTender

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_BLOCK_PATTERNS = (
    re.compile(r"\bcf-browser-verification\b|\bcloudflare\b.*\battention required\b", re.I | re.S),
    re.compile(r"\bcaptchaVerification\b|\bg-recaptcha\b|\bhcaptcha\b|\bverify you are human\b", re.I),
    re.compile(r"\baccess\s+denied\b.*\bakamai\b|\brequest\s+blocked\b|\byour\s+ip\s+has\s+been\s+blocked\b", re.I | re.S),
    re.compile(r"\bsite\s+(?:is\s+)?under\s+maintenance\b|\bscheduled\s+maintenance\b", re.I),
    re.compile(r"<title>\s*(?:403\s+Forbidden|503\s+Service\s+Unavailable|Access\s+Denied|Just\s+a\s+moment\.\.\.)\s*</title>", re.I),
)


class ConnectorError(RuntimeError):
    """Typed failure raised by a portal connector."""

    category: str = "FETCH_ERROR"

    def __init__(self, message: str, *, category: str | None = None) -> None:
        super().__init__(message)
        if category:
            self.category = category


class ConnectorBlockedError(ConnectorError):
    """Raised when a portal returns a CAPTCHA, WAF, or maintenance/block page."""

    category = "BLOCKED"


class ConnectorParseError(ConnectorError):
    """Raised when a portal returns unexpected HTML/XML/JSON structure."""

    category = "PARSE_ERROR"


class ConnectorFetchError(ConnectorError):
    """Raised when network or HTTP transport fails."""

    category = "HTTP_ERROR"


def detect_block_or_error_page(body: str) -> str | None:
    """Return a short diagnostic reason if `body` looks like a CAPTCHA, WAF, or error page."""
    if not body:
        return "Empty response body"
    snippet = body[:20_000]
    for pat in _BLOCK_PATTERNS:
        m = pat.search(snippet)
        if m:
            return f"Blocked or maintenance response matched ({m.group(0)[:60]})"
    return None


def request_with_retry(
    fn: Callable[[], httpx.Response],
    *,
    source_code: str,
    max_retries: int = 2,
    backoff_seconds: float = 0.4,
    on_unauthorized: Callable[[], None] | None = None,
) -> httpx.Response:
    """Execute an HTTP request callable with bounded retry on transient 429/5xx/network errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = fn()
            if resp.status_code == 401 and on_unauthorized is not None and attempt < max_retries:
                on_unauthorized()
                continue
            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                logger.warning(
                    "Transient HTTP %s for %s (attempt %s/%s)",
                    resp.status_code,
                    source_code,
                    attempt + 1,
                    max_retries + 1,
                )
                if backoff_seconds > 0:
                    time.sleep(backoff_seconds * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as exc:
            last_exc = exc
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in _RETRYABLE_STATUS_CODES:
                if exc.response.status_code != 401:
                    raise
            if attempt < max_retries:
                logger.warning(
                    "HTTP retry %s/%s for %s: %s",
                    attempt + 1,
                    max_retries + 1,
                    source_code,
                    exc,
                )
                if backoff_seconds > 0:
                    time.sleep(backoff_seconds * (attempt + 1))
                continue
            raise
    assert last_exc is not None
    raise last_exc


@dataclass(slots=True)
class RawPortalPayload:
    """Raw data fetched from a portal before normalisation."""

    source_code: str
    items: list[dict[str, Any]] = field(default_factory=list)
    partial_errors: list[str] = field(default_factory=list)
    total_orgs: int = 0
    failed_orgs: int = 0


class BaseConnector(ABC):
    """Contract implemented by every isolated portal connector."""

    def __init__(self, source_code: str, base_url: str, timeout_seconds: int = 25) -> None:
        self.source_code = source_code
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    @abstractmethod
    def fetch_listings(self) -> RawPortalPayload:
        """Fetch raw tender records from the portal."""

    @abstractmethod
    def parse_listings(self, payload: RawPortalPayload) -> list[IncomingTender]:
        """Parse raw portal payload into normalised IncomingTender objects."""

    @abstractmethod
    def health_check(self) -> bool:
        """Verify basic reachability of the portal."""
