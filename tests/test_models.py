"""Finding identity: fingerprints, cross-page merge and scope restatement."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from bughunter.models import (
    DEVICE_SCOPED_CHECKS,
    Category,
    Finding,
    PageResult,
    ScanResult,
    Severity,
    merge_duplicates,
)
from tests.conftest import finding


def test_ids_are_stable_for_one_fingerprint_and_differ_across_checks() -> None:
    first = finding("Broken link", page_url="https://shop.example/a")
    second = finding("Broken link", page_url="https://shop.example/b")
    third = finding("Broken link", check="seo")
    assert first.id == second.id
    assert first.id.startswith("BH-links-")
    assert first.id != third.id


def test_page_url_never_splits_a_finding() -> None:
    a = finding("Missing alt text", page_url="https://shop.example/a", elements=["img#hero"])
    b = finding("Missing alt text", page_url="https://shop.example/b", elements=["img#hero"])
    assert a.fingerprint() == b.fingerprint()
    assert a.defect_key() == b.defect_key()


def test_device_scoped_checks_keep_their_profile_in_the_fingerprint() -> None:
    for check in sorted(DEVICE_SCOPED_CHECKS):
        desktop = finding("Overflow", check=check, device="desktop", elements=["p#x"])
        mobile = finding("Overflow", check=check, device="mobile", elements=["p#x"])
        assert desktop.fingerprint() != mobile.fingerprint(), check
        assert desktop.defect_key() == mobile.defect_key(), check


def test_page_scoped_checks_collapse_across_devices() -> None:
    desktop = finding("Broken link", check="links", device="desktop", elements=["a#1"])
    mobile = finding("Broken link", check="links", device="mobile", elements=["a#1"])
    assert desktop.fingerprint() == mobile.fingerprint()


def test_numbers_and_urls_in_titles_are_normalised() -> None:
    a = finding("404 on https://shop.example/a?page=2", elements=["a:nth-of-type(3)"])
    b = finding("404 on https://shop.example/b?page=9", elements=["a:nth-of-type(7)"])
    assert a.fingerprint() == b.fingerprint()


def test_merge_collapses_pages_into_one_finding_with_occurrences() -> None:
    a = finding("Dead button", page_url="https://shop.example/a", elements=["#buy"])
    b = finding("Dead button", page_url="https://shop.example/b", elements=["#buy"])
    merged = merge_duplicates([a, b])
    assert len(merged) == 1
    assert merged[0].occurrences == [
        "https://shop.example/a",
        "https://shop.example/b",
    ]
    assert "https://shop.example/b" in merged[0].evidence["merged_from"]


def test_merge_keeps_the_worst_severity_and_the_longest_detail() -> None:
    minor = finding("Low contrast", severity=Severity.MINOR, actual="short")
    critical = finding(
        "Low contrast", severity=Severity.CRITICAL, actual="a much longer explanation"
    )
    merged = merge_duplicates([minor, critical])
    assert len(merged) == 1
    assert merged[0].severity is Severity.CRITICAL
    assert merged[0].actual == "a much longer explanation"


def test_merge_fills_missing_fix_and_screenshot_but_keeps_existing_ones() -> None:
    holder = finding("X", suggested_fix="keep me", screenshot=Path("a.png"))
    helper = finding("X", suggested_fix="other", screenshot=Path("b.png"))
    empty = finding("X", suggested_fix="", screenshot=None)
    merged = merge_duplicates([holder, helper, empty])
    assert len(merged) == 1
    assert merged[0].suggested_fix == "keep me"
    assert merged[0].screenshot == Path("a.png")


def test_merge_records_every_profile_a_defect_was_seen_on() -> None:
    desktop = finding("Broken link", check="links", device="desktop", browser="chromium")
    mobile = finding("Broken link", check="links", device="mobile", browser="chromium")
    merged = merge_duplicates([desktop, mobile])
    assert len(merged) == 1
    assert sorted(merged[0].scope["devices"]) == ["desktop", "mobile"]
    assert merged[0].scope["browsers"] == ["chromium"]
    assert "using the desktop and mobile profiles" in merged[0].steps[0]


def test_device_scoped_checks_stay_separate_per_profile() -> None:
    """A layout defect is a different report per viewport: the fix is viewport-specific."""
    desktop = finding("Overlap", check="layout", device="desktop")
    mobile = finding("Overlap", check="layout", device="mobile")
    merged = merge_duplicates([desktop, mobile])
    assert len(merged) == 2
    assert {f.device for f in merged} == {"desktop", "mobile"}


def test_single_device_finding_keeps_its_original_repro_step() -> None:
    merged = merge_duplicates([finding("Only here", device="tablet")])
    assert merged[0].steps[0] == finding("Only here", device="tablet").steps[0]
    assert "profiles" not in merged[0].steps[0]


def test_findings_survive_a_dict_round_trip() -> None:
    original = finding(
        "Broken link",
        severity=Severity.MAJOR,
        category=Category.BUG,
        elements=["a#x"],
        evidence={"status": 404},
        review_label="bug",
    )
    restored = Finding.from_dict(original.as_dict())
    assert restored.as_dict() == original.as_dict()
    assert restored.severity is Severity.MAJOR
    assert restored.fingerprint() == original.fingerprint()


def test_scan_result_grouping_and_counts() -> None:
    pages = [
        PageResult(url="https://shop.example/a", device="desktop", browser="chromium"),
        PageResult(url="https://shop.example/b", device="desktop", browser="chromium"),
    ]
    result = ScanResult(
        scan_id="s1",
        target_url="https://shop.example",
        started_at=datetime.now(timezone.utc),
        findings=[
            finding("Serious", severity=Severity.CRITICAL, page_url=pages[1].url),
            finding("Annoying", severity=Severity.MINOR, page_url=pages[0].url),
            finding("Cosmetic", severity=Severity.COSMETIC, page_url=pages[0].url),
        ],
        pages=pages,
        crawled_urls=[p.url for p in pages],
    )
    assert set(result.group_by_page()) == {pages[0].url, pages[1].url}
    assert list(result.group_by_page())[0] == pages[1].url  # worst finding's page leads
    assert result.sorted_findings()[0].severity is Severity.CRITICAL
    assert result.counts_by("severity") == {"Critical": 1, "Minor": 1, "Cosmetic": 1}
    payload = result.as_dict()
    assert payload["pages_crawled"] == 2
    assert len(payload["findings"]) == 3
    assert payload["counts_by_category"]
