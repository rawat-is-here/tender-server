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
from scripts.backup_db import run_backup
from scripts.restore_db import run_restore


def _auth_header() -> dict[str, str]:
    token = b64encode(f"{settings.web_username}:{settings.web_password}".encode("utf-8")).decode(
        "ascii"
    )
    return {"Authorization": f"Basic {token}"}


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
        client = TestClient(app)
        headers = _auth_header()

        # Web UI escapes <script>
        page = client.get("/", headers=headers)
        assert page.status_code == 200
        assert "<script>alert" not in page.text
        assert "&lt;script&gt;" in page.text

        # Parameterized search query resists SQL injection
        sqli = client.get("/?q=' OR 1=1; --", headers=headers)
        assert sqli.status_code == 200
        assert "XSS-1" not in sqli.text

        # External next_url cannot cause an open redirect
        redir = client.post(
            f"/tenders/{tender.id}/feedback",
            data={"verdict": "RELEVANT", "next_url": "https://evil.example/phish"},
            headers=headers,
            follow_redirects=False,
        )
        assert redir.status_code == 303
        assert redir.headers["location"] == "/"
    finally:
        app.dependency_overrides.clear()
