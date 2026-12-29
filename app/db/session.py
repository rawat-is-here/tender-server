from collections.abc import Generator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db.models import Base


def build_engine(database_url: str | None = None) -> Engine:
    """Create a SQLAlchemy engine configured for SQLite or PostgreSQL."""
    url = database_url or settings.database_url
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        is_memory = url in ("sqlite://", "sqlite:///:memory:")
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30.0}
        if is_memory:
            kwargs["poolclass"] = StaticPool

    eng = create_engine(url, **kwargs)

    if url.startswith("sqlite"):
        is_memory = url in ("sqlite://", "sqlite:///:memory:")

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

    return eng


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _ensure_column(eng: Engine, inspector, table: str, column: str, ddl: str) -> None:
    if table in inspector.get_table_names():
        cols = {col["name"] for col in inspector.get_columns(table)}
        if column not in cols:
            with eng.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))


def init_db(target_engine: Engine | None = None) -> None:
    """Create all tables and add lightweight column migrations when needed."""
    eng = target_engine or engine
    Base.metadata.create_all(bind=eng)
    inspector = inspect(eng)
    _ensure_column(eng, inspector, "tenders", "estimated_value", "estimated_value FLOAT")
    _ensure_column(eng, inspector, "tenders", "status", "status VARCHAR(32) NOT NULL DEFAULT 'ACTIVE'")
    _ensure_column(eng, inspector, "source_runs", "skipped_count", "skipped_count INTEGER NOT NULL DEFAULT 0")
    _ensure_column(eng, inspector, "source_runs", "error_category", "error_category VARCHAR(32)")
    _ensure_column(eng, inspector, "notification_logs", "user_id", "user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _ensure_column(eng, inspector, "notification_logs", "channel", "channel VARCHAR(32) NOT NULL DEFAULT 'EMAIL'")
    _ensure_column(eng, inspector, "notification_logs", "provider_message_id", "provider_message_id VARCHAR(255)")
    _ensure_column(eng, inspector, "notification_logs", "retry_count", "retry_count INTEGER NOT NULL DEFAULT 0")
    _ensure_column(eng, inspector, "tender_feedback", "user_id", "user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
    with eng.begin() as conn:
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_logs_user_id ON notification_logs (user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tender_feedback_user_id ON tender_feedback (user_id)"))


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and close it after use."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
