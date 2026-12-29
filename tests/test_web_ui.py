from base64 import b64encode
from datetime import UTC, datetime, timedelta
from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FilterRule, NotificationLog, Source, TenderFeedback
from app.db.seed import seed_from_configs
from app.db.session import get_db
from app.db.websites_catalog import WEBSITES_CATALOG, apply_selected_websites
from app.ingestion.dedup import IncomingTender, upsert_tender
from app.main import app
from app.notifications.mailer import InMemoryEmailSender
from app.rules.engine import evaluate_and_save_tender, load_ruleset
from app.web.auth import (
    DISPLAY_NAME_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_name_cookie,
    create_session_cookie,
)
from app.web.routes import get_alert_email_sender


def _session_cookies(name: str = "Akash Rawat") -> dict[str, str]:
    return {
        SESSION_COOKIE_NAME: create_session_cookie(name),
        DISPLAY_NAME_COOKIE_NAME: create_name_cookie(name),
    }


def test_web_ui_requires_session_while_health_is_public(db_session: Session, monkeypatch) -> None:
    seed_from_configs(db_session)
    monkeypatch.setattr(settings, "google_client_id", "")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 401
        assert client.get("/sources").status_code == 401
        assert client.get("/alerts").status_code == 401
        assert client.get("/websites").status_code == 401
        assert client.get("/onboarding/sites").status_code == 401
        assert client.get("/", cookies={SESSION_COOKIE_NAME: "bad.token"}).status_code == 401

        # Browser visit without session redirects to splash screen
        browser_resp = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
        assert browser_resp.status_code == 303
        assert browser_resp.headers["location"] == "/welcome"
    finally:
        app.dependency_overrides.clear()


def test_onboarding_splash_name_and_25_websites_dropdown(db_session: Session, monkeypatch) -> None:
    seed_from_configs(db_session)
    monkeypatch.setattr(settings, "google_client_id", "")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)

        # Splash screen shows circular PNC logo, orbiting dot, <=1s redirect, and PNC Tender Portal name
        splash = client.get("/welcome")
        assert splash.status_code == 200
        assert "/static/pnc-logo.png" in splash.text
        assert "PNC Tender Portal" in splash.text
        assert "orbit-dot" in splash.text
        assert "900" in splash.text
        assert client.get("/static/pnc-logo.png").status_code == 200

        # Cannot bypass onboarding name step directly to /onboarding/sites without session
        bypass_sites = client.get("/onboarding/sites", headers={"Accept": "text/html"}, follow_redirects=False)
        assert bypass_sites.status_code == 303
        assert bypass_sites.headers["location"] == "/welcome"

        # Page 1 HTML has no "Page 1" badge and no removed login step
        name_page = client.get("/onboarding/name")
        assert name_page.status_code == 200
        assert "Page 1" not in name_page.text
        assert "Step 1 of 2" in name_page.text
        assert "Authorised Login" not in name_page.text
        assert 'href="/onboarding/login"' not in name_page.text

        # Page 1: User Name -> Next (sets session and goes straight to 25-website selector)
        r_name = client.post(
            "/onboarding/name",
            data={"display_name": "Neeraj Sehra"},
            follow_redirects=False,
        )
        assert r_name.status_code == 303
        assert r_name.headers["location"] == "/onboarding/sites"

        # Step 2: 25-website dropdown (no "Page 3" badge, no yellow priority note box, no blue coverage boxes)
        sites_page = client.get("/onboarding/sites")
        assert sites_page.status_code == 200
        assert "Step 2 of 2" in sites_page.text
        assert "Page 3" not in sites_page.text
        assert "priority sources" not in sites_page.text
        assert 'class="site-tag"' not in sites_page.text
        assert "Live via CPPP" not in sites_page.text
        assert "Live via GeM Bids" not in sites_page.text
        decoded_sites_html = unescape(sites_page.text)
        for site in WEBSITES_CATALOG:
            assert site.name in decoded_sites_html

        # Selecting subset of sites enables only those mapped sources
        save_sites = client.post(
            "/onboarding/sites",
            data={"selected_sites": ["cppp", "dfccil"]},
            follow_redirects=False,
        )
        assert save_sites.status_code == 303
        assert save_sites.headers["location"] == "/"

        etenders = db_session.scalar(select(Source).where(Source.code == "etenders"))
        dfccil = db_session.scalar(select(Source).where(Source.code == "dfccil"))
        seci = db_session.scalar(select(Source).where(Source.code == "seci"))
        assert etenders is not None and etenders.enabled is True
        assert dfccil is not None and dfccil.enabled is True
        assert seci is not None and seci.enabled is True
        assert etenders.poll_interval_mins == 5
        assert seci.poll_interval_mins == 5

        # Dashboard greets user by Page 1 name, renders single inline header nav, and links Websites tab to /websites
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Neeraj Sehra" in dash.text
        assert 'class="nav-links"' not in dash.text
        assert 'class="nav-center-links"' in dash.text
        assert 'class="pill-dock"' not in dash.text
        assert "dot-live" not in dash.text
        assert 'href="/websites"' in dash.text
        assert 'href="/onboarding/sites"' not in dash.text

        # Clicking Websites tab renders the 25-website selector inside the dashboard shell (not onboarding Step 3)
        sites_tab = client.get("/websites")
        assert sites_tab.status_code == 200
        assert "Choose Websites to Monitor (25)" in sites_tab.text
        assert "Procurement Portals" not in sites_tab.text
        assert "Step 3 of 3" not in sites_tab.text
        assert "1. Your Name" not in sites_tab.text
        assert "2. Authorised Login" not in sites_tab.text
        save_tab = client.post(
            "/websites",
            data={"selected_sites": ["cppp", "dfccil"]},
            follow_redirects=False,
        )
        assert save_tab.status_code == 303
        assert save_tab.headers["location"] == "/"

        # Logging out clears the session and redirects to /welcome
        out = client.get("/logout", follow_redirects=False)
        assert out.status_code == 303
        after_logout = client.get("/onboarding/sites", follow_redirects=False)
        assert after_logout.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_web_ui_tenders_feedback_and_rule_reevaluation(db_session: Session) -> None:
    seed_from_configs(db_session)
    source = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert source is not None

    res = upsert_tender(
        db_session,
        source,
        IncomingTender(
            original_tender_id="2026_NHAI_FEE_1",
            title="Engagement of user fee agency for highway toll plaza",
            official_url="https://etenders.gov.in/FrontEndTenderDetailsExternal?tnid=fee1",
            authority="National Highways Authority of India",
            raw_closing_date="28-Dec-2027 03:00 PM",
        ),
    )
    evaluate_and_save_tender(res.tender, load_ruleset(db_session))
    db_session.commit()
    assert res.tender.match_outcome == "VALID"

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        page = client.get("/")
        assert page.status_code == 200
        assert "Engagement of user fee agency" in page.text
        assert "Valid Tenders" in page.text
        assert "Expired Tenders" in page.text
        assert "Showing" in page.text
        assert 'class="overview-bars"' in page.text
        assert 'class="pastel-icon' not in page.text
        assert 'class="hero-search-pill"' not in page.text
        assert 'id="q"' in page.text
        assert "open tender matched automatically" not in page.text
        assert ">Feedback<" not in page.text
        assert ">Tender ID<" in page.text
        assert '<span class="badge b-neutral">2026_NHAI_FEE_1</span>' in page.text
        assert "<code>2026_NHAI_FEE_1</code>" not in page.text
        assert 'class="btn gold"' not in page.text
        assert "National Highways Authority of India &middot;" not in page.text
        assert '<span class="badge b-valid">VALID</span>' in page.text
        assert "Discovery Dashboard" not in page.text
        assert "Real-time classification breakdown" not in page.text

        valid_page = client.get("/?outcome=VALID")
        assert valid_page.status_code == 200
        assert "Engagement of user fee agency" in valid_page.text

        # Submit 1-click feedback
        fb_resp = client.post(
            f"/tenders/{res.tender.id}/feedback",
            data={"verdict": "NOT_RELEVANT", "next_url": "/"},
            follow_redirects=False,
        )
        assert fb_resp.status_code == 303
        fb = db_session.scalar(
            select(TenderFeedback).where(TenderFeedback.tender_id == res.tender.id)
        )
        assert fb is not None and fb.verdict == "NOT_RELEVANT"

        # Sources Health page shows all 25 configured portals + "Recent Fetches", and Pilot Report is completely removed
        src_resp = client.get("/sources")
        assert src_resp.status_code == 200
        assert "Configured Portals (25)" in src_resp.text
        assert "CPPP / Central eProcurement" in src_resp.text
        assert "Rajasthan e-Procurement" not in src_resp.text
        assert "UP e-Procurement Portal" not in src_resp.text
        assert "26. " not in src_resp.text
        assert "Recent Fetches" in src_resp.text
        assert "Recent Polling Runs" not in src_resp.text
        assert "Pilot Report" not in page.text
        assert client.get("/pilot").status_code == 404
        assert client.get("/pilot/export.csv").status_code == 404

        # Smart Checks page has been erased and its nav links removed
        assert client.get("/rules").status_code == 404
        assert 'href="/rules"' not in page.text
        assert "Smart Checks Rules" not in page.text

        # Blank date/number query params from HTML filter form must not 422
        blank_params = client.get(
            "/?source=&outcome=ALL&q=&dept=&include_kw=&exclude_kw="
            "&pub_from=&pub_to=&exp_lt=&closing_days=&amt_min=&amt_max=",
        )
        assert blank_params.status_code == 200
        assert "Engagement of user fee agency" in blank_params.text
        assert 'class="filter-group-acc"' in blank_params.text
        assert 'class="filter-sub-acc"' in blank_params.text
        assert 'name="pub_gt"' not in blank_params.text
        assert 'name="amt_gt"' not in blank_params.text
        assert 'name="amt_lt"' not in blank_params.text

        # Include & Exclude word checks in dashboard filters
        inc_hit = client.get("/?include_kw=highway")
        assert inc_hit.status_code == 200
        assert "Engagement of user fee agency" in inc_hit.text

        inc_miss = client.get("/?include_kw=solar")
        assert inc_miss.status_code == 200
        assert "Engagement of user fee agency" not in inc_miss.text

        exc_hit = client.get("/?exclude_kw=user+fee+agency")
        assert exc_hit.status_code == 200
        assert "Engagement of user fee agency" not in exc_hit.text
    finally:
        app.dependency_overrides.clear()


def test_dashboard_checks_date_expiry_department_amount_and_keywords(db_session: Session) -> None:
    seed_from_configs(db_session)
    nmdc = db_session.scalar(select(Source).where(Source.code == "nmdc"))
    assert nmdc is not None

    now = datetime.now(UTC)
    closing_soon = (now + timedelta(days=3)).strftime("%d-%b-%Y 03:00 PM")
    closing_later = (now + timedelta(days=20)).strftime("%d-%b-%Y 03:00 PM")

    t1 = upsert_tender(
        db_session,
        nmdc,
        IncomingTender(
            original_tender_id="NMDC_CHK_1",
            title="Road widening and culvert construction work",
            official_url="https://nmdcportals.nmdc.co.in/nmdctender",
            authority="NMDC Ltd (DONIMALAI) - Civil Engineering Department",
            raw_publish_date="15-Dec-2026 10:00 AM",
            raw_closing_date=closing_soon,
            estimated_value=7500000.0,
        ),
    )
    t2 = upsert_tender(
        db_session,
        nmdc,
        IncomingTender(
            original_tender_id="NMDC_CHK_2",
            title="Annual consultancy and manpower supply services",
            official_url="https://nmdcportals.nmdc.co.in/nmdctender",
            authority="NMDC Ltd (BAILADILA) - HR Department",
            raw_publish_date="10-Dec-2026 10:00 AM",
            raw_closing_date=closing_later,
            estimated_value=1500000.0,
        ),
    )
    ruleset = load_ruleset(db_session)
    evaluate_and_save_tender(t1.tender, ruleset)
    evaluate_and_save_tender(t2.tender, ruleset)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Announcement date range & From-only (>= date)
        pub_range = client.get("/?pub_from=2026-12-14&pub_to=2026-12-18")
        assert pub_range.status_code == 200
        assert "Road widening" in pub_range.text
        assert "Annual consultancy" not in pub_range.text

        pub_from_only = client.get("/?pub_from=2026-12-13")
        assert pub_from_only.status_code == 200
        assert "Road widening" in pub_from_only.text
        assert "Annual consultancy" not in pub_from_only.text

        # Expiry date less than & closing within X days
        exp_cutoff = (now + timedelta(days=10)).strftime("%Y-%m-%d")
        exp_lt = client.get(f"/?exp_lt={exp_cutoff}")
        assert exp_lt.status_code == 200
        assert "Road widening" in exp_lt.text
        assert "Annual consultancy" not in exp_lt.text

        within_5 = client.get("/?closing_days=5")
        assert within_5.status_code == 200
        assert "Road widening" in within_5.text
        assert "Annual consultancy" not in within_5.text

        # Mutually exclusive check: filling BOTH exp_lt and closing_days shows red marker and blocks combined query
        conflict_resp = client.get(f"/?exp_lt={exp_cutoff}&closing_days=5")
        assert conflict_resp.status_code == 200
        assert "both cannot be filled together" in conflict_resp.text
        assert "Road widening" not in conflict_resp.text
        assert "syncExpiryMutualExclusion" in conflict_resp.text

        # Leaving From blank (only To filled) treats From as -infinity
        pub_to_only = client.get("/?pub_to=2026-12-12")
        assert pub_to_only.status_code == 200
        assert "Annual consultancy" in pub_to_only.text
        assert "Road widening" not in pub_to_only.text

        # Department name searches authority; Search Title / ID searches title/ID only
        dept_resp = client.get("/?dept=Civil+Engineering")
        assert dept_resp.status_code == 200
        assert "Road widening" in dept_resp.text
        assert "Annual consultancy" not in dept_resp.text

        q_dept_miss = client.get("/?q=Civil+Engineering")
        assert q_dept_miss.status_code == 200
        assert "Road widening" not in q_dept_miss.text

        q_id_hit = client.get("/?q=NMDC_CHK_1")
        assert q_id_hit.status_code == 200
        assert "Road widening" in q_id_hit.text

        assert "<th>Amount</th>" not in q_id_hit.text
        assert "Minimum Amount" not in q_id_hit.text

        # Combined include + exclude keyword checks
        kw_combo = client.get("/?include_kw=road,consultancy&exclude_kw=manpower")
        assert kw_combo.status_code == 200
        assert "Road widening" in kw_combo.text
        assert "Annual consultancy" not in kw_combo.text

        # Table search bar: Department dropdown + words across Authority & Tender column
        assert 'class="table-search-bar"' in kw_combo.text
        assert "NMDC Ltd (DONIMALAI) - Civil Engineering Department" in kw_combo.text

        td_only = client.get(
            "/?table_dept=NMDC+Ltd+(DONIMALAI)+-+Civil+Engineering+Department",
        )
        assert td_only.status_code == 200
        assert "Road widening" in td_only.text
        assert "Annual consultancy" not in td_only.text

        tq_words = client.get("/?table_q=DONIMALAI+widening")
        assert tq_words.status_code == 200
        assert "Road widening" in tq_words.text
        assert "Annual consultancy" not in tq_words.text

        tq_combined = client.get(
            "/?table_dept=NMDC+Ltd+(BAILADILA)+-+HR+Department&table_q=consultancy",
        )
        assert tq_combined.status_code == 200
        assert "Annual consultancy" in tq_combined.text
        assert "Road widening" not in tq_combined.text

        td_multi = client.get(
            "/?applied=1&table_dept=NMDC+Ltd+(DONIMALAI)+-+Civil+Engineering+Department"
            "&table_dept=NMDC+Ltd+(BAILADILA)+-+HR+Department",
        )
        assert td_multi.status_code == 200
        assert "Road widening" in td_multi.text
        assert "Annual consultancy" in td_multi.text
        assert "2 Departments" in td_multi.text
    finally:
        app.dependency_overrides.clear()


def test_dashboard_shows_only_selected_websites_not_unselected_cppp_orgs(db_session: Session) -> None:
    seed_from_configs(db_session)
    etenders = db_session.scalar(select(Source).where(Source.code == "etenders"))
    gem = db_session.scalar(select(Source).where(Source.code == "gem"))
    assert etenders is not None and gem is not None

    ruleset = load_ruleset(db_session)
    t_gem = upsert_tender(
        db_session,
        gem,
        IncomingTender(
            original_tender_id="GEM_2026_1",
            title="GeM Highway Barrier Supply",
            official_url="https://bidplus.gem.gov.in/showbidDocument/1",
            authority="Ministry of Road Transports and highways",
            raw_closing_date="28-Dec-2027 03:00 PM",
        ),
    )
    t_nhai = upsert_tender(
        db_session,
        etenders,
        IncomingTender(
            original_tender_id="NHAI_2026_1",
            title="NHAI Four Laning Project",
            official_url="https://etenders.gov.in/FrontEndTenderDetailsExternal?tnid=nhai1",
            authority="National Highways Authority of India||Head Office - NHAI",
            raw_closing_date="28-Dec-2027 03:00 PM",
        ),
    )
    t_aai = upsert_tender(
        db_session,
        etenders,
        IncomingTender(
            original_tender_id="AAI_2026_1",
            title="AAI Runway Resurfacing Work",
            official_url="https://etenders.gov.in/FrontEndTenderDetailsExternal?tnid=aai1",
            authority="Airports Authority of India||Western Region - AAI",
            raw_closing_date="28-Dec-2027 03:00 PM",
        ),
    )
    for item in (t_gem, t_nhai, t_aai):
        evaluate_and_save_tender(item.tender, ruleset)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Select ONLY GeM and NHAI (not CPPP or AAI)
        save = client.post(
            "/websites",
            data={"selected_sites": ["gem", "nhai"]},
            follow_redirects=False,
        )
        assert save.status_code == 303

        dash = client.get("/")
        assert dash.status_code == 200
        assert "GeM Highway Barrier Supply" in dash.text
        assert "NHAI Four Laning Project" in dash.text
        assert "AAI Runway Resurfacing Work" not in dash.text
        assert "Central Public Procurement Portal (CPPP)" not in dash.text
        assert "CPPP / Central eProcurement" not in dash.text
        assert ">NHAI<" in dash.text
        assert ">GeM<" in dash.text
        assert "National Highways Authority of India - Head Office - NHAI" in dash.text

        nhai_only = client.get("/?source=nhai")
        assert nhai_only.status_code == 200
        assert "NHAI Four Laning Project" in nhai_only.text
        assert "GeM Highway Barrier Supply" not in nhai_only.text
    finally:
        app.dependency_overrides.clear()


def test_set_alert_page_saves_filters_and_sends_email(db_session: Session) -> None:
    seed_from_configs(db_session)
    nmdc = db_session.scalar(select(Source).where(Source.code == "nmdc"))
    assert nmdc is not None

    t1 = upsert_tender(
        db_session,
        nmdc,
        IncomingTender(
            original_tender_id="NMDC_ALT_1",
            title="Four laning road construction package",
            official_url="https://nmdcportals.nmdc.co.in/nmdctender",
            authority="NMDC Ltd (DONIMALAI) - Civil Engineering",
            raw_closing_date="28-Dec-2027 03:00 PM",
            estimated_value=9000000.0,
        ),
    )
    t2 = upsert_tender(
        db_session,
        nmdc,
        IncomingTender(
            original_tender_id="NMDC_ALT_2",
            title="Manpower supply for office housekeeping",
            official_url="https://nmdcportals.nmdc.co.in/nmdctender",
            authority="NMDC Ltd (BAILADILA) - HR",
            raw_closing_date="28-Dec-2027 03:00 PM",
            estimated_value=500000.0,
        ),
    )
    ruleset = load_ruleset(db_session)
    evaluate_and_save_tender(t1.tender, ruleset)
    evaluate_and_save_tender(t2.tender, ruleset)
    db_session.commit()

    sender = InMemoryEmailSender()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_alert_email_sender] = lambda: sender
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Nav bar has Set Alert between Websites and Sources Health
        dash = client.get("/")
        assert dash.status_code == 200
        pos_websites = dash.text.index('href="/websites"')
        pos_alerts = dash.text.index('href="/alerts"')
        pos_sources = dash.text.index('href="/sources"')
        assert pos_websites < pos_alerts < pos_sources
        assert "Set Alert" in dash.text

        alerts_get = client.get("/alerts")
        assert alerts_get.status_code == 200
        assert "Set Email Alert" in alerts_get.text
        assert "Matching Tenders Preview" not in alerts_get.text
        assert "Save &amp; Send Alert Email Now" not in alerts_get.text
        assert "Save Alert Filters" in alerts_get.text
        assert 'class="filter-group-acc"' in alerts_get.text

        # Mutual exclusion check applies on Set Alert too
        conflict = client.post(
            "/alerts",
            data={
                "recipients": "neersehra@gmail.com",
                "alerts_enabled": "1",
                "exp_lt": "2026-12-30",
                "closing_days": "5",
            },
        )
        assert conflict.status_code == 400
        assert "both cannot be filled together" in conflict.text

        # Empty recipients when alerts are enabled and .env fallback is empty shows error banner
        initial_alerts = client.get("/alerts")
        assert initial_alerts.status_code == 200
        assert "No recipient email is configured on Set Alert" in initial_alerts.text

        empty_save = client.post(
            "/alerts",
            data={
                "recipients": "",
                "alerts_enabled": "1",
            },
        )
        assert empty_save.status_code == 400
        assert "No EMAIL_RECIPIENTS fallback exists in .env." in empty_save.text

        # Invalid comma-separated recipient email is rejected
        bad_email = client.post(
            "/alerts",
            data={
                "recipients": "neersehra@gmail.com, not-an-email",
                "alerts_enabled": "1",
            },
        )
        assert bad_email.status_code == 400
        assert "Invalid recipient email address: not-an-email" in bad_email.text

        # Save Alert Filters activates 5-min upcoming alerts for multiple comma-separated
        # recipients WITHOUT emailing existing/past tenders immediately.
        save_resp = client.post(
            "/alerts",
            data={
                "recipients": "neersehra@gmail.com, bids@pnc.com",
                "alerts_enabled": "1",
                "include_kw": "road",
                "exclude_kw": "manpower",
            },
        )
        assert save_resp.status_code == 200
        assert "Alert filters saved for neersehra@gmail.com, bids@pnc.com." in save_resp.text
        assert "within 5 minutes" in save_resp.text
        assert len(sender.sent_messages) == 0

        # Saved filters persist when reopening /alerts (without Matching Tenders Preview)
        reloaded = client.get("/alerts")
        assert reloaded.status_code == 200
        assert "Matching Tenders Preview" not in reloaded.text
        assert "neersehra@gmail.com, bids@pnc.com" in reloaded.text
        assert 'value="road"' in reloaded.text
        assert 'value="manpower"' in reloaded.text
        assert "Minimum Amount" not in reloaded.text
    finally:
        app.dependency_overrides.clear()


def test_alerts_page_covers_all_25_portals_even_when_only_three_websites_selected(
    db_session: Session,
) -> None:
    seed_from_configs(db_session)
    apply_selected_websites(db_session, ["gem", "nhai", "morth"])

    etenders_src = db_session.scalar(select(Source).where(Source.code == "etenders"))
    nhidcl_src = db_session.scalar(select(Source).where(Source.code == "nhidcl"))
    assert etenders_src is not None and nhidcl_src is not None
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    ruleset = load_ruleset(db_session)

    nhai_tender = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="NHAI_SEL_1",
            title="Selected portal highway package",
            official_url="https://etenders.gov.in/nhai-1",
            authority="National Highways Authority of India",
            raw_closing_date="28-Dec-2027 04:00 PM",
        ),
        now=now,
    ).tender
    evaluate_and_save_tender(nhai_tender, ruleset, now=now)

    nhidcl_tender = upsert_tender(
        db_session,
        nhidcl_src,
        IncomingTender(
            original_tender_id="NHIDCL_UNSEL_4",
            title="Unselected 4th portal tunnel alert package",
            official_url="https://nhidcl.com/tunnel-4",
            authority="NHIDCL HQ",
            raw_closing_date="30-Dec-2027 04:00 PM",
        ),
        now=now,
    ).tender
    evaluate_and_save_tender(nhidcl_tender, ruleset, now=now)
    db_session.commit()

    sender = InMemoryEmailSender()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_alert_email_sender] = lambda: sender
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Dashboard only showcases the 3 selected websites
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Selected portal highway package" in dash.text
        assert "Unselected 4th portal tunnel alert package" not in dash.text

        # Set Alert covers all 25 portals (including the 4th unselected portal) without preview table
        alerts_get = client.get("/alerts")
        assert alerts_get.status_code == 200
        assert "All 25 Portals" in alerts_get.text
        assert "Matching Tenders Preview" not in alerts_get.text

        save_resp = client.post(
            "/alerts",
            data={
                "recipients": "neersehra@gmail.com, alerts@pnc.com",
                "alerts_enabled": "1",
            },
        )
        assert save_resp.status_code == 200
        assert "Alert filters saved for neersehra@gmail.com, alerts@pnc.com." in save_resp.text
        # Existing/past tenders are NOT bulk-emailed on save; only newly discovered tenders fire.
        assert len(sender.sent_messages) == 0
    finally:
        app.dependency_overrides.clear()


def test_alerts_page_status_message_reflects_selected_portal_scope(
    db_session: Session,
) -> None:
    seed_from_configs(db_session)
    sender = InMemoryEmailSender()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_alert_email_sender] = lambda: sender
    try:
        client = TestClient(app, cookies=_session_cookies())

        all_resp = client.post(
            "/alerts",
            data={
                "recipients": "alerts@pnc.com",
                "alerts_enabled": "1",
                "source": "",
            },
        )
        assert all_resp.status_code == 200
        assert (
            "Alert filters saved for alerts@pnc.com. "
            "New matching tenders across all 25 portals will be emailed within 5 minutes of discovery."
        ) in all_resp.text

        single_resp = client.post(
            "/alerts",
            data={
                "recipients": "alerts@pnc.com",
                "alerts_enabled": "1",
                "source": "nhai",
            },
        )
        assert single_resp.status_code == 200
        assert (
            "Alert filters saved for alerts@pnc.com. "
            "New matching tenders from NHAI will be emailed within 5 minutes of discovery."
        ) in single_resp.text

        two_resp = client.post(
            "/alerts",
            data={
                "recipients": "alerts@pnc.com",
                "alerts_enabled": "1",
                "source": ["nhai", "morth"],
            },
        )
        assert two_resp.status_code == 200
        assert (
            "Alert filters saved for alerts@pnc.com. "
            "New matching tenders from NHAI and MoRTH will be emailed within 5 minutes of discovery."
        ) in two_resp.text

        many_resp = client.post(
            "/alerts",
            data={
                "recipients": "alerts@pnc.com",
                "alerts_enabled": "1",
                "source": ["nhai", "morth", "gem", "nhidcl"],
            },
        )
        assert many_resp.status_code == 200
        assert (
            "Alert filters saved for alerts@pnc.com. "
            "New matching tenders across 4 selected portals (NHAI, MoRTH, GeM, +1 more) will be emailed within 5 minutes of discovery."
        ) in many_resp.text
    finally:
        app.dependency_overrides.clear()


def test_multi_portal_filter_on_tenders_feed_and_alert_matching(
    db_session: Session,
) -> None:
    from app.db.tender_filters import TenderFilterCriteria, matches_alert_criteria
    from app.db.websites_catalog import WEBSITES_CATALOG

    seed_from_configs(db_session)
    apply_selected_websites(db_session, ["nhai", "morth", "gem"])

    etenders_src = db_session.scalar(select(Source).where(Source.code == "etenders"))
    gem_src = db_session.scalar(select(Source).where(Source.code == "gem"))
    assert etenders_src is not None and gem_src is not None

    now = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)
    ruleset = load_ruleset(db_session)

    t_nhai = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="NHAI_MP_1",
            title="NHAI Multi Portal Package",
            official_url="https://etenders.gov.in/nhai-mp-1",
            authority="National Highways Authority of India",
            raw_closing_date="28-Dec-2027 04:00 PM",
        ),
        now=now,
    ).tender
    t_morth = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="MORTH_MP_1",
            title="MoRTH Multi Portal Package",
            official_url="https://etenders.gov.in/morth-mp-1",
            authority="Ministry of Road Transport and Highways",
            raw_closing_date="28-Dec-2027 04:00 PM",
        ),
        now=now,
    ).tender
    t_gem = upsert_tender(
        db_session,
        gem_src,
        IncomingTender(
            original_tender_id="GEM_MP_1",
            title="GeM Multi Portal Package",
            official_url="https://bidplus.gem.gov.in/gem-mp-1",
            authority="Ministry of Road Transport",
            raw_closing_date="28-Dec-2027 04:00 PM",
        ),
        now=now,
    ).tender
    for t in (t_nhai, t_morth, t_gem):
        evaluate_and_save_tender(t, ruleset, now=now)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())
        resp = client.get("/?applied=1&source=nhai&source=gem")
        assert resp.status_code == 200
        assert "NHAI Multi Portal Package" in resp.text
        assert "GeM Multi Portal Package" in resp.text
        assert "MoRTH Multi Portal Package" not in resp.text
        assert 'value="nhai" checked' in resp.text
        assert 'value="gem" checked' in resp.text
    finally:
        app.dependency_overrides.clear()

    multi_criteria = TenderFilterCriteria(source="nhai,gem")
    all_sites = list(WEBSITES_CATALOG)
    assert matches_alert_criteria(t_nhai, "etenders", all_sites, multi_criteria, now=now) is True
    assert matches_alert_criteria(t_gem, "gem", all_sites, multi_criteria, now=now) is True
    assert matches_alert_criteria(t_morth, "etenders", all_sites, multi_criteria, now=now) is False


def test_newly_expired_valid_tenders_count_as_expired_until_include_expired(
    db_session: Session,
) -> None:
    from app.db.tender_filters import TenderFilterCriteria, count_filtered_outcomes
    from app.db.websites_catalog import get_selected_websites

    seed_from_configs(db_session)
    apply_selected_websites(db_session, ["nhai"])
    etenders_src = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert etenders_src is not None

    eval_time = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    ruleset = load_ruleset(db_session)

    active_t = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="NHAI_ACT_1",
            title="Active NHAI highway package",
            official_url="https://etenders.gov.in/act-1",
            authority="National Highways Authority of India",
            raw_closing_date="28-Dec-2027 04:00 PM",
        ),
        now=eval_time,
    ).tender
    evaluate_and_save_tender(active_t, ruleset, now=eval_time)

    # Was active when evaluated on Dec 18, but expired by Dec 29
    newly_expired_t = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="NHAI_NEWEXP_1",
            title="Newly expired NHAI highway package",
            official_url="https://etenders.gov.in/newexp-1",
            authority="National Highways Authority of India",
            raw_closing_date="25-Dec-2026 04:00 PM",
        ),
        now=eval_time,
    ).tender
    evaluate_and_save_tender(newly_expired_t, ruleset, now=eval_time)
    assert newly_expired_t.match_outcome == "VALID"
    db_session.commit()

    check_time = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    selected = get_selected_websites(db_session)

    counts_default = count_filtered_outcomes(
        db_session, selected, TenderFilterCriteria(include_expired=False), now=check_time
    )
    assert counts_default == {"VALID": 1, "EXPIRED": 1}

    counts_kw = count_filtered_outcomes(
        db_session,
        selected,
        TenderFilterCriteria(include_expired=False, include_kw="highway"),
        now=check_time,
    )
    assert counts_kw == {"VALID": 1, "EXPIRED": 1}

    counts_with_exp = count_filtered_outcomes(
        db_session, selected, TenderFilterCriteria(include_expired=True), now=check_time
    )
    assert counts_with_exp == {"VALID": 2, "EXPIRED": 0}

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())
        expired_page = client.get("/?applied=1&outcome=EXPIRED")
        assert expired_page.status_code == 200
        assert "Newly expired NHAI highway package" in expired_page.text
        assert '<span class="badge b-expired">EXPIRED</span>' in expired_page.text
        db_session.refresh(newly_expired_t)
        assert newly_expired_t.match_outcome == "EXPIRED"
    finally:
        app.dependency_overrides.clear()


def test_include_expired_updates_expired_and_valid_counts(db_session: Session) -> None:
    seed_from_configs(db_session)
    apply_selected_websites(db_session, ["nhai"])
    etenders_src = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert etenders_src is not None
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    ruleset = load_ruleset(db_session)

    open_tender = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="NHAI_OPEN_1",
            title="Open NHAI highway tender",
            official_url="https://etenders.gov.in/open-1",
            authority="National Highways Authority of India",
            raw_closing_date="28-Dec-2027 04:00 PM",
        ),
        now=now,
    ).tender
    evaluate_and_save_tender(open_tender, ruleset, now=now)

    expired_tender = upsert_tender(
        db_session,
        etenders_src,
        IncomingTender(
            original_tender_id="NHAI_EXP_1",
            title="Expired NHAI highway tender",
            official_url="https://etenders.gov.in/exp-1",
            authority="National Highways Authority of India",
            raw_closing_date="10-Dec-2025 04:00 PM",
        ),
        now=now,
    ).tender
    evaluate_and_save_tender(expired_tender, ruleset, now=now)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Without include_expired: 1 valid, 1 expired
        default_resp = client.get("/")
        assert default_resp.status_code == 200
        assert "Open NHAI highway tender" in default_resp.text
        assert "Expired NHAI highway tender" not in default_resp.text
        assert '<div class="overview-bar-num">1</div>\n          <div class="overview-bar-label">Valid Tenders</div>' in default_resp.text
        assert '<div class="overview-bar-num">1</div>\n          <div class="overview-bar-label">Expired Tenders</div>' in default_resp.text

        # Filtering by outcome=EXPIRED must display the expired tenders shown in the card
        expired_resp = client.get("/?outcome=EXPIRED")
        assert expired_resp.status_code == 200
        assert "Expired NHAI highway tender" in expired_resp.text
        assert "Open NHAI highway tender" not in expired_resp.text

        # With include_expired=1: expired tender is included -> 2 valid, 0 expired
        exp_resp = client.get("/?include_expired=1")
        assert exp_resp.status_code == 200
        assert "Open NHAI highway tender" in exp_resp.text
        assert "Expired NHAI highway tender" in exp_resp.text
        assert '<div class="overview-bar-num">2</div>\n          <div class="overview-bar-label">Valid Tenders</div>' in exp_resp.text
        assert '<div class="overview-bar-num">0</div>\n          <div class="overview-bar-label">Expired Tenders</div>' in exp_resp.text
    finally:
        app.dependency_overrides.clear()


def test_discovered_tenders_batch_size_dropdown_and_pagination(db_session: Session) -> None:
    seed_from_configs(db_session)
    apply_selected_websites(db_session, ["nhai"])
    etenders_src = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert etenders_src is not None
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    ruleset = load_ruleset(db_session)

    for idx in range(1, 56):
        t = upsert_tender(
            db_session,
            etenders_src,
            IncomingTender(
                original_tender_id=f"NHAI_BATCH_{idx:03d}",
                title=f"Highway batch tender #{idx:03d}",
                official_url=f"https://etenders.gov.in/batch-{idx}",
                authority="National Highways Authority of India",
                raw_closing_date="28-Dec-2027 04:00 PM",
            ),
            now=now,
        ).tender
        evaluate_and_save_tender(t, ruleset, now=now)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Default batch size 50: page 1 has 50 rows, page 2 has 5 rows
        p1 = client.get("/")
        assert p1.status_code == 200
        assert "Show 100" in p1.text
        assert "Show 150" in p1.text
        assert "Showing <strong>1&ndash;50</strong> of <strong>55</strong> tenders" in p1.text
        assert "Page <strong>1</strong> of <strong>2</strong>" in p1.text
        assert "per_page=50&amp;page=2" in p1.text

        p2 = client.get("/?per_page=50&page=2")
        assert p2.status_code == 200
        assert "Showing <strong>51&ndash;55</strong> of <strong>55</strong> tenders" in p2.text
        assert "Page <strong>2</strong> of <strong>2</strong>" in p2.text

        # Switching batch size to 100 fits all 55 on page 1
        p100 = client.get("/?per_page=100")
        assert p100.status_code == 200
        assert "Showing <strong>1&ndash;55</strong> of <strong>55</strong> tenders" in p100.text
        assert "Page <strong>1</strong> of <strong>1</strong>" in p100.text
    finally:
        app.dependency_overrides.clear()


def test_navbar_bell_icon_and_notification_center_lists_recent_tenders(db_session: Session) -> None:
    seed_from_configs(db_session)
    maha_src = db_session.scalar(select(Source).where(Source.code == "maha"))
    up_src = db_session.scalar(select(Source).where(Source.code == "up"))
    gem_src = db_session.scalar(select(Source).where(Source.code == "gem"))
    assert maha_src is not None and up_src is not None and gem_src is not None
    now = datetime.now(UTC)
    from app.ingestion.normalize import IST

    def _ist_str(dt_utc: datetime) -> str:
        return dt_utc.astimezone(IST).strftime("%d-%b-%Y %I:%M %p")

    upsert_tender(
        db_session,
        maha_src,
        IncomingTender(
            original_tender_id="2026_CEPWD_OLD_18H",
            title="Tender discovered 18 hours ago",
            official_url="https://mahatenders.gov.in/#/FrontEndLatestActiveTendersOrgwise?org=PWD",
            authority="Public Works Department Mantralaya",
            raw_publish_date=_ist_str(now - timedelta(hours=18)),
            raw_closing_date="28-Dec-2027 06:00 PM",
        ),
        now=now - timedelta(hours=18),
    )
    # Older Dec tender sliding into page 3 just now must NOT appear in Notification Center
    upsert_tender(
        db_session,
        maha_src,
        IncomingTender(
            original_tender_id="2026_CEPWD_SLIDE_OLD",
            title="Old published tender discovered late",
            official_url="https://mahatenders.gov.in/#/FrontEndLatestActiveTendersOrgwise?org=PWD",
            authority="Public Works Department Mantralaya",
            raw_publish_date=_ist_str(now - timedelta(days=3)),
            raw_closing_date="28-Dec-2027 06:00 PM",
        ),
        now=now - timedelta(minutes=15),
    )
    upsert_tender(
        db_session,
        maha_src,
        IncomingTender(
            original_tender_id="2026_CEPWD_608494_11",
            title="Repair and strengthening work of Anganwadi building Ramgarh-1",
            official_url="https://mahatenders.gov.in/#/FrontEndLatestActiveTendersOrgwise?org=PWD",
            authority="Public Works Department Mantralaya",
            raw_publish_date=_ist_str(now - timedelta(hours=4)),
            raw_closing_date="21-Dec-2027 06:00 PM",
        ),
        now=now - timedelta(hours=4),
    )
    upsert_tender(
        db_session,
        up_src,
        IncomingTender(
            original_tender_id="2026_CEAGR_1220765_1",
            title="Special Repair Work at Ganga Expressway Package",
            official_url="https://etender.up.nic.in/#/FrontEndLatestActiveTendersOrgwise?org=U.P.%20Expressways%20Industrial%20Development%20Authority",
            authority="U.P. Expressways Industrial Development Authority",
            raw_publish_date=_ist_str(now - timedelta(minutes=30)),
            raw_closing_date="22-Dec-2027 12:00 PM",
        ),
        now=now - timedelta(minutes=30),
    )
    # Regular GeM bid with future start date displays "Starts:" instead of "Announced:"
    upsert_tender(
        db_session,
        gem_src,
        IncomingTender(
            original_tender_id="GEM/2026/B/8419999",
            title="Highway Lighting Supply Package",
            official_url="https://bidplus.gem.gov.in/showbidDocument/8419999",
            authority="GeM Buyer",
            raw_publish_date=(now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            raw_closing_date="25-Dec-2027 05:00 PM",
        ),
        now=now - timedelta(minutes=10),
    )
    # Any previously stored GeM Reverse Bid (GEM/.../R/...) must stay hidden from Tenders Feed and Notification Center
    upsert_tender(
        db_session,
        gem_src,
        IncomingTender(
            original_tender_id="GEM/2026/R/791958",
            title="Reverse Auction Highway Lighting Package",
            official_url="https://bidplus.gem.gov.in/showbidDocument/791958",
            authority="GeM Buyer",
            raw_publish_date=(now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            raw_closing_date="25-Dec-2027 05:00 PM",
        ),
        now=now - timedelta(minutes=10),
    )
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies("Neeraj Sehra"))
        dash = client.get("/")
        assert dash.status_code == 200
        assert "GEM/2026/B/8419999" in dash.text
        assert "2026_CEPWD_608494_11" in dash.text
        assert "2026_CEAGR_1220765_1" in dash.text
        assert "GEM/2026/R/791958" not in dash.text
        # Bell icon is to the left of user's name in .nav-right
        pos_bell = dash.text.index('href="/notifications"')
        pos_user = dash.text.index('class="user-pill"')
        assert pos_bell < pos_user

        # Default window is Last 12 hours
        notif = client.get("/notifications")
        assert notif.status_code == 200
        assert "Notification Center" in notif.text
        assert "Last 12 Hours" in notif.text
        assert '<option value="12" selected>' in notif.text
        assert "Last 1 hour" in notif.text
        assert "Last 5 hours" in notif.text
        assert "Last 24 hours" in notif.text
        assert "<th>Amount</th>" not in notif.text
        assert "2026_CEPWD_608494_11" in notif.text
        assert "2026_CEAGR_1220765_1" in notif.text
        assert "GEM/2026/B/8419999" in notif.text
        assert "GEM/2026/R/791958" not in notif.text
        assert "Starts:" in notif.text
        assert "2026_CEPWD_OLD_18H" not in notif.text
        assert "2026_CEPWD_SLIDE_OLD" not in notif.text

        # Last 1 hour shows only the 30-min-old UP tender & 10-min-old GeM regular bid
        notif_1h = client.get("/notifications?hours=1")
        assert notif_1h.status_code == 200
        assert "2026_CEAGR_1220765_1" in notif_1h.text
        assert "GEM/2026/B/8419999" in notif_1h.text
        assert "GEM/2026/R/791958" not in notif_1h.text
        assert "2026_CEPWD_608494_11" not in notif_1h.text
        assert "2026_CEPWD_SLIDE_OLD" not in notif_1h.text

        # Last 24 hours includes the 18-hour-old tender too, still excluding the 3-day-old back-rank tender
        notif_24h = client.get("/notifications?hours=24")
        assert notif_24h.status_code == 200
        assert "2026_CEPWD_OLD_18H" in notif_24h.text
        assert "2026_CEPWD_SLIDE_OLD" not in notif_24h.text
    finally:
        app.dependency_overrides.clear()


def test_emails_sent_page_lists_history_filters_and_requires_auth(db_session: Session, monkeypatch) -> None:
    seed_from_configs(db_session)
    monkeypatch.setattr(settings, "google_client_id", "")
    up_src = db_session.scalar(select(Source).where(Source.code == "up"))
    assert up_src is not None
    now = datetime(2026, 12, 19, 6, 0, tzinfo=UTC)

    tender = upsert_tender(
        db_session,
        up_src,
        IncomingTender(
            original_tender_id="2026_UP_EMAIL_1",
            title="Six laning of expressway corridor in UP",
            official_url="https://etender.up.nic.in/#/FrontEndLatestActiveTendersOrgwise",
            authority="UPEIDA Lucknow",
            raw_closing_date="28-Dec-2026 04:00 PM",
        ),
        now=now,
    ).tender

    db_session.add(
        NotificationLog(
            tender_id=tender.id,
            alert_type="INSTANT_NEW",
            recipient="neersehra@gmail.com",
            idempotency_key="INSTANT_NEW:1:neersehra@gmail.com",
            status="SENT",
            sent_at=now,
            created_at=now,
        )
    )
    db_session.add(
        NotificationLog(
            tender_id=None,
            alert_type="DAILY_DIGEST",
            recipient="bids@pncinfratech.com",
            idempotency_key="DAILY_DIGEST:2026-12-19:bids@pncinfratech.com",
            status="FAILED",
            error_message="SMTP timeout",
            created_at=now - timedelta(minutes=10),
        )
    )
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        anon = TestClient(app)
        assert anon.get("/emails", follow_redirects=False).status_code == 401
        unauth = anon.get("/emails", headers={"Accept": "text/html"}, follow_redirects=False)
        assert unauth.status_code == 303
        assert unauth.headers["location"] == "/welcome"

        client = TestClient(app, cookies=_session_cookies("Akash Rawat"))
        dash = client.get("/")
        assert dash.status_code == 200
        assert 'href="/emails"' in dash.text
        assert "Emails Sent" in dash.text

        page = client.get("/emails")
        assert page.status_code == 200
        assert "No recipient email is configured on Set Alert" in page.text
        assert 'href="/alerts"' in page.text
        assert "Emails Sent" in page.text
        assert "neersehra@gmail.com" in page.text
        assert "bids@pncinfratech.com" in page.text
        assert "Six laning of expressway corridor in UP" in page.text
        assert "2026_UP_EMAIL_1" in page.text
        assert "SMTP timeout" in page.text

        sent_only = client.get("/emails?status=SENT")
        assert sent_only.status_code == 200
        assert "neersehra@gmail.com" in sent_only.text
        assert "bids@pncinfratech.com" not in sent_only.text

        failed_only = client.get("/emails?status=FAILED")
        assert failed_only.status_code == 200
        assert "bids@pncinfratech.com" in failed_only.text
        assert "neersehra@gmail.com" not in failed_only.text

        q_hit = client.get("/emails?q=expressway")
        assert q_hit.status_code == 200
        assert "Six laning of expressway corridor in UP" in q_hit.text
        assert "bids@pncinfratech.com" not in q_hit.text
        assert 'class="page-btn is-active"' in page.text
        assert "page-num" not in page.text
    finally:
        app.dependency_overrides.clear()


def test_tenders_feed_filters_persist_and_overview_updates_dynamically(db_session: Session) -> None:
    seed_from_configs(db_session)
    apply_selected_websites(db_session, ["nhai"])
    etenders_src = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert etenders_src is not None
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    ruleset = load_ruleset(db_session)

    for tid, title, closing in [
        ("NHAI_DYN_1", "Road widening package NH-44", "28-Dec-2027 04:00 PM"),
        ("NHAI_DYN_2", "Airport terminal consultancy", "28-Dec-2027 04:00 PM"),
        ("NHAI_DYN_EXP", "Expired road culvert package", "10-Dec-2025 04:00 PM"),
    ]:
        t = upsert_tender(
            db_session,
            etenders_src,
            IncomingTender(
                original_tender_id=tid,
                title=title,
                official_url=f"https://etenders.gov.in/{tid}",
                authority="National Highways Authority of India",
                raw_closing_date=closing,
            ),
            now=now,
        ).tender
        evaluate_and_save_tender(t, ruleset, now=now)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Unfiltered: 2 valid, 1 expired, 2 showing
        unfiltered = client.get("/")
        assert unfiltered.status_code == 200
        assert '<div class="overview-bar-num">2</div>\n          <div class="overview-bar-label">Valid Tenders</div>' in unfiltered.text
        assert '<div class="overview-bar-num">1</div>\n          <div class="overview-bar-label">Expired Tenders</div>' in unfiltered.text
        assert '<div class="overview-bar-num">2</div>\n          <div class="overview-bar-label">Showing</div>' in unfiltered.text

        # Applying filter include_kw=road&include_expired=1 dynamically updates overview (2 valid, 0 expired, 2 showing)
        filtered = client.get("/?applied=1&include_kw=road&include_expired=1")
        assert filtered.status_code == 200
        assert "Road widening package NH-44" in filtered.text
        assert "Expired road culvert package" in filtered.text
        assert "Airport terminal consultancy" not in filtered.text
        assert '<div class="overview-bar-num">2</div>\n          <div class="overview-bar-label">Valid Tenders</div>' in filtered.text
        assert '<div class="overview-bar-num">0</div>\n          <div class="overview-bar-label">Expired Tenders</div>' in filtered.text
        assert '<div class="overview-bar-num">2</div>\n          <div class="overview-bar-label">Showing</div>' in filtered.text

        # Navigating to Set Alert or Emails Sent and returning to "/" preserves the applied filters
        assert client.get("/alerts").status_code == 200
        assert client.get("/emails").status_code == 200
        returned = client.get("/")
        assert returned.status_code == 200
        assert "Road widening package NH-44" in returned.text
        assert "Expired road culvert package" in returned.text
        assert "Airport terminal consultancy" not in returned.text
        assert 'name="include_expired" value="1" checked' in returned.text

        # Clicking Reset clears saved filters and restores unfiltered defaults
        reset_resp = client.get("/?reset=1", follow_redirects=True)
        assert reset_resp.status_code == 200
        assert "Airport terminal consultancy" in reset_resp.text
        assert "Expired road culvert package" not in reset_resp.text
        assert '<div class="overview-bar-num">1</div>\n          <div class="overview-bar-label">Expired Tenders</div>' in reset_resp.text
    finally:
        app.dependency_overrides.clear()
