import sqlite3
from base64 import b64encode
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Source
from app.db.seed import seed_from_configs
from app.db.session import get_db
from app.ingestion.dedup import IncomingTender, upsert_tender
from app.main import app
from app.notifications.templates import render_instant_alert
from app.rules.engine import MatchOutcome
from app.web.auth import DISPLAY_NAME_COOKIE_NAME, SESSION_COOKIE_NAME, create_name_cookie, create_session_cookie
from scripts.backup_db import run_backup
from scripts.clear_cache import clear_cache_tables
from scripts.restore_db import run_restore


def _session_cookies() -> dict[str, str]:
    return {
        SESSION_COOKIE_NAME: create_session_cookie("Akash Rawat"),
        DISPLAY_NAME_COOKIE_NAME: create_name_cookie("Akash Rawat"),
    }


def test_sqlite_backup_and_restore_roundtrip(tmp_path: Path) -> None:
    db_file = tmp_path / "live.db"
    backup_dir = tmp_path / "backups"
    db_url = f"sqlite:///{db_file.as_posix()}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO sample (name) VALUES ('NHAI Highway')")
        conn.commit()

    backup_path = run_backup(db_url, backup_dir, keep=5)
    assert backup_path.exists()

    # Simulate accidental corruption / deletion in live DB
    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM sample")
        conn.commit()

    run_restore(backup_path, db_url)
    with sqlite3.connect(db_file) as conn:
        rows = conn.execute("SELECT name FROM sample").fetchall()
        assert rows == [("NHAI Highway",)]


def test_security_xss_sqli_and_open_redirect_protection(db_session: Session) -> None:
    seed_from_configs(db_session)
    source = db_session.scalar(select(Source).where(Source.code == "etenders"))
    assert source is not None

    xss_title = '<script>alert("xss")</script> Highway EPC'
    tender = upsert_tender(
        db_session,
        source,
        IncomingTender(
            original_tender_id="XSS-1",
            title=xss_title,
            official_url="https://etenders.gov.in/FrontEndTenderDetailsExternal?tnid=1",
            authority="NHAI",
            raw_closing_date="28-Dec-2026 03:00 PM",
        ),
    ).tender
    tender.match_outcome = MatchOutcome.HIGH_MATCH.value
    tender.match_reasons = {"summary": "NHAI + highway"}
    db_session.commit()

    # Email HTML must escape raw <script>
    rendered = render_instant_alert(tender, "CPPP")
    assert "<script>" not in rendered.html_body
    assert "&lt;script&gt;" in rendered.html_body

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies=_session_cookies())

        # Web UI escapes <script>
        page = client.get("/")
        assert page.status_code == 200
        assert "<script>alert" not in page.text
        assert "&lt;script&gt;" in page.text

        # Parameterized search query resists SQL injection
        sqli = client.get("/?q=' OR 1=1; --")
        assert sqli.status_code == 200
        assert "XSS-1" not in sqli.text

        # External next_url cannot cause an open redirect
        redir = client.post(
            f"/tenders/{tender.id}/feedback",
            data={"verdict": "RELEVANT", "next_url": "https://evil.example/phish"},
            follow_redirects=False,
        )
        assert redir.status_code == 303
        assert redir.headers["location"] == "/"
    finally:
        app.dependency_overrides.clear()


def test_clear_cache_keeps_tenders_and_sources_but_clears_cache_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "cache_test.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE tenders (id INTEGER PRIMARY KEY);
        CREATE TABLE sources (id INTEGER PRIMARY KEY);
        CREATE TABLE tender_feedback (id INTEGER PRIMARY KEY);
        CREATE TABLE notification_logs (id INTEGER PRIMARY KEY);
        CREATE TABLE source_runs (id INTEGER PRIMARY KEY);
        CREATE TABLE app_settings (key TEXT PRIMARY KEY);
        INSERT INTO tenders VALUES (1), (2);
        INSERT INTO sources VALUES (1);
        INSERT INTO tender_feedback VALUES (1);
        INSERT INTO notification_logs VALUES (1);
        INSERT INTO source_runs VALUES (1);
        INSERT INTO app_settings VALUES ('alert_config');
        """
    )
    conn.commit()
    conn.close()

    clear_cache_tables(db_file)

    verify = sqlite3.connect(db_file)
    assert verify.execute("SELECT COUNT(*) FROM tenders").fetchone()[0] == 2
    assert verify.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
    assert verify.execute("SELECT COUNT(*) FROM tender_feedback").fetchone()[0] == 0
    assert verify.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0] == 0
    assert verify.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0] == 0
    assert verify.execute("SELECT COUNT(*) FROM app_settings").fetchone()[0] == 0
    verify.close()
