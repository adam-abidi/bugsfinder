"""SQLite history: round-trip, the per-scan finding key, review labels and diffs."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from bughunter.db import ScanDiff, ScanStore
from bughunter.models import Category, Finding, Severity
from bughunter.testbirds import BugDraft, DuplicateMatch, KnownBug
from tests.conftest import START, finding, make_result


def test_scan_round_trips_through_the_database(store) -> None:
    original = make_result("s1", [finding("Broken link", severity=Severity.MAJOR)])
    store.save_scan(original)
    loaded = store.load_result("s1")
    assert loaded is not None
    assert loaded.scan_id == "s1"
    assert loaded.target_url == original.target_url
    assert loaded.score == pytest.approx(42.0)
    assert loaded.duration_seconds == pytest.approx(90.0)
    assert loaded.crawled_urls == original.crawled_urls
    assert loaded.skipped_urls == ["https://shop.example/private"]
    assert loaded.devices == ["desktop", "mobile"]
    assert loaded.errors == ["content: could not parse"]
    assert loaded.config["polite"] is True
    assert [f.title for f in loaded.findings] == ["Broken link"]
    assert loaded.findings[0].severity is Severity.MAJOR
    assert loaded.findings[0].elements == finding("Broken link").elements


def test_page_telemetry_survives_the_round_trip(store) -> None:
    store.save_scan(make_result("s2", [finding("x")]))
    page = store.load_result("s2").pages[0]
    assert page.load_ms == pytest.approx(812.3)
    assert page.lcp_ms == 1400.0
    assert page.transferred_bytes == 980_000
    assert page.console_errors == ["TypeError: x is undefined"]
    assert page.failed_requests == ["https://shop.example/missing.js"]
    assert page.mixed_content
    assert page.screenshot == Path("shots/desktop.png")


def test_resaving_a_scan_replaces_its_findings(store) -> None:
    store.save_scan(make_result("s3", [finding("First"), finding("Second")]))
    store.save_scan(make_result("s3", [finding("Only one")]))
    assert [f.title for f in store.findings("s3")] == ["Only one"]


def test_the_same_finding_id_can_live_in_two_scans(store) -> None:
    """Regression: a content-based id used to be the sole primary key, so the second
    scan of a site silently deleted the first one's rows."""
    shared = finding("Broken link", severity=Severity.MAJOR)
    store.save_scan(make_result("before", [shared]))
    store.save_scan(make_result("after", [finding("Broken link", severity=Severity.MAJOR)]))
    assert len(store.findings("before")) == 1
    assert len(store.findings("after")) == 1
    assert store.findings("before")[0].id == store.findings("after")[0].id


def test_legacy_database_is_rekeyed_without_losing_rows(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    legacy = """
    CREATE TABLE scans (scan_id TEXT PRIMARY KEY, target_url TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT, duration_s REAL, score REAL,
        pages_crawled INTEGER, finding_count INTEGER, output_dir TEXT, config_json TEXT);
    CREATE TABLE findings (id TEXT PRIMARY KEY,
        scan_id TEXT NOT NULL REFERENCES scans(scan_id), fingerprint TEXT NOT NULL,
        title TEXT NOT NULL, severity TEXT NOT NULL, category TEXT NOT NULL,
        page_url TEXT NOT NULL, device TEXT, browser TEXT, check_name TEXT,
        steps_json TEXT, expected TEXT, actual TEXT, suggested_fix TEXT,
        elements_json TEXT, annotations_json TEXT, evidence_json TEXT,
        occurrences_json TEXT, screenshot TEXT, review_label TEXT);
    CREATE TABLE page_results (scan_id TEXT, url TEXT, device TEXT, browser TEXT,
        status INTEGER, load_ms REAL, lcp_ms REAL, requests INTEGER, bytes INTEGER,
        screenshot TEXT);
    """
    with sqlite3.connect(path) as conn:
        conn.executescript(legacy)
    store = ScanStore(path)
    store.save_scan(make_result("old", [finding("Kept")]))
    reopened = ScanStore(path)
    assert [f.title for f in reopened.findings("old")] == ["Kept"]
    with sqlite3.connect(path) as conn:
        pks = [row[1] for row in conn.execute("PRAGMA table_info(findings)") if row[5]]
    assert set(pks) == {"scan_id", "id"}


def test_list_and_get_summaries(store) -> None:
    store.save_scan(make_result("a", [finding("x"), finding("y")]))
    store.save_scan(make_result("b", []))
    ids = {item.scan_id for item in store.list_scans()}
    assert ids == {"a", "b"}
    summary = store.get_scan("a")
    assert summary is not None
    assert summary.finding_count == 2
    assert summary.pages_crawled == 2
    assert store.get_scan("missing") is None
    assert store.load_result("missing") is None


def test_review_labels_are_scoped_to_one_scan(store) -> None:
    shared = finding("Broken link")
    store.save_scan(make_result("one", [finding("Broken link")]))
    store.save_scan(make_result("two", [finding("Broken link")]))
    assert shared.id  # both rows carry this same id
    store.set_review_label("one", shared.id, "bug")
    assert store.findings("one")[0].review_label == "bug"
    assert store.findings("two")[0].review_label == "needs-review"
    store.set_review_label("one", "BH-does-not-exist", "bug")  # no match, no error


def _bump_severity(item: Finding, severity: Severity) -> Finding:
    item.severity = severity
    return item


def test_diff_classifies_new_fixed_and_changed(store) -> None:
    store.save_scan(
        make_result(
            "base",
            [
                finding("Stays the same"),
                _bump_severity(finding("Gets worse", elements=["#worse"]), Severity.MINOR),
                finding("Disappears", elements=["#gone"]),
            ],
        )
    )
    store.save_scan(
        make_result(
            "curr",
            [
                finding("Stays the same"),
                _bump_severity(finding("Gets worse", elements=["#worse"]), Severity.CRITICAL),
                finding("Brand new", elements=["#fresh"]),
            ],
        )
    )
    result: ScanDiff = store.diff("base", "curr")
    assert result.counts == {"new": 1, "fixed": 1, "unchanged": 1, "changed": 1}
    assert [f.title for f in result.new] == ["Brand new"]
    assert [f.title for f in result.fixed] == ["Disappears"]
    assert [(old.severity, new.severity) for old, new in result.changed] == [
        (Severity.MINOR, Severity.CRITICAL)
    ]
    assert result.baseline_scan_id == "base" and result.current_scan_id == "curr"


def test_diff_of_unknown_scans_is_empty(store: ScanStore) -> None:
    result = store.diff("nope", "also-nope")
    assert result.counts == {"new": 0, "fixed": 0, "unchanged": 0, "changed": 0}


def test_store_creates_its_parent_directory(tmp_path: Path) -> None:
    store = ScanStore(tmp_path / "deep" / "nested" / "history.sqlite3")
    assert store.path.is_file()


def test_unknown_finding_category_is_tolerated(store) -> None:
    odd = finding("Odd", category=Category.USABILITY)
    store.save_scan(make_result("s9", [odd]))
    assert store.findings("s9")[0].category is Category.USABILITY


# --- Testbirds drafts -----------------------------------------------------------


def test_a_draft_round_trips_with_every_form_field(store: ScanStore) -> None:
    draft = BugDraft(
        finding_id="BH-1",
        scan_id="s1",
        page_url="https://shop.example/contact",
        area="Contact Us page",
        title="Contact Us page - The form says thank you and sends nothing",
        title_valid=True,
        category="Malfunction",
        occurrence="Sometimes",
        reproduced=3,
        runs=5,
        severity="High",
        steps=["Open the page.", "Fill the form.", "Click Send."],
        duplicates=[
            DuplicateMatch(
                known=KnownBug(title="Contact form does not send", page="https://shop.example/contact"),
                score=0.81,
                title_score=0.7,
                page_score=1.0,
            )
        ],
        confirmations={"not_usability": True, "not_duplicate": True},
    )
    store.save_draft(draft)
    loaded = store.load_draft("s1", "BH-1")
    assert loaded is not None
    assert loaded.title == draft.title
    assert loaded.occurrence_text == "Reproduced 3 out of 5 runs"
    assert loaded.duplicates[0].percent == 81
    assert loaded.confirmations["not_usability"] is True
    assert loaded.confirmations["fields_correct"] is False
    assert loaded.updated_at  # stamped even when the draft carried no timestamp


def test_saving_a_draft_twice_keeps_the_last_edit(store: ScanStore) -> None:
    store.save_draft(BugDraft(finding_id="BH-1", scan_id="s1", page_url="u", title="old - and the description"))
    store.save_draft(BugDraft(finding_id="BH-1", scan_id="s1", page_url="u", title="new - and the description"))
    assert store.load_draft("s1", "BH-1").title.startswith("new")
    assert store.draft_ids("s1") == ["BH-1"]


def test_drafts_are_scoped_to_their_scan(store: ScanStore) -> None:
    store.save_drafts(
        [
            BugDraft(finding_id="BH-1", scan_id="s1", page_url="u"),
            BugDraft(finding_id="BH-2", scan_id="s1", page_url="u"),
            BugDraft(finding_id="BH-3", scan_id="s2", page_url="u"),
        ]
    )
    assert [draft.finding_id for draft in store.load_drafts("s1")] == ["BH-1", "BH-2"]
    assert store.draft_ids("s2") == ["BH-3"]
    assert store.load_draft("s2", "BH-1") is None
    # re-saving the scan leaves the drafts alone: they are keyed on the finding, not the row
    store.save_scan(make_result("s1", [finding("Broken link")]))
    assert len(store.load_drafts("s1")) == 2


def test_a_corrupt_draft_is_dropped_not_fatal(store: ScanStore) -> None:
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO testbirds_drafts (scan_id, finding_id, draft_json, updated_at)"
            " VALUES ('s1', 'BH-1', 'not json', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO testbirds_drafts (scan_id, finding_id, draft_json, updated_at)"
            " VALUES ('s1', 'BH-2', '{\"finding_id\": \"BH-2\", \"scan_id\": \"s1\", \"page_url\": \"u\"}',"
            " '2026-01-01T00:00:00+00:00')"
        )
    assert store.load_draft("s1", "BH-1") is None
    assert [draft.finding_id for draft in store.load_drafts("s1")] == ["BH-2"]


def test_delete_draft_reports_whether_a_row_went(store: ScanStore) -> None:
    store.save_draft(BugDraft(finding_id="BH-1", scan_id="s1", page_url="u"))
    assert store.delete_draft("s1", "BH-1") is True
    assert store.delete_draft("s1", "BH-1") is False


def test_an_old_database_gains_the_drafts_table(store: ScanStore) -> None:
    """A database written before drafts existed must still open and gain the table."""
    with store._connect() as conn:
        conn.execute("DROP TABLE testbirds_drafts")
        assert conn.execute("PRAGMA table_info(scans)").fetchall()
    reopened = ScanStore(store.path)
    reopened.save_draft(BugDraft(finding_id="BH-1", scan_id="s1", page_url="u"))
    assert reopened.draft_ids("s1") == ["BH-1"]
