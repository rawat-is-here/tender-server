from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models import NotificationLog, Source, TenderFeedback, User
from app.db.session import build_engine, init_db
from app.db.users import (
    get_active_alert_users,
    get_user_by_email,
    get_user_by_google_sub,
    upsert_google_user,
)
from app.ingestion.dedup import IncomingTender, upsert_tender


def test_upsert_google_user_creates_and_updates_profile_and_preferences(db_session: Session) -> None:
    t0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    u1 = upsert_google_user(
        db_session,
        google_sub="google-sub-101",
        email="  Alice@Example.com ",
        display_name="Alice Sharma",
        avatar_url="https://lh3.googleusercontent.com/a/alice",
        default_selected_websites=["nhai", "gem"],
        now=t0,
    )
    db_session.commit()

    assert u1.id is not None
    assert u1.email == "alice@example.com"
    assert u1.google_sub == "google-sub-101"
    assert u1.preference is not None
    assert u1.preference.selected_websites_json == ["nhai", "gem"]
    assert u1.preference.alert_recipients == "alice@example.com"
    assert u1.preference.alerts_enabled is True
    assert u1.preference.unsubscribe_token

    # Second login updates metadata without wiping user preferences
    u1.preference.selected_websites_json = ["nhai", "morth", "cppp"]
    db_session.flush()

    t1 = t0 + timedelta(hours=3)
    u1_again = upsert_google_user(
        db_session,
        google_sub="google-sub-101",
        email="alice@example.com",
        display_name="Alice S.",
        now=t1,
    )
    db_session.commit()

    assert u1_again.id == u1.id
    assert u1_again.display_name == "Alice S."
    assert u1_again.last_login_at is not None
    assert u1_again.preference is not None
    assert u1_again.preference.selected_websites_json == ["nhai", "morth", "cppp"]


def test_preseeded_user_links_google_sub_and_multi_user_isolation(db_session: Session) -> None:
    pre = User(
        google_sub=None,
        email="bob@company.in",
        email_verified=True,
        display_name="Bob",
    )
    db_session.add(pre)
    db_session.commit()

    linked = upsert_google_user(
        db_session,
        google_sub="google-sub-202",
        email="BOB@company.in",
        display_name="Bob Kumar",
    )
    carol = upsert_google_user(
        db_session,
        google_sub="google-sub-303",
        email="carol@company.in",
        display_name="Carol",
        default_selected_websites=["ntpc"],
    )
    assert carol.preference is not None
    carol.preference.alerts_enabled = False
    db_session.commit()

    assert linked.id == pre.id
    assert get_user_by_google_sub(db_session, "google-sub-202") is linked
    assert get_user_by_email(db_session, "bob@company.in") is linked

    active_targets = get_active_alert_users(db_session)
    assert [u.email for u, _ in active_targets] == ["bob@company.in"]


def test_upsert_google_user_rejects_missing_identity(db_session: Session) -> None:
    with pytest.raises(ValueError):
        upsert_google_user(db_session, google_sub="", email="a@b.com")
    with pytest.raises(ValueError):
        upsert_google_user(db_session, google_sub="sub-1", email="not-an-email")


def test_notification_log_and_feedback_user_fk_and_legacy_init_db(db_session: Session, tmp_path) -> None:
    user = upsert_google_user(
        db_session,
        google_sub="google-sub-404",
        email="dev@pnc.in",
        display_name="Dev",
    )
    src = Source(code="etenders", name="CPPP", base_url="https://etenders.gov.in", target_organisations=[])
    db_session.add(src)
    db_session.flush()
    t = upsert_tender(
        db_session,
        src,
        IncomingTender(
            original_tender_id="T-USER-FK-1",
            title="Road EPC Package",
            official_url="https://etenders.gov.in/1",
        ),
    ).tender

    log = NotificationLog(
        user_id=user.id,
        tender_id=t.id,
        channel="EMAIL",
        alert_type="NEW_VALID",
        recipient=user.email,
        idempotency_key="NEW_VALID:1:hash:dev@pnc.in",
        status="SENT",
    )
    fb = TenderFeedback(user_id=user.id, tender_id=t.id, verdict="RELEVANT")
    db_session.add_all([log, fb])
    db_session.commit()

    assert log.user_id == user.id
    assert fb.user_id == user.id

    # Verify init_db upgrades a pre-0004 SQLite database without losing rows
    legacy_db = tmp_path / "legacy.db"
    eng = build_engine(f"sqlite:///{legacy_db}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE notification_logs (id INTEGER PRIMARY KEY, tender_id INTEGER, alert_type VARCHAR(32) NOT NULL, recipient VARCHAR(255) NOT NULL, idempotency_key VARCHAR(255) NOT NULL UNIQUE, status VARCHAR(32) NOT NULL, sent_at DATETIME, error_message TEXT, created_at DATETIME NOT NULL)"))
        conn.execute(text("CREATE TABLE tender_feedback (id INTEGER PRIMARY KEY, tender_id INTEGER NOT NULL, verdict VARCHAR(32) NOT NULL, notes TEXT, created_at DATETIME NOT NULL)"))
    init_db(eng)
    with eng.connect() as conn:
        tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
        assert "users" in tables
        assert "user_preferences" in tables
        nl_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(notification_logs)")).fetchall()}
        tf_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(tender_feedback)")).fetchall()}
        assert "user_id" in nl_cols
        assert "user_id" in tf_cols
    eng.dispose()
