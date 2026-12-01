from datetime import UTC, datetime, timedelta

from app.rules.engine import MatchOutcome, RuleSet, evaluate_tender_fields


def _sample_ruleset() -> RuleSet:
    return RuleSet(
        include_keywords=["highway", "epc", "rob", "bridge", "water supply"],
        exclude_keywords=["consultancy", "independent engineer", "manpower", "bot"],
        urgent_days_threshold=7,
    )


def test_high_match_when_work_keyword_present_on_selected_site() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    res = evaluate_tender_fields(
        title="Construction of 4-Lane Highway Bypass on EPC basis",
        authority="Any Selected Website Authority",
        closing_date=now + timedelta(days=5),
        ruleset=_sample_ruleset(),
        now=now,
    )
    assert res.outcome == MatchOutcome.HIGH_MATCH
    assert res.urgent is True
    assert res.days_left == 5
    assert "highway" in res.matched_keywords


def test_exclude_keyword_overrides_selected_site() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    res = evaluate_tender_fields(
        title="Consultancy Services for Independent Engineer for Highway EPC Project",
        authority="National Highways Authority of India",
        closing_date=now + timedelta(days=15),
        ruleset=_sample_ruleset(),
        now=now,
    )
    assert res.outcome == MatchOutcome.IGNORED
    assert "consultancy" in res.excluded_by


def test_word_boundary_prevents_false_substring_match() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    # "rob" must NOT match "problem"; "bot" must NOT match "bottom"
    res = evaluate_tender_fields(
        title="Solving drainage problem at bottom of building",
        authority="Some Municipal Office",
        closing_date=now + timedelta(days=10),
        ruleset=_sample_ruleset(),
        now=now,
    )
    assert res.outcome == MatchOutcome.POSSIBLE_MATCH
    assert res.matched_keywords == []
    assert res.excluded_by == []


def test_expired_tender_is_ignored() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    res = evaluate_tender_fields(
        title="Construction of Highway Bridge",
        authority="National Highways Authority of India",
        closing_date=now - timedelta(hours=1),
        ruleset=_sample_ruleset(),
        now=now,
    )
    assert res.outcome == MatchOutcome.IGNORED
    assert res.expired is True


def test_possible_match_when_no_work_keyword_matches() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    res = evaluate_tender_fields(
        title="Supply of Office Furniture",
        authority="Municipal Corporation XYZ",
        closing_date=now + timedelta(days=12),
        ruleset=_sample_ruleset(),
        now=now,
    )
    assert res.outcome == MatchOutcome.POSSIBLE_MATCH
    assert res.matched_keywords == []


def test_empty_smart_checks_treats_open_tenders_as_high_match() -> None:
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    open_res = evaluate_tender_fields(
        title="Supply of Office Furniture",
        authority="Municipal Corporation XYZ",
        closing_date=now + timedelta(days=5),
        ruleset=RuleSet(),
        now=now,
    )
    assert open_res.outcome == MatchOutcome.HIGH_MATCH
    assert open_res.urgent is True

    expired_res = evaluate_tender_fields(
        title="Supply of Office Furniture",
        authority="Municipal Corporation XYZ",
        closing_date=now - timedelta(hours=1),
        ruleset=RuleSet(),
        now=now,
    )
    assert expired_res.outcome == MatchOutcome.IGNORED
    assert expired_res.expired is True
