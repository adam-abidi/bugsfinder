"""The score must stay readable: per defect, capped, never collapsing to zero."""

from __future__ import annotations

from bughunter import scoring
from bughunter.models import Severity
from tests.conftest import finding


def label(index: int) -> str:
    """Distinct letter strings: digits would normalise away in a fingerprint."""
    text = ""
    rest = index
    while True:
        text = chr(ord("A") + rest % 26) + text
        rest = rest // 26
        if not rest:
            return text


def many(severity: Severity, count: int) -> list:
    return [
        finding(f"Defect {label(i)}", severity=severity, elements=[f"img#pic-{label(i)}"])
        for i in range(count)
    ]


def test_a_clean_scan_scores_a_hundred() -> None:
    assert scoring.score([], 5) == 100.0
    assert scoring.grade(100.0) == "A"


def test_one_critical_costs_exactly_eight_points() -> None:
    items = [finding("Checkout dead", severity=Severity.CRITICAL, elements=["#a"])]
    assert scoring.penalty(items) == 8.0
    assert scoring.score(items, 1) == 92.0


def test_the_same_defect_on_four_profiles_is_still_one_defect() -> None:
    items = [
        finding("Overflow", check="layout", device=device, elements=["#nav"])
        for device in ("desktop", "laptop", "tablet", "mobile")
    ]
    assert len(items) == 4
    assert len(scoring.distinct_defects(items)) == 1
    assert scoring.penalty(items) == 3.0


def test_worst_severity_wins_when_captures_disagree() -> None:
    items = [
        finding("Contrast", severity=Severity.MINOR, elements=["#p"]),
        finding("Contrast", severity=Severity.MAJOR, elements=["#p"]),
    ]
    defects = scoring.distinct_defects(items)
    assert [d.severity for d in defects] == [Severity.MAJOR]


def test_a_defect_on_many_pages_costs_slightly_more() -> None:
    lonely = finding("Broken link", elements=["#a"], occurrences=["https://x/1"])
    everywhere = finding(
        "Broken link", elements=["#b"], occurrences=[f"https://x/{i}" for i in range(10)]
    )
    assert scoring.penalty([lonely]) == 3.0
    assert scoring.penalty([everywhere]) == 3.0 * 1.45  # +5% per extra page, 10 pages max


def test_repeated_findings_of_a_kind_are_cheap_but_not_free() -> None:
    """Only the first ``cap`` minors cost a point each; the rest cost 0.25."""
    penalty = scoring.penalty(many(Severity.MINOR, 18))
    assert penalty == 8 * 1.0 + 10 * 0.25


def test_a_huge_list_of_findings_cannot_push_the_score_below_zero() -> None:
    assert scoring.penalty(many(Severity.CRITICAL, 200)) == 100.0
    assert scoring.score(many(Severity.CRITICAL, 200), 10) == 0.0


def test_grade_bands() -> None:
    assert [scoring.grade(v) for v in (95, 90, 80, 75, 65, 60, 50, 40, 39, 10)] == [
        "A", "A", "B", "B", "C", "C", "D", "D", "E", "E",
    ]


def test_breakdown_exposes_the_arithmetic_used_by_the_report() -> None:
    items = [finding("Broken link", severity=Severity.MAJOR, elements=["#a"])]
    table = scoring.breakdown(scoring.distinct_defects(items))
    assert table["Major"]["defects"] == 1
    assert table["Major"]["deduction_each"] == 3.0
    assert table["Major"]["full_price_cap"] == 5
    assert table["Major"]["cost"] == 3.0
    assert table["Cosmetic"]["defects"] == 0


def test_summary_counts_severity_category_and_review_state() -> None:
    items = [
        finding("Dead checkout", severity=Severity.CRITICAL, elements=["#a"]),
        finding("Typo", severity=Severity.COSMETIC, category="Content", elements=["#b"]),
        finding("Slow", severity=Severity.MINOR, category="Performance", elements=["#c"]),
    ]
    items[1].review_label = "bug"
    summary = scoring.summary(items, pages=3)
    assert summary["findings"] == 3
    assert summary["distinct_defects"] == 3
    assert summary["by_severity"] == {
        "Critical": 1, "Major": 0, "Minor": 1, "Cosmetic": 1,
    }
    assert summary["by_category"]["Content"] == 1
    assert summary["blockers"] == 1
    assert summary["needs_review"] == 2
    assert summary["worst"][0]["title"] == "Dead checkout"
    assert summary["score"] == scoring.score(items, 3)
