import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FilterRule, Source, Tender
from app.db.seed import seed_from_configs
from app.db.session import SessionLocal, get_db, init_db
from app.scheduler.jobs import build_scheduler, recover_stale_runs
from app.web.routes import router as web_router

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.session_secret == "pnc-tender-notifier-session-secret-change-me":
        logger.warning(
            "SESSION_SECRET is using the default development fallback; set a random SESSION_SECRET in .env."
        )
    init_db()
    scheduler = None
    with SessionLocal() as db:
        recover_stale_runs(db)
        seed_from_configs(db)
        if settings.enable_scheduler:
            scheduler = build_scheduler(db)
            scheduler.start()
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)


app = FastAPI(
    title="PNC Tender Portal",
    version="0.1.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(web_router)


@app.get("/health")
def health(db: Session = Depends(get_db)) -> dict:
    """Verify service and database readiness with summary counts."""
    sources_count = db.scalar(select(func.count(Source.id))) or 0
    rules_count = db.scalar(select(func.count(FilterRule.id))) or 0
    tenders_count = db.scalar(select(func.count(Tender.id))) or 0
    return {
        "status": "ok",
        "sources": sources_count,
        "rules": rules_count,
        "tenders": tenders_count,
    }
