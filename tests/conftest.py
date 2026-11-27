import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Base
from app.db.session import build_engine


@pytest.fixture()
def db_session() -> Session:
    """Provide an isolated in-memory SQLite database session per test."""
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
