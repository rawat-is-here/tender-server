import logging
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import (
    BaseConnector,
    ConnectorParseError,
    RawPortalPayload,
    detect_block_or_error_page,
    request_with_retry,
)
from app.ingestion.dedup import IncomingTender
from app.ingestion.normalize import clean_text, parse_amount

logger = logging.getLogger(__name__)


def _normalize_gepnic_status(raw_status: object) -> str:
    txt = clean_text(str(raw_status or "")).upper()
    if not txt:
        return "ACTIVE"
    if "CANCEL" in txt:
        return "CANCELLED"
    if "REOPEN" in txt or "RE-OPEN" in txt:
        return "REOPENED"
    if "CLOSE" in txt:
        return "CLOSED"
    return "ACTIVE"


class GePNICConnector(BaseConnector):
    """Connector for NIC GePNIC 2X portals using public org-wise JSON endpoints."""

    TOKEN_PATH = "/nggepnic_home_service/home/getToken"
    ORG_TENDERS_PATH = "/nggepnic_home_service/home/front-end-latest-active-tenders-orgwise"
    DEEP_LINK_TEMPLATE = "{base_url}/#/FrontEndLatestActiveTendersOrgwise?org={encoded_org}"

    def __init__(
        self,
        source_code: str,
        base_url: str,
        target_organisations: list[str],
        *,
        timeout_seconds: int = 25,
        page_size: int = 50,
        max_pages_per_org: int = 3,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(source_code=source_code, base_url=base_url, timeout_seconds=timeout_seconds)
        self.target_organisations = target_organisations
        self.page_size = page_size
        self.max_pages_per_org = max_pages_per_org
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._injected_client = client

    def _build_client(self) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        return httpx.Client(
            timeout=self.timeout_seconds,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/",
            },
        )

    def _init_session(self, client: httpx.Client) -> None:
        resp = request_with_retry(
            lambda: client.get(f"{self.base_url}{self.TOKEN_PATH}"),
            source_code=self.source_code,
            max_retries=self.max_retries,
            backoff_seconds=self.retry_backoff_seconds,
        )
        block_reason = detect_block_or_error_page(resp.text)
        if block_reason and "Server is up" not in resp.text:
            raise ConnectorParseError(f"{self.source_code} token check blocked/invalid: {block_reason}")

    def _fetch_org_page(
        self,
        client: httpx.Client,
        org_name: str,
        offset: int,
        is_count_request: bool,
    ) -> dict[str, Any]:
        payload = {
            "limit": self.page_size,
            "offset": offset,
            "isCountRequest": is_count_request,
            "org": org_name,
        }
        resp = request_with_retry(
            lambda: client.post(f"{self.base_url}{self.ORG_TENDERS_PATH}", json=payload),
            source_code=self.source_code,
            max_retries=self.max_retries,
            backoff_seconds=self.retry_backoff_seconds,
            on_unauthorized=lambda: self._init_session(client),
        )
        body = resp.text.strip()
        if not body:
            # GePNIC 2X returns HTTP 200 with an empty body when an org has 0 active tenders.
            return {"frontEndLatestActiveTendersList": []}
        block_reason = detect_block_or_error_page(body)
        if block_reason and "frontEndLatestActiveTendersList" not in body:
            raise ConnectorParseError(f"{self.source_code} returned error/block page for '{org_name}': {block_reason}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise ConnectorParseError(
                f"{self.source_code} returned invalid JSON for org '{org_name}': {exc}"
            ) from exc
        if not isinstance(data, dict) or "frontEndLatestActiveTendersList" not in data:
            raise ConnectorParseError(
                f"{self.source_code} returned unexpected JSON schema for org '{org_name}'"
            )
        return data

    def fetch_listings(self) -> RawPortalPayload:
        items: list[dict[str, Any]] = []
        partial_errors: list[str] = []
        failed_orgs = 0
        total_orgs = len(self.target_organisations)
        last_org_exc: Exception | None = None
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            self._init_session(client)
            for org_name in self.target_organisations:
                offset = 0
                org_seen_ids: set[str] = set()
                try:
                    for page_idx in range(self.max_pages_per_org):
                        data = self._fetch_org_page(
                            client,
                            org_name=org_name,
                            offset=offset,
                            is_count_request=(page_idx == 0),
                        )
                        rows = data.get("frontEndLatestActiveTendersList")
                        if rows is None:
                            rows = []
                        if not isinstance(rows, list):
                            raise ConnectorParseError(
                                f"{self.source_code} frontEndLatestActiveTendersList is not a list for '{org_name}'"
                            )
                        if not rows:
                            break
                        new_in_page = 0
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            tid = clean_text(
                                str(row.get("tenderId") or row.get("tenderRefNo") or row.get("id") or "")
                            )
                            if tid and tid in org_seen_ids:
                                continue
                            if tid:
                                org_seen_ids.add(tid)
                            new_in_page += 1
                            row_copy = dict(row)
                            row_copy.setdefault("_target_org", org_name)
                            items.append(row_copy)
                        if new_in_page == 0 or len(rows) < self.page_size:
                            break
                        offset += self.page_size
                except Exception as exc:
                    failed_orgs += 1
                    last_org_exc = exc
                    msg = f"{org_name}: {exc}"
                    partial_errors.append(msg)
                    logger.warning("GePNIC org fetch failed for %s (%s): %s", self.source_code, org_name, exc)

            if total_orgs > 0 and failed_orgs == total_orgs and last_org_exc is not None:
                raise last_org_exc
        finally:
            if close_after:
                client.close()

        return RawPortalPayload(
            source_code=self.source_code,
            items=items,
            partial_errors=partial_errors,
            total_orgs=total_orgs,
            failed_orgs=failed_orgs,
        )

    def parse_listings(self, payload: RawPortalPayload) -> list[IncomingTender]:
        parsed: list[IncomingTender] = []
        seen_ids: set[str] = set()

        for row in payload.items:
            if not isinstance(row, dict):
                continue
            tender_id = clean_text(
                str(row.get("tenderId") or row.get("tenderRefNo") or row.get("id") or "")
            )
            title = clean_text(str(row.get("tenderTitle") or ""))
            if not tender_id or not title or tender_id in seen_ids:
                continue
            seen_ids.add(tender_id)

            work_item_id = clean_text(str(row.get("workItemId") or row.get("id") or "")) or None
            authority = clean_text(str(row.get("orgDept") or row.get("_target_org") or "")) or None
            raw_org = clean_text(str(row.get("_target_org") or ""))
            if not raw_org and authority:
                raw_org = authority.split("||")[0].strip()
            if raw_org:
                official_url = self.DEEP_LINK_TEMPLATE.format(
                    base_url=self.base_url,
                    encoded_org=quote(raw_org, safe=""),
                )
            else:
                official_url = f"{self.base_url}/#/FrontEndLatestActiveTendersOrgwise"
            parsed.append(
                IncomingTender(
                    original_tender_id=tender_id,
                    title=title,
                    official_url=official_url,
                    reference_no=clean_text(str(row.get("tenderRefNo") or "")) or None,
                    authority=authority,
                    raw_publish_date=clean_text(str(row.get("publishDate") or "")) or None,
                    raw_closing_date=clean_text(str(row.get("closingDate") or "")) or None,
                    raw_opening_date=clean_text(str(row.get("openingDate") or "")) or None,
                    work_item_id=work_item_id,
                    estimated_value=parse_amount(row.get("tenderValue")),
                    status=_normalize_gepnic_status(row.get("tenderStatus")),
                )
            )
        return parsed

    def health_check(self) -> bool:
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            resp = client.get(f"{self.base_url}{self.TOKEN_PATH}")
            return resp.status_code == 200 and "Server is up" in resp.text
        except httpx.HTTPError:
            return False
        finally:
            if close_after:
                client.close()
