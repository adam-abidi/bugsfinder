"""Report rendering: HTML sections, CSV columns, JSON export and format handling."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest

from bughunter import reports
from bughunter.models import Category, Finding, Severity
from tests.conftest import finding, make_result

CLEAN = "https://shop.example"


def sample(*, shot: Any = None) -> Any:
    findings = [
        finding("Broken link on the product page", severity=Severity.CRITICAL,
                category=Category.BUG, check="links",
                occurrences=[f"{CLEAN}/index.html", f"{CLEAN}/about.html"],
                steps=["Open the home page.", "Click Products.", "Read the 404."],
                suggested_fix="Point the menu at the live URL.",
                screenshot=shot),
        finding("Text too small to read", severity=Severity.MINOR, category=Category.USABILITY,
                check="layout", review_label="usability-problem"),
    ]
    return make_result("scan-01", findings, CLEAN, screenshot=shot)


# -------------------------------------------------------------------------- html


def test_the_html_report_answers_every_question_a_reviewer_asks(tmp_path: Path) -> None:
    shot = tmp_path / "annotated" / "BH-links-1.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"not-a-real-png")
    result = make_result(
        "scan-01",
        [finding("Broken link on the product page", severity=Severity.CRITICAL, check="links",
                 expected="The page loads.", actual="HTTP 404.",
                 suggested_fix="Point the menu at the live URL.",
                 steps=["Open the home page.", "Click Products."])],
        CLEAN,
        screenshot=shot,
    )
    result.output_dir = tmp_path
    html = reports.render_html(result)
    assert "Executive summary" in html
    assert "Broken link on the product page" in html
    assert "Bug or usability problem?" in html
    for label in ("Steps to reproduce", "Expected result", "Actual result", "Suggested fix"):
        assert label in html
    assert "<li>Click Products.</li>" in html
    assert "Screenshot gallery" in html
    # portable: the image is addressed relative to the report file, not absolutely
    assert 'src="annotated/BH-links-1.png"' in html
    assert str(tmp_path) not in html


def test_the_summary_counts_by_severity_category_and_page(tmp_path: Path) -> None:
    result = sample()
    result.output_dir = tmp_path
    context = reports.template_context(result)
    summary = context["summary"]
    assert summary["by_severity"]["Critical"] == 1
    assert summary["by_severity"]["Minor"] == 1
    assert summary["by_category"]["Bug"] == 1
    assert summary["findings"] == 2
    assert summary["pages"] == 2
    assert summary["blockers"] == 1
    assert summary["needs_review"] == 1
    assert 0 <= summary["score"] <= 100
    assert context["polite"] is True
    html = reports.render_html(result)
    assert "scan-01" in html and CLEAN in html


def test_merged_findings_list_every_page_they_appear_on(tmp_path: Path) -> None:
    result = sample()
    result.output_dir = tmp_path
    html = reports.render_html(result)
    assert "Pages affected" in html
    assert "/about.html" in html
    assert "usability-problem" in html


def test_a_capture_only_shows_up_in_the_gallery_once_the_file_exists(tmp_path: Path) -> None:
    missing = sample()
    missing.output_dir = tmp_path
    assert "No screenshots were captured." in reports.render_html(missing)
    assert reports.template_context(missing)["gallery"] == {}


def test_the_gallery_shows_the_live_window_next_to_the_page_render(tmp_path: Path) -> None:
    page_shot = tmp_path / "screenshots" / "desktop-chromium-index.html.png"
    window_shot = page_shot.with_name(f"{page_shot.stem}-window.png")
    for shot in (page_shot, window_shot):
        shot.parent.mkdir(parents=True, exist_ok=True)
        shot.write_bytes(b"png")
    result = sample(shot=page_shot)
    result.output_dir = tmp_path
    result.pages[0].window_screenshot = window_shot

    assert reports.template_context(result)["gallery"]["desktop"] == [page_shot, window_shot]
    html = reports.render_html(result)
    assert "live browser window, address bar visible" in html
    assert "page render" in html


def test_a_window_shot_alone_still_fills_the_gallery(tmp_path: Path) -> None:
    page_shot = tmp_path / "shots" / "desktop.png"
    window_shot = tmp_path / "shots" / "desktop-window.png"
    window_shot.parent.mkdir(parents=True)
    window_shot.write_bytes(b"png")
    result = sample(shot=page_shot)          # the page render was never written
    result.output_dir = tmp_path
    result.pages[0].window_screenshot = window_shot
    assert reports.template_context(result)["gallery"]["desktop"] == [window_shot]


def test_the_evidence_says_whether_the_address_bar_is_in_it(tmp_path: Path) -> None:
    shot = tmp_path / "annotated" / "BH-links-1.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"not-a-real-png")
    result = sample(shot=shot)
    result.output_dir = tmp_path

    result.findings[0].evidence["capture"] = "live browser window"
    assert "tab strip and address bar included" in reports.render_html(result)

    result.findings[0].evidence["capture"] = "full page render"
    html = reports.render_html(result)
    assert "no address bar" in html


def test_html_escapes_copy_that_looks_like_markup(tmp_path: Path) -> None:
    result = make_result("scan-02", [finding('<script>alert("x")</script>')])
    result.output_dir = tmp_path
    html = reports.render_html(result)
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html


def test_the_report_carries_the_shared_design_layer_and_its_own_filters(tmp_path: Path) -> None:
    """One token sheet for the UI and the report; filters are a screen-only nicety."""
    result = sample()
    result.output_dir = tmp_path
    html = reports.render_html(result)
    assert "--critical:#bf0f43" in html                   # same red as the web UI
    assert 'class="ring' in html                           # score ring, not a bare number
    assert 'data-severity="Critical"' in html             # severity toggles
    assert "@media print" in html
    assert ".finding[hidden], .pagegroup[hidden] { display:block !important; }" in html


# -------------------------------------------------------------------------- csv


def test_the_csv_has_one_row_per_finding_with_the_review_columns(tmp_path: Path) -> None:
    result = sample()
    path = reports.write_csv(result, tmp_path / "findings.csv")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(reports.CSV_COLUMNS)
        rows = list(reader)
    assert len(rows) == 2
    assert rows[0]["severity"] == "Critical"          # worst first
    assert rows[0]["category"] == "Bug"
    assert rows[0]["occurrences"] == f"{CLEAN}/index.html; {CLEAN}/about.html"
    assert rows[0]["review_label"] == "needs-review"
    assert rows[1]["review_label"] == "usability-problem"
    assert rows[0]["suggested_fix"]                    # the fix column is never dropped


# ------------------------------------------------------------------ the form's own lists


def test_every_finding_shows_the_three_testbirds_lists(tmp_path: Path) -> None:
    """Category, occurrence and severity as the tester's form names them, on each card."""
    result = sample()
    result.output_dir = tmp_path
    html = reports.render_html(result)
    assert html.count("Testbirds form") == 2
    assert "Bug Category:</b> Malfunction" in html      # the critical broken link
    assert "Occurrence:</b> Always" in html
    assert "Severity:</b> Critical" in html
    assert "Bug Category:</b> Display Error" in html    # the minor layout problem
    assert "Occurrence:</b> not measured" in html       # nothing was re-run five times
    assert "Severity:</b> Low" in html
    assert "is usually used there" in html              # the reason travels with the value


def test_the_csv_carries_the_form_columns_next_to_the_scanner_ones(tmp_path: Path) -> None:
    result = sample()
    path = reports.write_csv(result, tmp_path / "findings.csv")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["tb_category"] == "Malfunction"
    assert rows[0]["tb_occurrence"] == "Always"
    assert rows[0]["tb_severity"] == "Critical"
    # the scanner's own scale is untouched beside it
    assert rows[0]["severity"] == "Critical" and rows[0]["category"] == "Bug"
    assert rows[1]["tb_category"] == "Display Error" and rows[1]["severity"] == "Minor"


def test_the_json_export_holds_the_same_three_values(tmp_path: Path) -> None:
    result = sample()
    payload = json.loads(reports.write_json(result, tmp_path / "report.json").read_text(
        encoding="utf-8"
    ))
    first = payload["findings"][0]["testbirds"]
    assert first["category"] == "Malfunction"
    assert first["occurrence"] == "Always"
    assert first["severity"] == "Critical"
    assert first["severity_reason"]


# -------------------------------------------------------------------------- json


def test_the_json_export_round_trips_into_a_finding_list(tmp_path: Path) -> None:
    result = sample()
    payload = json.loads(reports.write_json(result, tmp_path / "report.json").read_text("utf-8"))
    assert payload["scan_id"] == "scan-01"
    assert payload["score"] == pytest.approx(42.0)
    assert len(payload["findings"]) == 2
    assert payload["findings"][0]["severity"] == "Critical"
    assert payload["pages_crawled"] == 2
    assert payload["crawled_urls"] == [f"{CLEAN}/index.html", f"{CLEAN}/about.html"]
    assert payload["skipped_urls"] == [f"{CLEAN}/private"]
    rebuilt = [Finding.from_dict(item) for item in payload["findings"]]
    assert [f.id for f in rebuilt] == [f.id for f in result.findings]
    assert rebuilt[0].scope["devices"] == ["desktop"]
    assert rebuilt[0].url_count == 2


# -------------------------------------------------------------------------- formats


def test_write_reports_only_writes_what_was_asked_for(tmp_path: Path) -> None:
    result = sample()
    written = reports.write_reports(result, tmp_path / "out", formats=["html", "csv"])
    assert sorted(written) == ["csv", "html"]
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["findings.csv", "report.html"]


def test_an_unknown_format_is_rejected_before_anything_is_written(tmp_path: Path) -> None:
    result = sample()
    with pytest.raises(ValueError, match="unknown report format"):
        reports.write_reports(result, tmp_path / "nope", formats=["html", "docx"])
    assert not (tmp_path / "nope").exists()


def test_an_export_folder_stays_self_contained(tmp_path: Path) -> None:
    origin = tmp_path / "scan-01"
    (origin / "annotated").mkdir(parents=True)
    (origin / "annotated" / "BH-1.png").write_bytes(b"x")
    (origin / "screenshots").mkdir()
    (origin / "screenshots" / "desktop.png").write_bytes(b"y")
    (origin / "other").mkdir()
    result = sample()
    result.output_dir = origin
    reports.write_reports(result, tmp_path / "export", formats=["html"])
    assert (tmp_path / "export" / "annotated" / "BH-1.png").is_file()
    assert (tmp_path / "export" / "screenshots" / "desktop.png").is_file()
    assert not (tmp_path / "export" / "other").exists()
    assert result.output_dir == tmp_path / "export"


def test_pdf_failure_is_reported_without_losing_the_other_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(html_path: Path, pdf_path: Path) -> Path:
        raise RuntimeError("no chromium here")

    monkeypatch.setattr(reports, "write_pdf", boom)
    result = sample()
    written = reports.write_reports(result, tmp_path, formats=["html", "pdf", "json"])
    assert sorted(written) == ["html", "json"]
    assert result.errors[-1] == "PDF export failed: no chromium here"


def test_pdf_uses_the_html_that_was_just_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def fake_write_pdf(html_path: Path, pdf_path: Path) -> Path:
        seen.append(html_path)
        pdf_path.write_bytes(b"%PDF-1.4")
        return pdf_path

    monkeypatch.setattr(reports, "write_pdf", fake_write_pdf)
    written = reports.write_reports(sample(), tmp_path, formats=["pdf"])
    assert written["pdf"].read_bytes().startswith(b"%PDF")
    assert seen == [tmp_path / "report.html"]


# -------------------------------------------------------------------------- helpers


def test_urls_are_shortened_from_the_tail_so_the_host_stays_visible() -> None:
    assert reports.shorturl("https://shop.example/products/hero-board") == (
        "shop.example/products/hero-board"
    )
    assert reports.shorturl("not a url") == "not a url"
    long = "https://shop.example/" + "a" * 200
    assert reports.shorturl(long, 40).startswith("…")
    assert reports.shorturl(long, 40).endswith("a" * 40)


def test_screenshot_paths_become_relative_when_they_can(tmp_path: Path) -> None:
    base = tmp_path / "scan-01"
    inside = base / "annotated" / "a.png"
    outside = tmp_path / "elsewhere" / "a.png"
    assert reports._relpath(inside, base) == "annotated/a.png"
    assert reports._relpath(outside, base) == outside.as_posix()
    assert reports._relpath(inside, None) == inside.as_posix()


def test_long_values_are_clipped_not_wrapped() -> None:
    assert reports._clip("x" * 300, 20) == "x" * 19 + "…"
    assert reports._clip({"a": 1}) == '{"a": 1}'
