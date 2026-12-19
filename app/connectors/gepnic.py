import logging
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import BaseConnector, RawPortalPayload
from app.ingestion.dedup import IncomingTender
from app.ingestion.normalize import clean_text, parse_amount

logger = logging.getLogger(__name__)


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
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(source_code=source_code, base_url=base_url, timeout_seconds=timeout_seconds)
        self.target_organisations = target_organisations
        self.page_size = page_size
        self.max_pages_per_org = max_pages_per_org
        self.max_retries = max_retries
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
        resp = client.get(f"{self.base_url}{self.TOKEN_PATH}")
        resp.raise_for_status()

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
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = client.post(f"{self.base_url}{self.ORG_TENDERS_PATH}", json=payload)
                if resp.status_code == 401:
                    self._init_session(client)
                    continue
                resp.raise_for_status()
                if not resp.text.strip():
                    return {}
                return resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                logger.warning(
                    "GePNIC fetch retry %s/%s for %s (%s): %s",
                    attempt + 1,
                    self.max_retries + 1,
                    self.source_code,
                    org_name,
                    exc,
                )
        assert last_exc is not None
        raise last_exc

    def fetch_listings(self) -> RawPortalPayload:
        items: list[dict[str, Any]] = []
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            self._init_session(client)
            for org_name in self.target_organisations:
                offset = 0
                for page_idx in range(self.max_pages_per_org):
                    data = self._fetch_org_page(
                        client,
                        org_name=org_name,
                        offset=offset,
                        is_count_request=(page_idx == 0),
                    )
                    rows = data.get("frontEndLatestActiveTendersList") or []
                    if not rows:
                        break
                    for row in rows:
                        row_copy = dict(row)
                        row_copy.setdefault("_target_org", org_name)
                        items.append(row_copy)
                    if len(rows) < self.page_size:
                        break
                    offset += self.page_size
        finally:
            if close_after:
                client.close()

        return RawPortalPayload(source_code=self.source_code, items=items)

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
