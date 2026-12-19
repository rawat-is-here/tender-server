import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FilterRule, Source
from app.db.session import SessionLocal, init_db


@dataclass(slots=True)
class SeedSummary:
    sources_created: int = 0
    sources_updated: int = 0
    rules_created: int = 0


def seed_from_configs(
    db: Session,
    portals_path: Path | None = None,
    rules_path: Path | None = None,
) -> SeedSummary:
    """Idempotently load pilot portals and optional Smart Checks rules from JSON configs."""
    p_path = portals_path or settings.portals_config_path

    portals_data = json.loads(p_path.read_text(encoding="utf-8"))
    rules_data = (
        json.loads(rules_path.read_text(encoding="utf-8"))
        if rules_path is not None and rules_path.exists()
        else {}
    )
    summary = SeedSummary()

    active_codes = {entry["code"] for entry in portals_data.get("portals", [])}
    obsolete_sources = db.scalars(select(Source).where(~Source.code.in_(active_codes))).all()
    for obs in obsolete_sources:
        db.delete(obs)

    for entry in portals_data.get("portals", []):
        existing_src = db.scalar(select(Source).where(Source.code == entry["code"]))
        if existing_src is None:
            db.add(
                Source(
                    code=entry["code"],
                    name=entry["name"],
                    base_url=entry["base_url"],
                    poll_interval_mins=entry.get("poll_interval_mins", 5),
                    target_organisations=entry.get("target_organisations", []),
                    enabled=entry.get("enabled", True),
                )
            )
            summary.sources_created += 1
        else:
            existing_src.name = entry["name"]
            existing_src.base_url = entry["base_url"]
            existing_src.poll_interval_mins = entry.get("poll_interval_mins", 5)
            existing_src.target_organisations = entry.get("target_organisations", [])
            existing_src.enabled = entry.get("enabled", True)
            summary.sources_updated += 1

    # Remove legacy priority-authority rules: all user-selected websites are priority
    db.execute(delete(FilterRule).where(FilterRule.rule_type == "AUTHORITY_ALLOW"))

    rule_groups = [
        ("INCLUDE_KW", rules_data.get("include_keywords", [])),
        ("EXCLUDE_KW", rules_data.get("exclude_keywords", [])),
    ]
    for rule_type, patterns in rule_groups:
        for raw_pattern in patterns:
            pattern = raw_pattern.strip()
            if not pattern:
                continue
            exists = db.scalar(
                select(FilterRule).where(
                    FilterRule.rule_type == rule_type,
                    FilterRule.pattern == pattern,
                )
            )
            if exists is None:
                db.add(FilterRule(rule_type=rule_type, pattern=pattern, enabled=True))
                summary.rules_created += 1

    db.commit()
    return summary


def main() -> None:
    init_db()
    with SessionLocal() as db:
        result = seed_from_configs(db)
        print(
            f"Seeded sources (created={result.sources_created}, updated={result.sources_updated}), "
            f"rules created={result.rules_created}"
        )


if __name__ == "__main__":
    main()
