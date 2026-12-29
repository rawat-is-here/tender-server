import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import FilterRule, Tender, utc_now
from app.ingestion.normalize import clean_text, ensure_utc


class MatchOutcome(StrEnum):
    VALID = "VALID"
    EXPIRED = "EXPIRED"


@dataclass(slots=True)
class RuleSet:
    """In-memory collection of active Smart Checks keyword rules."""

    include_keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    urgent_days_threshold: int = 7


@dataclass(slots=True)
class RuleEvaluation:
    outcome: MatchOutcome
    matched_keywords: list[str] = field(default_factory=list)
    excluded_by: list[str] = field(default_factory=list)
    expired: bool = False
    urgent: bool = False
    days_left: int | None = None
    summary: str = ""

    def to_dict(self) -> dict:
        return {
            "matched_keywords": self.matched_keywords,
            "excluded_by": self.excluded_by,
            "expired": self.expired,
            "urgent": self.urgent,
            "days_left": self.days_left,
            "summary": self.summary,
        }


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    norm = clean_text(pattern).lower()
    return re.compile(rf"(?<![a-z0-9]){re.escape(norm)}(?![a-z0-9])", re.IGNORECASE)


def _find_matches(text: str, patterns: list[str]) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for pat in patterns:
        if pat and _compile_pattern(pat).search(text):
            hits.append(pat)
    return hits


def load_ruleset(db: Session, urgent_days_threshold: int = 7) -> RuleSet:
    """Load enabled keyword rules from the database."""
    rows = db.scalars(select(FilterRule).where(FilterRule.enabled.is_(True))).all()
    ruleset = RuleSet(urgent_days_threshold=urgent_days_threshold)
    for row in rows:
        if row.rule_type == "INCLUDE_KW":
            ruleset.include_keywords.append(row.pattern)
        elif row.rule_type == "EXCLUDE_KW":
            ruleset.exclude_keywords.append(row.pattern)
    return ruleset


def evaluate_tender_fields(
    *,
    title: str,
    authority: str | None = None,
    reference_no: str | None = None,
    closing_date: datetime | None = None,
    ruleset: RuleSet,
    now: datetime | None = None,
) -> RuleEvaluation:
    """Evaluate a tender from a user-selected website against validity and keyword rules.

    All websites selected by the user are treated as priority sources directly.
    """
    current_time = ensure_utc(now) or utc_now()
    closing_utc = ensure_utc(closing_date)

    days_left: int | None = None
    urgent = False
    if closing_utc is not None:
        delta = closing_utc - current_time
        if delta.total_seconds() < 0:
            return RuleEvaluation(
                outcome=MatchOutcome.EXPIRED,
                expired=True,
                urgent=False,
                days_left=delta.days,
                summary="Expired: closing date has passed.",
            )
        days_left = delta.days
        urgent = days_left <= ruleset.urgent_days_threshold

    norm_title = clean_text(title)
    excluded = _find_matches(norm_title, ruleset.exclude_keywords)
    if excluded:
        return RuleEvaluation(
            outcome=MatchOutcome.EXPIRED,
            excluded_by=excluded,
            urgent=urgent,
            days_left=days_left,
            summary=f"Excluded by keyword(s): {', '.join(excluded)}",
        )

    if not ruleset.include_keywords:
        return RuleEvaluation(
            outcome=MatchOutcome.VALID,
            matched_keywords=[],
            urgent=urgent,
            days_left=days_left,
            summary="Selected website (open tender).",
        )

    matched_kw = _find_matches(norm_title, ruleset.include_keywords)
    if matched_kw:
        return RuleEvaluation(
            outcome=MatchOutcome.VALID,
            matched_keywords=matched_kw,
            urgent=urgent,
            days_left=days_left,
            summary=f"Selected website + work keyword(s): {', '.join(matched_kw)}",
        )

    return RuleEvaluation(
        outcome=MatchOutcome.VALID,
        urgent=urgent,
        days_left=days_left,
        summary="Selected website (open tender).",
    )


def evaluate_and_save_tender(
    tender: Tender,
    ruleset: RuleSet,
    now: datetime | None = None,
) -> RuleEvaluation:
    """Evaluate a Tender ORM object and persist its outcome and reasons."""
    result = evaluate_tender_fields(
        title=tender.title,
        authority=tender.authority,
        reference_no=tender.reference_no,
        closing_date=tender.closing_date,
        ruleset=ruleset,
        now=now,
    )
    tender.match_outcome = result.outcome.value
    tender.match_reasons = result.to_dict()
    return result


def expire_closed_tenders(db: Session, *, now: datetime | None = None) -> int:
    """Transition VALID tenders whose closing_date has passed to EXPIRED."""
    current_time = ensure_utc(now) or utc_now()
    expired_rows = db.scalars(
        select(Tender).where(
            Tender.match_outcome == MatchOutcome.VALID.value,
            Tender.closing_date.is_not(None),
            Tender.closing_date < current_time,
        )
    ).all()
    for tender in expired_rows:
        closing_utc = ensure_utc(tender.closing_date)
        days_left = (closing_utc - current_time).days if closing_utc is not None else None
        tender.match_outcome = MatchOutcome.EXPIRED.value
        tender.match_reasons = {
            "matched_keywords": [],
            "excluded_by": [],
            "expired": True,
            "urgent": False,
            "days_left": days_left,
            "summary": "Expired: closing date has passed.",
        }
    if expired_rows:
        db.flush()
    return len(expired_rows)
