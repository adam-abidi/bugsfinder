"""Overall quality score derived from severity-weighted findings.

Two rules keep the number readable:

* the price is paid per *distinct defect*, so the same broken headline reported on
  four device profiles is one defect, not four;
* deductions are capped - the first few findings of each severity cost real points
  and extra ones cost 25% each, so a long list of cosmetic items cannot by itself
  flatten the score while genuine blockers still dominate it.

    score = 100 - sum(deduction[severity] * (min(n, cap) + 0.25 * (n - cap)))
"""

from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable

from bughunter.models import Category, Finding, Severity

#: Points removed per finding, and how many are charged at full price.
DEDUCTION = {
    Severity.CRITICAL: 8.0,
    Severity.MAJOR: 3.0,
    Severity.MINOR: 1.0,
    Severity.COSMETIC: 0.25,
}
FULL_PRICE_CAP = {
    Severity.CRITICAL: 3,
    Severity.MAJOR: 5,
    Severity.MINOR: 8,
    Severity.COSMETIC: 10,
}
OVERFLOW_FACTOR = 0.25


@dataclass
class Defect:
    """One real problem, collapsed across the device/browser captures that saw it."""

    severity: Severity
    url_count: int


def distinct_defects(findings: Iterable[Finding]) -> list[Defect]:
    """Worst severity and widest page reach per defect key."""
    worst: dict[str, Severity] = {}
    reach: dict[str, set[str]] = {}
    for finding in findings:
        key = finding.defect_key()
        current = worst.get(key)
        if current is None or finding.severity.rank < current.rank:
            worst[key] = finding.severity
        urls = reach.setdefault(key, set())
        urls.update(finding.occurrences or {finding.page_url})
    return [
        Defect(severity=severity, url_count=max(1, len(reach[key])))
        for key, severity in worst.items()
    ]


def _cost_by_severity(defects: Iterable[Defect]) -> dict[Severity, tuple[int, float]]:
    """Defect count and point cost per severity: capped, plus a reach multiplier."""
    buckets: dict[Severity, list[Defect]] = {severity: [] for severity in Severity}
    for defect in defects:
        buckets[defect.severity].append(defect)

    out: dict[Severity, tuple[int, float]] = {}
    for severity, group in buckets.items():
        cost = 0.0
        for index, defect in enumerate(sorted(group, key=lambda d: -d.url_count)):
            reach = min(max(defect.url_count, 1), 10)
            factor = 1.0 + 0.05 * (reach - 1)
            price = 1.0 if index < FULL_PRICE_CAP[severity] else OVERFLOW_FACTOR
            cost += DEDUCTION[severity] * price * factor
        out[severity] = (len(group), round(cost, 2))
    return out


def penalty(findings: Iterable[Finding]) -> float:
    """Capped severity deductions over distinct defects."""
    total = sum(cost for _, cost in _cost_by_severity(distinct_defects(findings)).values())
    return round(min(total, 100.0), 2)


def score(findings: Iterable[Finding], pages: int) -> float:
    """0-100 quality score; 100 means nothing was reported."""
    items = list(findings)
    if not items:
        return 100.0
    return round(max(0.0, min(100.0, 100.0 - penalty(items))), 1)


def grade(value: float) -> str:
    if value >= 90:
        return "A"
    if value >= 75:
        return "B"
    if value >= 60:
        return "C"
    if value >= 40:
        return "D"
    return "E"


def breakdown(defects: Iterable[Defect]) -> dict[str, dict[str, float]]:
    """Per-severity maths, so the report can show exactly how the score was produced."""
    costed = _cost_by_severity(defects)
    return {
        severity.value: {
            "defects": costed[severity][0],
            "deduction_each": DEDUCTION[severity],
            "full_price_cap": FULL_PRICE_CAP[severity],
            "cost": costed[severity][1],
        }
        for severity in Severity
    }


def summary(findings: Iterable[Finding], pages: int) -> dict[str, object]:
    """Everything the executive summary needs in one call."""
    items = list(findings)
    by_severity = {severity.value: 0 for severity in Severity}
    by_category = {category.value: 0 for category in Category}
    for finding in items:
        by_severity[finding.severity.value] += 1
        by_category[finding.category.value] += 1
    value = score(items, pages)
    defects = distinct_defects(items)
    return {
        "score": value,
        "grade": grade(value),
        "penalty": penalty(items),
        "breakdown": breakdown(defects),
        "distinct_defects": len(defects),
        "pages": pages,
        "findings": len(items),
        "by_severity": by_severity,
        "by_category": by_category,
        "blockers": by_severity["Critical"],
        "needs_review": sum(1 for f in items if f.review_label == "needs-review"),
        "worst": [
            {"title": f.title, "severity": f.severity.value, "page": f.page_url}
            for f in sorted(items, key=lambda f: (f.severity.rank, -f.url_count))[:5]
        ],
    }
