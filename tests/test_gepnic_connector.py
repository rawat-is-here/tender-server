import json
from pathlib import Path

import httpx

from app.connectors.gepnic import GePNICConnector

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "etenders_orgwise_sample.json"


def test_gepnic_connector_parses_real_etenders_fixture() -> None:
    sample_data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/home/getToken"):
            return httpx.Response(200, text="Server is up")
        if request.url.path.endswith("/home/front-end-latest-active-tenders-orgwise"):
            return httpx.Response(200, json=sample_data)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport)
    connector = GePNICConnector(
        source_code="etenders",
        base_url="https://etenders.gov.in",
        target_organisations=["National Highways Authority of India"],
        page_size=50,
        client=client,
    )

    assert connector.health_check() is True
    raw = connector.fetch_listings()
    tenders = connector.parse_listings(raw)

    assert len(tenders) == 10
    first = tenders[0]
    assert first.original_tender_id == "2026_NHAI_301671_1"
    assert "National Highways Authority of India" in (first.authority or "")
    assert first.official_url.startswith("https://etenders.gov.in/#/FrontEndLatestActiveTendersOrgwise?org=")
    assert first.raw_closing_date == "04-Jan-2027 03:00 PM"
    assert any(p.endswith("/getToken") for p in calls)


def test_gepnic_connector_handles_empty_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/home/getToken"):
            return httpx.Response(200, text="Server is up")
        return httpx.Response(200, json={"frontEndLatestActiveTendersList": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    connector = GePNICConnector(
        source_code="etenders",
        base_url="https://etenders.gov.in",
        target_organisations=["National Highways Authority of India"],
        client=client,
    )
    raw = connector.fetch_listings()
    assert connector.parse_listings(raw) == []
