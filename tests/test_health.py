from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.seed import seed_from_configs
from app.db.session import get_db
from app.main import app


def test_health_endpoint(db_session: Session) -> None:
    seed_from_configs(db_session)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["sources"] == 17
        assert body["rules"] == 0
        assert body["tenders"] == 0
    finally:
        app.dependency_overrides.clear()
