import hashlib
import ssl
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from app.connectors.base import (
    BaseConnector,
    ConnectorBlockedError,
    ConnectorParseError,
    RawPortalPayload,
    detect_block_or_error_page,
    request_with_retry,
)
from app.ingestion.dedup import IncomingTender
from app.ingestion.normalize import clean_text, sanitize_http_url

_MAX_XML_BYTES = 10 * 1024 * 1024


def _build_os_trust_ssl_context() -> ssl.SSLContext:
    """Create an SSLContext augmented with Windows Root/CA stores when available."""
    ctx = ssl.create_default_context()
    if hasattr(ssl, "enum_certificates"):
        for store in ("ROOT", "CA"):
            for cert, encoding, _ in ssl.enum_certificates(store):
                if encoding == "x509_asn":
                    try:
                        ctx.load_verify_locations(cadata=cert)
                    except ssl.SSLError:
                        continue
    return ctx


def _stable_id(prefix: str, *parts: str) -> str:
    joined = "|".join(clean_text(p).lower() for p in parts if clean_text(p))
    digest = hashlib.sha1(joined.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


class HtmlListingConnector(BaseConnector):
    """Connector for public HTML tender tables and RSS feeds."""

    def __init__(
        self,
        source_code: str,
        base_url: str,
        authority_label: str,
        *,
        timeout_seconds: int = 25,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(source_code=source_code, base_url=base_url, timeout_seconds=timeout_seconds)
        self.authority_label = authority_label
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._injected_client = client

    def _build_client(self) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        verify: bool | ssl.SSLContext = (
            _build_os_trust_ssl_context() if self.source_code == "nhidcl" else True
        )
        return httpx.Client(
            timeout=self.timeout_seconds,
            follow_redirects=True,
            verify=verify,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )

    def fetch_listings(self) -> RawPortalPayload:
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            resp = request_with_retry(
                lambda: client.get(self.base_url),
                source_code=self.source_code,
                max_retries=self.max_retries,
                backoff_seconds=self.retry_backoff_seconds,
            )
            if not resp.text.strip():
                raise ConnectorParseError(f"{self.source_code} returned empty response body")
            return RawPortalPayload(
                source_code=self.source_code,
                items=[{"body": resp.text, "url": str(resp.url)}],
            )
        finally:
            if close_after:
                client.close()

    def health_check(self) -> bool:
        client = self._build_client()
        close_after = self._injected_client is None
        try:
            resp = client.get(self.base_url)
            return resp.status_code == 200 and detect_block_or_error_page(resp.text) is None
        except httpx.HTTPError:
            return False
        finally:
            if close_after:
                client.close()

    def parse_listings(self, payload: RawPortalPayload) -> list[IncomingTender]:
        if not payload.items or not isinstance(payload.items[0], dict):
            raise ConnectorParseError(f"{self.source_code} payload is empty")
        body = payload.items[0].get("body") or ""
        page_url = sanitize_http_url(payload.items[0].get("url"), fallback=self.base_url)
        if not body.strip():
            raise ConnectorParseError(f"{self.source_code} returned empty HTML/XML body")

        block_reason = detect_block_or_error_page(body)
        if block_reason:
            raise ConnectorBlockedError(f"{self.source_code} returned block/maintenance page: {block_reason}")

        if self.source_code == "bse_notices":
            return self._parse_bse_rss(body)

        soup = BeautifulSoup(body, "html.parser")
        parsers = {
            "seci": self._parse_seci,
            "dfccil": self._parse_dfccil,
            "nmcg": self._parse_nmcg,
            "upeida_web": self._parse_upeida_web,
            "recpdcl": self._parse_recpdcl,
            "pfccl": self._parse_pfccl,
            "nhidcl": self._parse_nhidcl,
        }
        fn = parsers.get(self.source_code)
        if fn is None:
            raise ValueError(f"No HTML parser implemented for {self.source_code}")
        return fn(soup, page_url)

    def _safe_href(self, raw_href: str | None, page_url: str) -> str:
        if not raw_href:
            return page_url
        joined = urljoin(page_url, raw_href.strip())
        return sanitize_http_url(joined, fallback=page_url)

    def _dedup_items(self, items: list[IncomingTender]) -> list[IncomingTender]:
        seen: set[str] = set()
        unique: list[IncomingTender] = []
        for item in items:
            if item.original_tender_id in seen or not item.title:
                continue
            seen.add(item.original_tender_id)
            unique.append(item)
        return unique

    def _require_table(self, soup: BeautifulSoup):
        table = soup.find("table")
        if table is None:
            raise ConnectorParseError(f"{self.source_code}: expected tender <table> not found in HTML")
        return table

    def _parse_seci(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        out: list[IncomingTender] = []
        table = self._require_table(soup)
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 7:
                continue
            tender_id = clean_text(tds[1].get_text(" ", strip=True))
            ref_no = clean_text(tds[3].get_text(" ", strip=True)) or clean_text(
                tds[2].get_text(" ", strip=True)
            )
            title = clean_text(tds[4].get_text(" ", strip=True))
            pub_date = clean_text(tds[5].get_text(" ", strip=True))
            close_date = clean_text(tds[6].get_text(" ", strip=True))
            link_el = tr.find("a", href=True)
            href = self._safe_href(link_el["href"] if link_el else None, page_url)
            if not tender_id or not title:
                continue
            out.append(
                IncomingTender(
                    original_tender_id=tender_id,
                    title=title,
                    official_url=href,
                    reference_no=ref_no or None,
                    authority=self.authority_label,
                    raw_publish_date=pub_date or None,
                    raw_closing_date=close_date or None,
                )
            )
        return self._dedup_items(out)

    def _parse_dfccil(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        out: list[IncomingTender] = []
        table = self._require_table(soup)
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue
            tender_name = clean_text(tds[1].get_text(" ", strip=True))
            desc = clean_text(tds[2].get_text(" ", strip=True))
            due_date = clean_text(tds[3].get_text(" ", strip=True))
            link_el = tr.find("a", href=True)
            href = self._safe_href(link_el["href"] if link_el else None, page_url)
            title = desc or tender_name
            if not title:
                continue
            tid = tender_name or _stable_id("DFCCIL", title, href if href != page_url else "")
            out.append(
                IncomingTender(
                    original_tender_id=tid,
                    title=title,
                    official_url=href,
                    reference_no=tender_name or None,
                    authority=self.authority_label,
                    raw_closing_date=due_date or None,
                )
            )
        return self._dedup_items(out)

    def _parse_nmcg(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        out: list[IncomingTender] = []
        table = self._require_table(soup)
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue
            subject = clean_text(tds[1].get_text(" ", strip=True))
            pub_date = clean_text(tds[2].get_text(" ", strip=True))
            expiry_date = clean_text(tds[3].get_text(" ", strip=True))
            link_el = tr.find("a", href=True)
            href = self._safe_href(link_el["href"] if link_el else None, page_url)
            if not subject:
                continue
            tid = _stable_id("NMCG", subject, href)
            out.append(
                IncomingTender(
                    original_tender_id=tid,
                    title=subject,
                    official_url=href,
                    authority=self.authority_label,
                    raw_publish_date=pub_date or None,
                    raw_closing_date=expiry_date or None,
                )
            )
        return self._dedup_items(out)

    def _parse_upeida_web(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        out: list[IncomingTender] = []
        table = self._require_table(soup)
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 3:
                continue
            subject = clean_text(tds[1].get_text(" ", strip=True))
            uploaded_date = clean_text(tds[2].get_text(" ", strip=True))
            link_el = tr.find("a", href=True)
            href = self._safe_href(link_el["href"] if link_el else None, page_url)
            if not subject:
                continue
            tid = _stable_id("UPEIDA_WEB", subject, uploaded_date)
            out.append(
                IncomingTender(
                    original_tender_id=tid,
                    title=subject,
                    official_url=href,
                    authority=self.authority_label,
                    raw_publish_date=uploaded_date or None,
                )
            )
        return self._dedup_items(out)

    def _parse_recpdcl(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        anchors = soup.find_all("a", href=True)
        if not anchors:
            raise ConnectorParseError(f"{self.source_code}: no links found in HTML page")
        out: list[IncomingTender] = []
        for a in anchors:
            href_raw = a["href"].strip()
            if "assets/data/tenders/" not in href_raw.lower() or href_raw.rstrip("/").endswith("#"):
                continue
            href = self._safe_href(href_raw, page_url)
            tr = a.find_parent("tr")
            link_txt = clean_text(a.get_text(" ", strip=True))
            if tr is not None:
                cols = [clean_text(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
                non_empty = [c for c in cols if c and not c.isdigit()]
                title = " | ".join(non_empty) if non_empty else link_txt
            else:
                title = link_txt
            if not title or len(title) < 6:
                title = href_raw.rsplit("/", 1)[-1]
            tid = _stable_id("RECPDCL", href)
            out.append(
                IncomingTender(
                    original_tender_id=tid,
                    title=title,
                    official_url=href,
                    authority=self.authority_label,
                )
            )
        return self._dedup_items(out)

    def _parse_pfccl(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        anchors = soup.find_all("a", href=True)
        if not anchors:
            raise ConnectorParseError(f"{self.source_code}: no links found in HTML page")
        out: list[IncomingTender] = []
        for a in anchors:
            href_raw = a["href"].strip()
            if not any(seg in href_raw.lower() for seg in ("download/", "downloads/")):
                continue
            if "annual-report" in href_raw.lower() or "annual-return" in href_raw.lower():
                continue
            href = self._safe_href(href_raw, page_url)
            link_txt = clean_text(a.get_text(" ", strip=True))
            tr = a.find_parent("tr")
            row_txt = clean_text(tr.get_text(" ", strip=True)) if tr is not None else link_txt
            title = row_txt if len(row_txt) >= len(link_txt) and len(row_txt) <= 300 else link_txt
            if not title or len(title) < 6:
                continue
            tid = _stable_id("PFCCL", href)
            out.append(
                IncomingTender(
                    original_tender_id=tid,
                    title=title,
                    official_url=href,
                    authority=self.authority_label,
                )
            )
        return self._dedup_items(out)

    def _parse_nhidcl(self, soup: BeautifulSoup, page_url: str) -> list[IncomingTender]:
        out: list[IncomingTender] = []
        table = self._require_table(soup)
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 5:
                continue
            title = clean_text(tds[1].get_text(" ", strip=True))
            state = clean_text(tds[2].get_text(" ", strip=True))
            due_date = clean_text(tds[3].get_text(" ", strip=True))
            tender_id = clean_text(tds[4].get_text(" ", strip=True))
            link_el = tr.find("a", href=True)
            href = self._safe_href(link_el["href"] if link_el else None, page_url)
            if not title:
                continue
            tid = tender_id or _stable_id("NHIDCL", title, href if href != page_url else "")
            authority = f"NHIDCL ({state})" if state else self.authority_label
            out.append(
                IncomingTender(
                    original_tender_id=tid,
                    title=title,
                    official_url=href,
                    reference_no=tender_id or None,
                    authority=authority,
                    raw_closing_date=due_date or None,
                )
            )
        return self._dedup_items(out)

    def _parse_bse_rss(self, xml_body: str) -> list[IncomingTender]:
        if len(xml_body.encode("utf-8", errors="ignore")) > _MAX_XML_BYTES:
            raise ConnectorParseError(f"{self.source_code}: RSS XML exceeded size limit")
        out: list[IncomingTender] = []
        try:
            root = ET.fromstring(xml_body)
        except ET.ParseError as exc:
            raise ConnectorParseError(f"{self.source_code}: invalid RSS XML: {exc}") from exc
        if root.tag.lower() not in ("rss", "feed") and root.find(".//channel") is None:
            raise ConnectorParseError(f"{self.source_code}: unexpected XML root <{root.tag}>")
        for item in root.findall(".//item"):
            title = clean_text(item.findtext("title"))
            link = sanitize_http_url(item.findtext("link"), fallback=self.base_url)
            pub_date = clean_text(item.findtext("pubDate"))
            guid = clean_text(item.findtext("guid")) or _stable_id("BSE", title, link)
            if not title:
                continue
            out.append(
                IncomingTender(
                    original_tender_id=guid,
                    title=title,
                    official_url=link,
                    authority=self.authority_label,
                    raw_publish_date=pub_date or None,
                )
            )
        return self._dedup_items(out)
