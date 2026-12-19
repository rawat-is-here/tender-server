import httpx

from app.config import settings
from app.connectors.base import BaseConnector
from app.connectors.gem import GeMBidsConnector
from app.connectors.gepnic import GePNICConnector
from app.connectors.html_sites import HtmlListingConnector
from app.connectors.nmdc import NMDCConnector
from app.db.models import Source

GEPNIC_PORTAL_CODES = {"etenders", "up", "maha", "mp", "raj", "coalindia", "ntpc"}
HTML_PORTAL_CODES = {
    "seci",
    "dfccil",
    "nmcg",
    "upeida_web",
    "recpdcl",
    "pfccl",
    "bse_notices",
    "nhidcl",
}


def build_connector_for_source(
    source: Source,
    *,
    max_pages_per_org: int = 3,
    timeout_seconds: int | None = None,
    client: httpx.Client | None = None,
) -> BaseConnector:
    """Instantiate the appropriate portal connector for a configured Source."""
    timeout = timeout_seconds or settings.request_timeout_seconds
    if source.code in GEPNIC_PORTAL_CODES:
        return GePNICConnector(
            source_code=source.code,
            base_url=source.base_url,
            target_organisations=list(source.target_organisations or []),
            timeout_seconds=timeout,
            max_pages_per_org=max_pages_per_org,
            client=client,
        )
    if source.code in HTML_PORTAL_CODES:
        return HtmlListingConnector(
            source_code=source.code,
            base_url=source.base_url,
            authority_label=source.name,
            timeout_seconds=timeout,
            client=client,
        )
    if source.code == "gem":
        terms = list(source.target_organisations or []) or None
        pages = max_pages_per_org if terms else max(max_pages_per_org, 10)
        return GeMBidsConnector(
            source_code=source.code,
            base_url=source.base_url,
            search_terms=terms,
            max_pages_per_term=pages,
            timeout_seconds=timeout,
            client=client,
        )
    if source.code == "nmdc":
        return NMDCConnector(
            source_code=source.code,
            base_url=source.base_url,
            max_pages=max_pages_per_org,
            timeout_seconds=timeout,
            client=client,
        )
    raise ValueError(f"Unsupported portal source code: {source.code}")
