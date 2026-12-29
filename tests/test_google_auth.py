from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.connectors.base import BaseConnector
from app.db.models import NotificationLog, Source, User
from app.db.seed import seed_from_configs
from app.db.session import get_db
from app.db.users import upsert_google_user
from app.ingestion.dedup import IncomingTender
from app.ingestion.pipeline import run_source_poll
from app.main import app
from app.notifications.mailer import InMemoryEmailSender
from app.web.auth import (
    DISPLAY_NAME_COOKIE_NAME,
    OAUTH_STATE_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    GoogleUserInfo,
    create_name_cookie,
    create_session_cookie,
)


class _StubMultiConnector(BaseConnector):
    def __init__(self, source_code: str, items: list[IncomingTender]) -> None:
        self._source_code = source_code
        self._items = items

    def fetch_listings(self) -> list[IncomingTender]:
        return self._items

    def parse_listings(self, raw_payload: object) -> list[IncomingTender]:
        return list(raw_payload)  # type: ignore[arg-type]

    def health_check(self) -> bool:
        return True


def _user_cookies(user: User) -> dict[str, str]:
    return {
        SESSION_COOKIE_NAME: create_session_cookie(user.display_name, user_id=user.id),
        DISPLAY_NAME_COOKIE_NAME: create_name_cookie(user.display_name),
    }


def test_login_page_and_google_oauth_start_behavior(
    db_session: Session,
    monkeypatch,
) -> None:
    seed_from_configs(db_session)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        monkeypatch.setattr(settings, "google_client_id", "")
        monkeypatch.setattr(settings, "google_client_secret", "")
        client = TestClient(app)

        login_resp = client.get("/login")
        assert login_resp.status_code == 200
        assert "Sign in to PNC Tender Portal" in login_resp.text
        assert "Continue with Google" in login_resp.text
        assert 'class="google-signin-btn"' in login_resp.text
        assert "/static/pnc-logo.png" in login_resp.text
        assert "Google Sign-In" not in login_resp.text
        assert "25 central, PSU" not in login_resp.text
        assert "Access your personalized tender watchlist" not in login_resp.text
        assert "Google OAuth is not configured yet" in login_resp.text

        unconfigured_start = client.get("/auth/google/start", follow_redirects=False)
        assert unconfigured_start.status_code == 303
        assert unconfigured_start.headers["location"].startswith("/login?error=")

        # When configured, browser redirect goes to /login and /auth/google/start redirects to Google
        monkeypatch.setattr(settings, "google_client_id", "test-client-id.apps.googleusercontent.com")
        monkeypatch.setattr(settings, "google_client_secret", "test-client-secret")
        monkeypatch.setattr(settings, "google_redirect_uri", "http://testserver/auth/google/callback")

        unauth_browser = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
        assert unauth_browser.status_code == 303
        assert unauth_browser.headers["location"] == "/login"

        start_resp = client.get("/auth/google/start", follow_redirects=False)
        assert start_resp.status_code == 302
        location = start_resp.headers["location"]
        assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        qs = parse_qs(urlparse(location).query)
        assert qs["client_id"] == ["test-client-id.apps.googleusercontent.com"]
        assert qs["redirect_uri"] == ["http://testserver/auth/google/callback"]
        assert qs["scope"] == ["openid email profile"]
        assert OAUTH_STATE_COOKIE_NAME in start_resp.cookies
    finally:
        app.dependency_overrides.clear()


def test_google_callback_csrf_and_full_signin_onboarding_flow(
    db_session: Session,
    monkeypatch,
) -> None:
    seed_from_configs(db_session)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        monkeypatch.setattr(settings, "google_client_id", "cid")
        monkeypatch.setattr(settings, "google_client_secret", "csec")
        monkeypatch.setattr(settings, "google_redirect_uri", "http://testserver/auth/google/callback")

        client = TestClient(app)

        # Cancelled / error from Google
        err_cb = client.get("/auth/google/callback?error=access_denied", follow_redirects=False)
        assert err_cb.status_code == 303
        assert "access_denied" in err_cb.headers["location"]

        # Tampered state rejected
        bad_state = client.get("/auth/google/callback?code=abc&state=tampered", follow_redirects=False)
        assert bad_state.status_code == 303
        assert "Invalid+or+expired" in bad_state.headers["location"]

        # Valid OAuth start -> callback -> user created -> /onboarding/sites
        start_resp = client.get("/auth/google/start", follow_redirects=False)
        state_val = parse_qs(urlparse(start_resp.headers["location"]).query)["state"][0]

        def _fake_exchange(code: str, redirect_uri: str, *, http_client=None) -> GoogleUserInfo:
            assert code == "auth-code-123"
            assert redirect_uri == "http://testserver/auth/google/callback"
            return GoogleUserInfo(
                sub="g-sub-999",
                email="neeraj.sehra@gmail.com",
                email_verified=True,
                name="Neeraj Sehra",
                picture="https://lh3.googleusercontent.com/a/neeraj",
            )

        monkeypatch.setattr("app.web.routes.exchange_google_code_for_userinfo", _fake_exchange)

        cb_resp = client.get(
            f"/auth/google/callback?code=auth-code-123&state={state_val}",
            follow_redirects=False,
        )
        assert cb_resp.status_code == 303
        assert cb_resp.headers["location"] == "/onboarding/sites"

        user = db_session.scalar(select(User).where(User.google_sub == "g-sub-999"))
        assert user is not None
        assert user.email == "neeraj.sehra@gmail.com"
        assert user.preference is not None
        assert user.preference.alert_recipients == "neeraj.sehra@gmail.com"

        # Step 2: Select websites for this user
        sites_resp = client.post(
            "/onboarding/sites",
            data={"selected_sites": ["nhai", "gem"]},
            follow_redirects=False,
        )
        assert sites_resp.status_code == 303
        assert sites_resp.headers["location"] == "/"

        # Navbar displays Google name and avatar
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Neeraj Sehra" in dash.text
        assert "https://lh3.googleusercontent.com/a/neeraj" in dash.text

        # Returning login skips onboarding and goes straight to "/"
        logout_resp = client.get("/logout", follow_redirects=False)
        assert logout_resp.status_code == 303
        assert logout_resp.headers["location"] == "/login"

        start2 = client.get("/auth/google/start", follow_redirects=False)
        state2 = parse_qs(urlparse(start2.headers["location"]).query)["state"][0]
        cb2 = client.get(
            f"/auth/google/callback?code=auth-code-123&state={state2}",
            follow_redirects=False,
        )
        assert cb2.status_code == 303
        assert cb2.headers["location"] == "/"
    finally:
        app.dependency_overrides.clear()


def test_multi_user_isolation_and_pipeline_fanout(
    db_session: Session,
    monkeypatch,
) -> None:
    seed_from_configs(db_session)
    etenders = db_session.scalar(select(Source).where(Source.code == "etenders"))
    gem = db_session.scalar(select(Source).where(Source.code == "gem"))
    assert etenders is not None and gem is not None

    now = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    alice = upsert_google_user(
        db_session,
        google_sub="sub-alice",
        email="alice@pnc.in",
        display_name="Alice",
        now=now,
    )
    bob = upsert_google_user(
        db_session,
        google_sub="sub-bob",
        email="bob@pnc.in",
        display_name="Bob",
        now=now,
    )
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        alice_client = TestClient(app, cookies=_user_cookies(alice))
        bob_client = TestClient(app, cookies=_user_cookies(bob))

        # Alice selects only NHAI; Bob selects only GeM
        assert alice_client.post("/websites", data={"selected_sites": ["nhai"]}, follow_redirects=False).status_code == 303
        assert bob_client.post("/websites", data={"selected_sites": ["gem"]}, follow_redirects=False).status_code == 303

        # Alice sets alert for NHAI; Bob sets alert for GeM
        assert alice_client.post(
            "/alerts",
            data={"recipients": "alice@pnc.in", "alerts_enabled": "1", "source": ["nhai"]},
        ).status_code == 200
        assert bob_client.post(
            "/alerts",
            data={"recipients": "bob@pnc.in", "alerts_enabled": "1", "source": ["gem"]},
        ).status_code == 200

        # Alerts page remains completely isolated per user
        assert "alice@pnc.in" in alice_client.get("/alerts").text
        assert "bob@pnc.in" not in alice_client.get("/alerts").text
        assert "bob@pnc.in" in bob_client.get("/alerts").text
        assert "alice@pnc.in" not in bob_client.get("/alerts").text

        # Shared poll discovers 1 NHAI tender and 1 GeM tender
        monkeypatch.setattr(settings, "public_base_url", "https://tenders.pnc.in")
        sender = InMemoryEmailSender()
        nhai_item = IncomingTender(
            original_tender_id="NHAI_MU_1",
            title="Four laning of highway bypass",
            official_url="https://etenders.gov.in/nhai-mu-1",
            authority="National Highways Authority of India",
            raw_closing_date="28-Dec-2027 04:00 PM",
        )
        gem_item = IncomingTender(
            original_tender_id="GEM/2026/B/9001",
            title="Bitumen supply lot",
            official_url="https://bidplus.gem.gov.in/showbidDocument/9001",
            authority="CPWD",
            raw_closing_date="28-Dec-2027 04:00 PM",
        )

        s1 = run_source_poll(
            db_session,
            source=etenders,
            connector=_StubMultiConnector("etenders", [nhai_item]),
            email_sender=sender,
            recipients=[],
            now=now,
        )
        s2 = run_source_poll(
            db_session,
            source=gem,
            connector=_StubMultiConnector("gem", [gem_item]),
            email_sender=sender,
            recipients=[],
            now=now,
        )
        assert s1.emails_sent == 1
        assert s2.emails_sent == 1
        assert len(sender.sent_messages) == 2

        by_to = {m.to: m for m in sender.sent_messages}
        assert "Four laning of highway bypass" in by_to["alice@pnc.in"].subject
        assert "Bitumen supply lot" in by_to["bob@pnc.in"].subject
        assert "/alerts/unsubscribe?token=" in by_to["alice@pnc.in"].html_body

        # Re-polling unchanged tenders sends 0 duplicate emails
        s1_again = run_source_poll(
            db_session,
            source=etenders,
            connector=_StubMultiConnector("etenders", [nhai_item]),
            email_sender=sender,
            recipients=[],
            now=now,
        )
        assert s1_again.emails_sent == 0

        # Feed isolation: Alice sees only NHAI, Bob sees only GeM
        alice_feed = alice_client.get("/")
        assert "Four laning of highway bypass" in alice_feed.text
        assert "Bitumen supply lot" not in alice_feed.text

        bob_feed = bob_client.get("/")
        assert "Bitumen supply lot" in bob_feed.text
        assert "Four laning of highway bypass" not in bob_feed.text

        # Emails Sent audit page is isolated per user
        alice_emails = alice_client.get("/emails")
        assert "Four laning of highway bypass" in alice_emails.text
        assert "Bitumen supply lot" not in alice_emails.text

        bob_emails = bob_client.get("/emails")
        assert "Bitumen supply lot" in bob_emails.text
        assert "Four laning of highway bypass" not in bob_emails.text

        logs = db_session.query(NotificationLog).all()
        assert {log.user_id for log in logs} == {alice.id, bob.id}

        # Alice unsubscribes via 1-click token; Bob remains subscribed
        db_session.refresh(alice)
        assert alice.preference is not None
        unsub = alice_client.get(f"/alerts/unsubscribe?token={alice.preference.unsubscribe_token}")
        assert unsub.status_code == 200
        assert "Email Alerts Paused" in unsub.text
        db_session.refresh(alice.preference)
        db_session.refresh(bob.preference)  # type: ignore[arg-type]
        assert alice.preference.alerts_enabled is False
        assert bob.preference.alerts_enabled is True  # type: ignore[union-attr]
    finally:
        app.dependency_overrides.clear()
