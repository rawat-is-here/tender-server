import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.registry import build_connector_for_source
from app.db.models import Source
from app.db.seed import seed_from_configs
from app.ingestion.normalize import parse_indian_datetime

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.mark.parametrize("portal_code", ["coalindia", "ntpc"])
def test_new_gepnic_portals_parse_saved_fixtures(db_session: Session, portal_code: str) -> None:
    seed_from_configs(db_session)
    source = db_session.scalar(select(Source).where(Source.code == portal_code))
    assert source is not None

    sample = json.loads((FIXTURES_DIR / f"{portal_code}_orgwise_sample.json").read_text(encoding="utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/home/getToken"):
            return httpx.Response(200, text="Server is up")
        return httpx.Response(200, json=sample)

    connector = build_connector_for_source(
        source,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    items = connector.parse_listings(connector.fetch_listings())
    assert len(items) == 10
    assert all(item.official_url.startswith(source.base_url) for item in items)


@pytest.mark.parametrize(
    ("portal_code", "fixture_name"),
    [
        ("seci", "seci.html"),
        ("dfccil", "dfccil.html"),
        ("nmcg", "nmcg.html"),
        ("upeida_web", "upeida_web.html"),
        ("recpdcl", "recpdcl.html"),
        ("pfccl", "pfccl.html"),
        ("bse_notices", "bse_notices.xml"),
        ("nhidcl", "nhidcl.html"),
    ],
)
def test_html_and_rss_connectors_parse_saved_fixtures(
    db_session: Session,
    portal_code: str,
    fixture_name: str,
) -> None:
    seed_from_configs(db_session)
    source = db_session.scalar(select(Source).where(Source.code == portal_code))
    assert source is not None

    body = (FIXTURES_DIR / fixture_name).read_text(encoding="utf-8")
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, text=body))
    )
    connector = build_connector_for_source(source, client=client)
    assert connector.health_check() is True
    items = connector.parse_listings(connector.fetch_listings())
    assert len(items) >= 5
    assert all(item.official_url.startswith("http") for item in items)
    assert all(item.original_tender_id and item.title for item in items)


def test_parse_indian_datetime_handles_dfccil_24h_with_pm_and_rss() -> None:
    # 18/01/2027 15:00 IST == 09:30 UTC
    dt_dfccil = parse_indian_datetime("18/01/2027 15:00 PM")
    assert dt_dfccil == datetime(2027, 1, 18, 9, 30, tzinfo=UTC)

    dt_rss = parse_indian_datetime("Fri, 18 Dec 2026 11:17:48 GMT")
    assert dt_rss == datetime(2026, 12, 18, 11, 17, 48, tzinfo=UTC)

    dt_nhidcl = parse_indian_datetime("12-01-2027 15:00:00")
    assert dt_nhidcl == datetime(2027, 1, 12, 9, 30, tzinfo=UTC)


def test_gem_and_nmdc_connectors_parse_saved_fixtures(db_session: Session) -> None:
    seed_from_configs(db_session)

    gem_src = db_session.scalar(select(Source).where(Source.code == "gem"))
    nmdc_src = db_session.scalar(select(Source).where(Source.code == "nmdc"))
    assert gem_src is not None and nmdc_src is not None

    gem_data = json.loads((FIXTURES_DIR / "gem_sample.json").read_text(encoding="utf-8"))
    gem_conn = build_connector_for_source(
        gem_src,
        max_pages_per_org=1,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text="<html></html>")
                if req.url.path.endswith("/all-bids")
                else httpx.Response(200, json=gem_data)
            )
        ),
    )
    gem_items = gem_conn.parse_listings(gem_conn.fetch_listings())
    # gem_sample.json has 8 Reverse Bids (GEM/.../R/..., b_bid_type=2) and 2 regular Bids (GEM/.../B/...)
    assert len(gem_items) == 2
    assert all(item.original_tender_id.startswith("GEM/2026/B/") for item in gem_items)
    assert all("/R/" not in item.original_tender_id for item in gem_items)
    assert gem_items[0].official_url.startswith("https://bidplus.gem.gov.in/showbidDocument/")

    nmdc_data = json.loads((FIXTURES_DIR / "nmdc_sample.json").read_text(encoding="utf-8"))
    nmdc_conn = build_connector_for_source(
        nmdc_src,
        max_pages_per_org=1,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text="<html></html>")
                if req.url.path.endswith("/nmdctender")
                else httpx.Response(200, json=nmdc_data)
            )
        ),
    )
    nmdc_items = nmdc_conn.parse_listings(nmdc_conn.fetch_listings())
    assert len(nmdc_items) == 20
    assert nmdc_items[0].original_tender_id.startswith("NMDC/")
