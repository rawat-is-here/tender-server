from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import FilterRule, Source
from app.db.seed import seed_from_configs


def test_seed_from_phase0_configs_is_idempotent(db_session: Session) -> None:
    first = seed_from_configs(db_session)
    assert first.sources_created == 17
    assert first.rules_created == 0

    second = seed_from_configs(db_session)
    assert second.sources_created == 0
    assert second.sources_updated == 17
    assert second.rules_created == 0

    total_sources = db_session.scalar(select(func.count(Source.id)))
    total_rules = db_session.scalar(select(func.count(FilterRule.id)))
    assert total_sources == 17
    assert total_rules == 0
