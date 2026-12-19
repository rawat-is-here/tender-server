from typing import Any
from urllib.parse import urlparse

import httpx

from app.connectors.base import (
    BaseConnector,
    ConnectorBlockedError,
    ConnectorParseError,
    RawPortalPayload,
    detect_block_or_error_page,
    request_with_retry,
)
from app.ingestion.dedup import IncomingTender
from app.ingestion.normalize import clean_text, parse_amount


class NMDCConnector(BaseConnector):
    """Connector for NMDC tender portal (/nmdctender/Home/GetData JSON endpoint)."""

    DATA_PATH = "/nmdctender/Home/GetData"

    def __init__(
        self,
        source_code: str = "nmdc",
        base_url: str = "https://nmdcportals.nmdc.co.in/nmdctender",
        *,
        page_size: int = 30,
        max_pages: int = 3,
        timeout_seconds: int = 25,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(source_code=source_code, base_url=base_url, timeout_seconds=timeout_seconds)
        parsed = urlparse(self.base_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.page_size = page_size
        self.max_pages = max_pages
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._injected_client = client

    def _build_client(self) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        return httpx.Client(
            timeout=self.timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
            },
        )

    def fetch_listings(self) -> RawPortalPayload:
        rows: list[dict[str, Any]] = []
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            landing = request_with_retry(
                lambda: client.get(self.base_url),
                source_code=self.source_code,
                max_retries=self.max_retries,
                backoff_seconds=self.retry_backoff_seconds,
            )
            block_reason = detect_block_or_error_page(landing.text)
            if block_reason:
                raise ConnectorBlockedError(f"{self.source_code} landing page blocked: {block_reason}")
            ajax_headers = {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": self.base_url,
                "Origin": self.origin,
            }
            seen_keys: set[str] = set()
            for page in range(1, self.max_pages + 1):
                resp = request_with_retry(
                    lambda p=page: client.post(
                        f"{self.origin}{self.DATA_PATH}",
                        data={
                            "PageNumber": p,
                            "PageSize": self.page_size,
                            "Search": "",
                            "from_date": "",
                            "to_date": "",
                            "location_id": "",
                            "dept_id": "",
                        },
                        headers=ajax_headers,
                    ),
                    source_code=self.source_code,
                    max_retries=self.max_retries,
                    backoff_seconds=self.retry_backoff_seconds,
                )
                if not resp.text.strip():
                    raise ConnectorParseError(f"{self.source_code} returned empty JSON body on page {page}")
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise ConnectorParseError(f"{self.source_code} returned invalid JSON: {exc}") from exc
                if not isinstance(payload, dict) or "data" not in payload:
                    raise ConnectorParseError(f"{self.source_code} response missing 'data' field")
                page_rows = payload.get("data") or []
                if not isinstance(page_rows, list):
                    raise ConnectorParseError(f"{self.source_code} 'data' field is not a list")
                if not page_rows:
                    break
                new_in_page = 0
                for row in page_rows:
                    if not isinstance(row, dict):
                        continue
                    tno = clean_text(str(row.get("tender_Number") or ""))
                    if tno and tno in seen_keys:
                        continue
                    if tno:
                        seen_keys.add(tno)
                    new_in_page += 1
                    rows.append(row)
                total_pages = payload.get("totalPages") or 1
                if new_in_page == 0 or page >= total_pages:
                    break
        finally:
            if close_after:
                client.close()

        return RawPortalPayload(source_code=self.source_code, items=rows)

    def parse_listings(self, payload: RawPortalPayload) -> list[IncomingTender]:
        parsed: list[IncomingTender] = []
        seen: set[str] = set()
        for row in payload.items:
            if not isinstance(row, dict):
                continue
            tender_no = clean_text(str(row.get("tender_Number") or ""))
            title = clean_text(str(row.get("title") or ""))
            if not tender_no or not title or tender_no in seen:
                continue
            seen.add(tender_no)

            location = clean_text(str(row.get("location") or ""))
            authority = f"NMDC Ltd ({location})" if location else "NMDC Ltd"
            raw_est = parse_amount(row.get("est_Val") or row.get("est_Val_Format"))
            est_val = raw_est if (raw_est is not None and raw_est > 0) else None
            parsed.append(
                IncomingTender(
                    original_tender_id=tender_no,
                    title=title,
                    official_url=self.base_url,
                    reference_no=tender_no,
                    authority=authority,
                    raw_publish_date=clean_text(str(row.get("notification_Date") or "")) or None,
                    raw_closing_date=clean_text(str(row.get("tender_Submit_Last_Date") or ""))
                    or None,
                    raw_opening_date=clean_text(str(row.get("tender_Opening_Date") or "")) or None,
                    estimated_value=est_val,
                )
            )
        return parsed

    def health_check(self) -> bool:
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            resp = client.get(self.base_url)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False
        finally:
            if close_after:
                client.close()
