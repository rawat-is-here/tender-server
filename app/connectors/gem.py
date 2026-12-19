import json
import logging
from typing import Any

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
from app.ingestion.normalize import clean_text

logger = logging.getLogger(__name__)


def _first_str(val: Any) -> str:
    if isinstance(val, list):
        return clean_text(str(val[0])) if val else ""
    if val is None:
        return ""
    return clean_text(str(val))


class GeMBidsConnector(BaseConnector):
    """Connector for Government e-Marketplace (GeM) public ongoing bids."""

    ALL_BIDS_PATH = "/all-bids"
    ALL_BIDS_DATA_PATH = "/all-bids-data"
    BID_DOC_URL = "{base_url}/showbidDocument/{bid_id}"

    # Empty search string fetches all latest ongoing bids without keyword restriction
    DEFAULT_SEARCH_TERMS = [""]

    def __init__(
        self,
        source_code: str = "gem",
        base_url: str = "https://bidplus.gem.gov.in",
        search_terms: list[str] | None = None,
        *,
        max_pages_per_term: int = 5,
        timeout_seconds: int = 25,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(source_code=source_code, base_url=base_url, timeout_seconds=timeout_seconds)
        self.search_terms = search_terms if search_terms else list(self.DEFAULT_SEARCH_TERMS)
        self.max_pages_per_term = max_pages_per_term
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
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    def _init_csrf(self, client: httpx.Client) -> str:
        resp = request_with_retry(
            lambda: client.get(f"{self.base_url}{self.ALL_BIDS_PATH}"),
            source_code=self.source_code,
            max_retries=self.max_retries,
            backoff_seconds=self.retry_backoff_seconds,
        )
        block_reason = detect_block_or_error_page(resp.text)
        if block_reason:
            raise ConnectorBlockedError(f"{self.source_code} landing page blocked: {block_reason}")
        return client.cookies.get("csrf_gem_cookie", "")

    def fetch_listings(self) -> RawPortalPayload:
        docs: list[dict[str, Any]] = []
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            csrf_holder = [self._init_csrf(client)]
            ajax_headers = {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self.base_url}{self.ALL_BIDS_PATH}",
                "Origin": self.base_url,
                "Accept": "application/json, text/javascript, */*; q=0.01",
            }
            for term in self.search_terms:
                seen_page_ids: set[str] = set()
                for page in range(1, self.max_pages_per_term + 1):
                    postdata = {
                        "page": page,
                        "param": {"searchBid": term, "searchType": "fullText"},
                        "filter": {
                            "bidStatusType": "ongoing_bids",
                            "byType": "all",
                            "highBidValue": "",
                            "byEndDate": {"from": "", "to": ""},
                            "sort": "Bid-Start-Date-Latest",
                        },
                    }
                    resp = request_with_retry(
                        lambda pd=postdata: client.post(
                            f"{self.base_url}{self.ALL_BIDS_DATA_PATH}",
                            data={"payload": json.dumps(pd), "csrf_bd_gem_nk": csrf_holder[0]},
                            headers=ajax_headers,
                        ),
                        source_code=self.source_code,
                        max_retries=self.max_retries,
                        backoff_seconds=self.retry_backoff_seconds,
                        on_unauthorized=lambda: csrf_holder.__setitem__(0, self._init_csrf(client)),
                    )
                    if not resp.text.strip():
                        raise ConnectorParseError(f"{self.source_code} returned empty JSON body on page {page}")
                    try:
                        data = resp.json()
                    except ValueError as exc:
                        block_reason = detect_block_or_error_page(resp.text)
                        if block_reason:
                            raise ConnectorBlockedError(f"{self.source_code} blocked: {block_reason}") from exc
                        raise ConnectorParseError(f"{self.source_code} returned invalid JSON: {exc}") from exc

                    if not isinstance(data, dict) or not isinstance(data.get("response"), dict):
                        raise ConnectorParseError(f"{self.source_code} returned unexpected JSON envelope")
                    inner = data["response"].get("response")
                    if not isinstance(inner, dict) or "docs" not in inner:
                        raise ConnectorParseError(f"{self.source_code} response missing 'docs' list")
                    page_docs = inner.get("docs") or []
                    if not isinstance(page_docs, list):
                        raise ConnectorParseError(f"{self.source_code} 'docs' field is not a list")
                    if not page_docs:
                        break
                    new_count = 0
                    for d in page_docs:
                        if not isinstance(d, dict):
                            continue
                        bid_key = _first_str(d.get("b_bid_number")) or _first_str(d.get("id"))
                        if bid_key and bid_key in seen_page_ids:
                            continue
                        if bid_key:
                            seen_page_ids.add(bid_key)
                        new_count += 1
                        docs.append(d)
                    if new_count == 0:
                        break
        finally:
            if close_after:
                client.close()

        return RawPortalPayload(source_code=self.source_code, items=docs)

    def parse_listings(self, payload: RawPortalPayload) -> list[IncomingTender]:
        parsed: list[IncomingTender] = []
        seen: set[str] = set()
        for doc in payload.items:
            if not isinstance(doc, dict):
                continue
            bid_no = _first_str(doc.get("b_bid_number")) or _first_str(doc.get("id"))
            title = _first_str(doc.get("bd_category_name")) or _first_str(doc.get("b_category_name"))
            if not bid_no or not title or bid_no in seen:
                continue
            bid_type = _first_str(doc.get("b_bid_type"))
            if bid_type == "2" or "/R/" in bid_no.upper():
                continue
            seen.add(bid_no)

            bid_id = _first_str(doc.get("b_id")) or _first_str(doc.get("id"))
            official_url = (
                self.BID_DOC_URL.format(base_url=self.base_url, bid_id=bid_id)
                if bid_id
                else f"{self.base_url}{self.ALL_BIDS_PATH}"
            )
            ministry = _first_str(doc.get("ba_official_details_minName"))
            dept = _first_str(doc.get("ba_official_details_deptName"))
            parts = [p for p in (ministry, dept) if p and p.upper() != "NA"]
            authority = " | ".join(parts) if parts else "GeM Buyer"

            parsed.append(
                IncomingTender(
                    original_tender_id=bid_no,
                    title=title,
                    official_url=official_url,
                    reference_no=bid_no,
                    authority=authority,
                    raw_publish_date=_first_str(doc.get("final_start_date_sort")) or None,
                    raw_closing_date=_first_str(doc.get("final_end_date_sort")) or None,
                    work_item_id=bid_id or None,
                )
            )
        return parsed

    def health_check(self) -> bool:
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            resp = client.get(f"{self.base_url}{self.ALL_BIDS_PATH}")
            return resp.status_code == 200
        except httpx.HTTPError:
            return False
        finally:
            if close_after:
                client.close()
