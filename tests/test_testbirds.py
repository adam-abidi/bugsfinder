"""The Testbirds form model: seven fields of suggestions, the Ready gate and the export.

No browser and no network - this is the pure decision layer. What is pinned here is what
a tester would otherwise have to re-derive by hand: the title format, which of the seven
categories a check maps onto, the U/S/R severity cell, the 1/2-4/5 occurrence bands, the
70% duplicate line, the five confirmations that must never be ticked for the tester, and
the files the export leaves behind.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from bughunter import testbirds
from bughunter.models import Category, Finding, Severity
from conftest import finding, make_result

URL = "https://shop.example/index.html"
SCAN = "20260101-120000-abcdef"


def png(path: Path, colour: tuple[int, int, int] = (200, 30, 30)) -> Path:
    """A one-flat-colour capture, so the blank-area warning has something to flag."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (60, 60), colour).save(path, "PNG")
    return path


def result_with(*findings: Finding) -> Any:
    return make_result(SCAN, list(findings))


def ready_draft(**overrides: Any) -> testbirds.BugDraft:
    """A draft that passes every gate except the ones the test is about."""
    draft = testbirds.BugDraft(
        finding_id="BH-1",
        scan_id=SCAN,
        page_url=URL,
        area="Checkout page",
        description="The pay button answers HTTP 500",
    )
    draft = testbirds.refresh_title(draft)
    draft.category = "Crash"
    draft.occurrence = "Always"
    draft.severity = "Critical"
    draft.kind = "bug"
    draft.steps = ["Open the checkout page.", "Click Pay."]
    draft.expected = "The payment is confirmed."
    draft.actual = "The server answers HTTP 500."
    draft.screenshots = ["screenshots/01-annotated.png"]
    draft.confirmations = {key: True for key, _ in testbirds.CONFIRMATIONS}
    for key, value in overrides.items():
        setattr(draft, key, value)
    return draft


# ------------------------------------------------------------------ field 1: title


def test_a_well_formed_title_needs_no_warning() -> None:
    ok, warning = testbirds.validate_title("Checkout page - The pay button answers HTTP 500")
    assert (ok, warning) == (True, "")


def test_a_title_without_the_separator_is_rejected_with_that_reason() -> None:
    ok, warning = testbirds.validate_title("Checkout page the pay button broke")
    assert not ok
    assert "separator is missing" in warning


def test_a_too_short_area_is_reported_by_length() -> None:
    ok, warning = testbirds.validate_title("Go - the button answers HTTP 500")
    assert not ok
    assert warning == "Area must be 3-60 characters, this one is 2"


def test_a_too_short_description_is_reported_by_length() -> None:
    ok, warning = testbirds.validate_title("Checkout page - hurt")
    assert not ok
    assert warning == "Description must be 5-120 characters, this one is 4"


def test_the_area_is_named_after_the_page_not_the_host() -> None:
    assert testbirds.page_area("https://shop.example/privacy-policy") == "Privacy Policy page"
    assert testbirds.page_area("https://shop.example/index.html") == "Index page"
    assert testbirds.page_area("https://shop.example/") == "Home page"


def test_the_navigation_area_wins_over_the_page_name() -> None:
    item = finding("Menu does not open", check="links", actual="The navigation menu stays closed.")
    assert testbirds.suggest_area(item) == "Navigation Menu"


def test_build_title_does_not_double_the_separator() -> None:
    assert testbirds.build_title("Checkout page - ", " - the button fails") == (
        "Checkout page - the button fails"
    )


def test_a_step_without_an_action_word_is_flagged_not_rewritten() -> None:
    warnings = testbirds.validate_steps(["Open the page.", "The button is grey.", ""])
    assert warnings == [
        "Step 2 does not start with an action word: The button is grey.",
        "Step 3 is empty",
    ]


def test_refresh_title_revalidates_after_an_edit() -> None:
    draft = testbirds.BugDraft(finding_id="BH-1", scan_id=SCAN, page_url=URL)
    draft.area, draft.description = "Checkout page", "Pay button fails"
    draft = testbirds.refresh_title(draft)
    assert draft.title == "Checkout page - Pay button fails"
    assert draft.title_valid and draft.title_warning == ""
    draft.description = "x"
    assert not testbirds.refresh_title(draft).title_valid


# ------------------------------------------------------------------ field 2: category


@pytest.mark.parametrize(
    "check, evidence, expected",
    [
        ("links", {"status": 500}, "Crash"),
        ("links", {"status": 404}, "Malfunction"),
        ("console", {"error": "TypeError"}, "Malfunction"),
        ("performance", {"load_ms": 21_000}, "Loading issues"),
        ("content", {"found": "Recieve"}, "Spelling/Grammar"),
        ("content", {}, "Content issue"),
        ("images", {}, "Content issue"),
        ("layout", {}, "Display Error"),
        ("responsive", {}, "Display Error"),
        ("accessibility", {}, "Other"),
        ("seo", {}, "Content issue"),
        ("interactive", {}, "Malfunction"),
        ("unknown-check", {}, "Other"),
    ],
)
def test_each_check_maps_onto_one_of_the_seven_categories(
    check: str, evidence: dict[str, Any], expected: str
) -> None:
    item = finding("Something is broken", check=check, evidence=evidence)
    category, reason = testbirds.suggest_category(item)
    assert category == expected
    assert reason
    assert category in testbirds.TESTBIRDS_CATEGORIES


def test_a_critical_script_error_is_a_crash_not_a_malfunction() -> None:
    item = finding(
        "Page dies", check="console", severity=Severity.CRITICAL, evidence={"error": "boom"}
    )
    assert testbirds.suggest_category(item)[0] == "Crash"


def test_the_slow_page_reason_quotes_the_measured_seconds() -> None:
    item = finding("Slow page", check="performance", evidence={"load_ms": 18_400})
    category, reason = testbirds.suggest_category(item)
    assert category == "Loading issues"
    assert "18.4 s" in reason and "15 s" in reason


# ------------------------------------------------------------------ field 3: occurrence


@pytest.mark.parametrize(
    "reproduced, runs, expected",
    [(1, 5, "Once"), (2, 5, "Sometimes"), (4, 5, "Sometimes"), (5, 5, "Always")],
)
def test_the_occurrence_bands_follow_the_five_run_rule(
    reproduced: int, runs: int, expected: str
) -> None:
    assert testbirds.occurrence_from_runs(reproduced, runs) == expected


def test_a_static_defect_does_not_need_the_five_runs() -> None:
    occurrence, note = testbirds.suggest_occurrence(finding("Broken link", check="links"))
    assert occurrence == "Always"
    assert "5-run check is optional" in note


def test_an_interaction_defect_is_left_for_the_re_runs_to_set() -> None:
    occurrence, note = testbirds.suggest_occurrence(finding("Tab stuck", check="interactive"))
    assert occurrence == ""
    assert "run the 5 re-checks" in note


def test_the_reproduction_count_is_shown_as_the_form_asks_for_it() -> None:
    draft = testbirds.BugDraft(finding_id="BH-1", scan_id=SCAN, page_url=URL)
    assert draft.occurrence_text == "not re-run yet"
    draft.reproduced, draft.runs = 3, 5
    assert draft.occurrence_text == "Reproduced 3 out of 5 runs"


# ------------------------------------------------------------------ field 4: severity


@pytest.mark.parametrize(
    "category, scanner_severity, expected",
    [
        ("Malfunction", Severity.CRITICAL, "Critical"),
        ("Malfunction", Severity.MINOR, "Low"),
        ("Crash", Severity.MAJOR, "High"),
        # the quoted matrix marks Critical "rarely" for a typo, so it is never suggested
        ("Spelling/Grammar", Severity.CRITICAL, "Medium"),
        ("Display Error", Severity.MINOR, "Low"),
        ("Loading issues", Severity.MAJOR, "High"),
        ("Content issue", Severity.MAJOR, "High"),
        ("Other", Severity.MINOR, "Low"),
    ],
)
def test_the_severity_comes_from_the_matrix_cell(
    category: str, scanner_severity: Severity, expected: str
) -> None:
    item = finding("Something", severity=scanner_severity)
    assert testbirds.severity_suggestion(category, item)[0] == expected


def test_the_reason_names_the_cell_and_says_how_often_it_is_used() -> None:
    item = finding("Something", severity=Severity.CRITICAL)
    severity, reason = testbirds.severity_suggestion("Crash", item)
    assert severity == "Critical"
    assert "'U' cell" in reason and "usually used there" in reason


def test_a_category_without_a_matrix_row_says_which_row_it_borrowed() -> None:
    item = finding("Placeholder copy", severity=Severity.MAJOR)
    severity, reason = testbirds.severity_suggestion("Content issue", item)
    assert severity in testbirds.SEVERITIES
    assert "Content issue has no row in the matrix you quoted, so the Other row was used." in reason


def test_blocking_the_main_task_raises_the_severity_one_step() -> None:
    item = finding("Broken link", severity=Severity.MAJOR)
    plain = testbirds.severity_suggestion("Malfunction", item)[0]
    raised, reason = testbirds.severity_suggestion("Malfunction", item, blocks_main_task=True)
    assert testbirds.SEVERITIES.index(raised) == testbirds.SEVERITIES.index(plain) + 1
    assert "it blocks the visitor's main task" in reason


def test_a_workaround_lowers_a_high_severity_one_step() -> None:
    item = finding("Broken link", severity=Severity.MAJOR)
    lowered, reason = testbirds.severity_suggestion("Malfunction", item, workaround_exists=True)
    assert lowered == "Medium"
    assert "the same information is reachable another way" in reason


def test_the_main_task_is_recognised_from_the_wording() -> None:
    assert testbirds.blocks_task(finding("Checkout button", actual="The basket cannot be paid"))
    assert not testbirds.blocks_task(finding("Heading level", actual="An h3 follows an h1"))


def test_the_report_block_and_a_draft_suggest_the_same_values() -> None:
    """One source for both, or a tester reads one number in the report and another in the draft."""
    blocked = finding("Buy spare part answers HTTP 500", check="interactive")
    quiet = finding("Heading level jumps", check="content", severity=Severity.MINOR)
    assert testbirds.blocks_task(blocked) and not testbirds.blocks_task(quiet)
    result = result_with(blocked, quiet)
    for item in (blocked, quiet):
        draft = testbirds.draft_for(item, result)
        fields = testbirds.fields_for(item)
        assert fields["category"] == draft.category
        assert fields["severity"] == draft.severity
    # the blocked case is exactly where the flag moves the number, so it proves the wiring
    assert fields_for_unadjusted(blocked) != testbirds.fields_for(blocked)["severity"]


def fields_for_unadjusted(item: Any) -> str:
    """What the severity would be if the report forgot the blocks-the-task flag."""
    category = testbirds.suggest_category(item)[0]
    return testbirds.severity_suggestion(category, item)[0]


# ------------------------------------------------------------------ field 5: duplicates


def test_the_known_bugs_csv_is_read_with_its_platform_column_names(tmp_path: Path) -> None:
    csv_path = tmp_path / "bugs.csv"
    csv_path.write_text(
        "Bug Title,Page URL,Category,Severity\n"
        '"Checkout page - Pay button fails",https://shop.example/checkout,Crash,Critical\n'
        '"No title row",https://shop.example/other,Malfunction,High\n',
        encoding="utf-8",
    )
    known = testbirds.load_known_bugs(csv_path)
    assert [item.title for item in known] == [
        "Checkout page - Pay button fails",
        "No title row",
    ]
    assert known[0].page == "https://shop.example/checkout"
    assert known[0].category == "Crash" and known[0].severity == "Critical"


def test_an_identical_bug_on_the_same_page_scores_one_hundred_percent() -> None:
    known = [testbirds.KnownBug("Checkout page - Pay button fails", URL)]
    matches = testbirds.find_duplicates("Checkout page - Pay button fails", URL, known)
    assert len(matches) == 1
    assert matches[0].percent == 100


def test_the_same_words_on_another_page_still_cross_the_warning_line() -> None:
    known = [testbirds.KnownBug("Checkout page - Pay button fails", "https://shop.example/other")]
    matches = testbirds.find_duplicates("Checkout page - Pay button fails", URL, known)
    assert matches[0].title_score == 1.0
    assert matches[0].page_score < 1.0
    assert matches[0].score >= testbirds.DUPLICATE_THRESHOLD


def test_a_different_page_and_different_words_stay_below_the_warning() -> None:
    known = [testbirds.KnownBug("Home page - the banner is misaligned", URL)]
    assert testbirds.find_duplicates("Checkout page - Pay button fails", URL, known) == []


def test_a_known_bug_without_a_page_is_matched_on_words_alone() -> None:
    known = [testbirds.KnownBug("Checkout page - Pay button fails")]
    matches = testbirds.find_duplicates("Checkout page - Pay button fails", URL, known)
    assert matches[0].percent == 100 and matches[0].page_score == 0.0


def test_the_closest_match_is_listed_first() -> None:
    known = [
        testbirds.KnownBug("Index page - the footer link is broken", URL),
        testbirds.KnownBug("Index page - the header link is broken", URL),
    ]
    matches = testbirds.find_duplicates("Index page - the header link is broken", URL, known)
    assert matches[0].known.title.startswith("Index page - the header")


# ------------------------------------------------------------------ field 9: captures


def test_the_scan_captures_are_copied_and_numbered(tmp_path: Path) -> None:
    shot = png(tmp_path / "annotated.png")
    page_shot = png(tmp_path / "desktop.png")
    item = finding("Broken link", screenshot=shot)
    result = result_with(item)
    result.pages[0].screenshot = page_shot
    names, warnings = testbirds.collect_screenshots(item, result, tmp_path / "out")
    assert names == ["01-annotated.png", "02-desktop-chromium.png"]
    assert all((tmp_path / "out" / name).is_file() for name in names)
    assert warnings and "one flat colour" in warnings[0]


def test_a_white_page_with_content_is_not_called_blank(tmp_path: Path) -> None:
    """A live window shot of a white site is mostly one colour: that is the site, not a paint failure."""
    image = Image.new("RGB", (1296, 988), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, 1296, 80], fill=(24, 24, 24))
    for row in range(8):
        draw.text((40, 150 + row * 60), "Real copy on a white background", fill=(20, 20, 20))
    path = tmp_path / "window.png"
    image.save(path, "PNG")
    assert testbirds.looks_blank(path) is None
    assert testbirds.looks_blank(png(tmp_path / "flat.png")) == 1.0


def test_a_finding_with_no_capture_says_so_instead_of_shipping_an_empty_folder(
    tmp_path: Path,
) -> None:
    item = finding("Broken link")
    names, warnings = testbirds.collect_screenshots(item, result_with(item), tmp_path / "out")
    assert names == []
    assert warnings == ["No screenshot was captured for this finding"]


def test_recollecting_never_overwrites_a_capture_the_tester_took(tmp_path: Path) -> None:
    item = finding("Broken link", screenshot=png(tmp_path / "annotated.png"))
    result = result_with(item)
    draft = testbirds.draft_for(item, result)
    draft.screenshots = ["screenshots/01-mine.png"]
    draft.screenshot_warnings = ["kept"]
    folder = tmp_path / "bug"
    testbirds.attach_scan_screenshots(draft, item, result, folder)
    assert draft.screenshots == ["screenshots/01-mine.png"]
    assert draft.screenshot_warnings == ["kept"]
    assert not (folder / "screenshots").exists()


def test_a_fresh_draft_picks_up_the_scan_captures(tmp_path: Path) -> None:
    item = finding("Broken link", screenshot=png(tmp_path / "annotated.png"))
    result = result_with(item)
    draft = testbirds.draft_for(item, result)
    assert draft.screenshots == []
    testbirds.attach_scan_screenshots(draft, item, result, tmp_path / "bug")
    assert draft.screenshots[0].startswith("screenshots/01-")


# ------------------------------------------------------------------ field 10: screencast


@pytest.mark.parametrize(
    "check, category, expected",
    [
        ("links", "Crash", True),
        ("links", "Malfunction", True),
        ("performance", "Loading issues", True),
        ("interactive", "Other", True),
        ("responsive", "Display Error", False),
        ("seo", "Content issue", False),
    ],
)
def test_the_screencast_is_required_for_moving_defects_only(
    check: str, category: str, expected: bool
) -> None:
    needed, reason = testbirds.screencast_requirement(finding("Something", check=check), category)
    assert needed is expected
    assert reason


def test_a_still_image_cannot_prove_a_broken_video() -> None:
    item = finding("Player", check="content", actual="The video never starts.")
    needed, reason = testbirds.screencast_requirement(item, "Other")
    assert needed
    assert "seen and heard" in reason


# ------------------------------------------------------------------ ranking


def test_certainty_is_higher_for_hard_evidence_than_for_a_text_guess() -> None:
    hard = testbirds.certainty_of(finding("Broken link", check="links", evidence={"status": 404}))
    soft = testbirds.certainty_of(finding("Odd copy", check="content"))
    assert hard[0] == 0.95
    assert soft[0] < hard[0]
    assert hard[1] and soft[1]


def test_only_three_drafts_are_recommended_and_the_best_evidence_wins() -> None:
    drafts = [
        testbirds.BugDraft(finding_id=f"BH-{n}", scan_id=SCAN, page_url=URL, certainty=n / 10)
        for n in range(6)
    ]
    ordered = testbirds.rank(drafts, max_bugs=3)
    assert [draft.finding_id for draft in ordered[:3]] == ["BH-5", "BH-4", "BH-3"]
    assert sum(draft.recommended for draft in ordered) == 3


def test_a_severity_tie_is_broken_by_certainty_then_id() -> None:
    drafts = [
        testbirds.BugDraft(finding_id="BH-a", scan_id=SCAN, page_url=URL, certainty=0.5,
                           severity="Critical"),
        testbirds.BugDraft(finding_id="BH-b", scan_id=SCAN, page_url=URL, certainty=0.5,
                           severity="Low"),
    ]
    assert [draft.finding_id for draft in testbirds.rank(drafts)] == ["BH-a", "BH-b"]


def test_a_usability_problem_is_never_recommended_as_a_bug() -> None:
    drafts = [
        testbirds.BugDraft(finding_id=f"BH-{n}", scan_id=SCAN, page_url=URL, certainty=0.9,
                           kind="usability")
        for n in range(4)
    ]
    assert not any(draft.recommended for draft in testbirds.rank(drafts))


def test_the_kinds_are_split_so_notes_never_reach_the_bug_form() -> None:
    drafts = [
        testbirds.BugDraft(finding_id="BH-1", scan_id=SCAN, page_url=URL, kind="bug"),
        testbirds.BugDraft(finding_id="BH-2", scan_id=SCAN, page_url=URL, kind="usability"),
        testbirds.BugDraft(finding_id="BH-3", scan_id=SCAN, page_url=URL, kind="not-a-problem"),
        testbirds.BugDraft(finding_id="BH-4", scan_id=SCAN, page_url=URL, kind="needs-review"),
    ]
    buckets = testbirds.split_kinds(drafts)
    assert {key: [draft.finding_id for draft in value] for key, value in buckets.items()} == {
        "bug": ["BH-1"], "usability": ["BH-2"], "not-a-problem": ["BH-3"], "needs-review": ["BH-4"]
    }


# ------------------------------------------------------------------ the Ready gate


def test_a_complete_draft_is_ready_to_copy_into_the_form() -> None:
    draft = ready_draft()
    assert draft.ready, draft.blockers


def test_the_five_confirmations_start_unticked_and_each_one_blocks() -> None:
    draft = ready_draft()
    draft.confirmations = {key: False for key, _ in testbirds.CONFIRMATIONS}
    assert len(draft.blockers) == len(testbirds.CONFIRMATIONS)
    assert all(blocker.startswith("Unchecked:") for blocker in draft.blockers)


def test_an_unanswered_quick_check_is_the_first_thing_the_tester_must_set() -> None:
    assert ready_draft(kind="needs-review").blockers == [
        "Quick check unanswered: is this a bug or a usability problem?"
    ]


def test_a_usability_problem_stays_out_of_the_bug_form() -> None:
    blockers = ready_draft(kind="usability").blockers
    assert blockers == ["Usability problem - goes in the usability notes, not the bug form"]
    assert ready_draft(kind="not-a-problem").blockers == [
        "Marked as not a problem - excluded from the bug form"
    ]


def test_a_duplicate_blocks_until_the_tester_confirms_it_is_new() -> None:
    draft = ready_draft()
    draft.duplicates = [
        testbirds.DuplicateMatch(
            known=testbirds.KnownBug("Checkout page - Pay button fails", URL),
            score=0.82, title_score=0.82, page_score=0.82,
        )
    ]
    assert draft.blockers == ["Possible duplicate (82% similar) - confirm before submitting"]
    draft.duplicate_acknowledged = True
    assert draft.ready


def test_a_required_screencast_blocks_until_a_file_is_named() -> None:
    draft = ready_draft(screencast_needed=True, screencast_reason="Crash cannot be proven with a still image.")
    assert draft.blockers == ["Screencast required: Crash cannot be proven with a still image."]
    draft.screencast = "video/BH-1-screencast.mp4"
    assert draft.ready


@pytest.mark.parametrize("field_name", ["category", "occurrence", "severity"])
def test_a_value_outside_the_dropdown_options_is_rejected(field_name: str) -> None:
    draft = ready_draft(**{field_name: "Not an option"})
    assert draft.blockers


def test_the_screenshot_count_has_both_a_floor_and_a_ceiling() -> None:
    assert "Between 1 and 10 screenshots are required" in ready_draft(screenshots=[]).blockers
    too_many = ready_draft(screenshots=[f"screenshots/{n:02d}.png" for n in range(11)])
    assert "Between 1 and 10 screenshots are required" in too_many.blockers
    assert len(ready_draft(screenshots=["screenshots/01.png"] * 10).blockers) == 0


def test_steps_and_both_results_are_required() -> None:
    assert "No steps to reproduce" in ready_draft(steps=[]).blockers
    assert "Expected and Actual results are both required" in ready_draft(actual="").blockers


# ------------------------------------------------------------------ the export


def test_a_draft_carries_every_suggestion_the_form_asks_for() -> None:
    item = finding(
        "Broken link",
        check="links",
        severity=Severity.CRITICAL,
        evidence={"status": 500},
        actual="The link answers HTTP 500.",
        expected="The page opens.",
        steps=["Open the index page.", "Click the Boom link.", "Note the server answer."],
        suggested_fix="Repoint the link.",
    )
    draft = testbirds.draft_for(item, result_with(item))
    assert draft.finding_id == item.id
    assert draft.title_valid and draft.category == "Crash"
    assert draft.severity == "Critical" and draft.occurrence == "Always"
    assert draft.certainty == 0.95
    assert draft.screencast_needed and draft.screencast_reason
    assert draft.step_warnings == []
    assert draft.suggested_fix == "Repoint the link."
    assert draft.device == "desktop" and draft.browser == "chromium"
    assert draft.kind == "needs-review"
    assert not any(draft.confirmations.values())


def test_the_export_writes_one_folder_per_bug_plus_the_notes(tmp_path: Path) -> None:
    bug = finding("Broken link", check="links", severity=Severity.CRITICAL,
                  evidence={"status": 500}, screenshot=png(tmp_path / "annotated.png"))
    note = finding("Tiny text", category="usability", review_label="usability",
                   severity=Severity.COSMETIC, check="content")
    result = result_with(bug, note)
    drafts = testbirds.drafts_for(result, max_bugs=3)
    written = testbirds.write_draft_files(drafts, result, tmp_path / "out")

    folder = tmp_path / "out" / "testbirds" / f"bug_{bug.id}"
    assert (folder / f"bug_{bug.id}.md") in written["md"]
    assert (folder / f"bug_{bug.id}.json") in written["json"]
    assert written["notes"] == [tmp_path / "out" / "testbirds" / "usability_notes.md"]
    assert written["screenshot"] and written["screenshot"][0].parent == folder / "screenshots"


def test_a_usability_problem_gets_no_bug_folder(tmp_path: Path) -> None:
    note = finding("Tiny text", category="usability", review_label="usability",
                   check="content", actual="The fine print is 9 px.")
    result = result_with(note)
    drafts = testbirds.drafts_for(result)
    written = testbirds.write_draft_files(drafts, result, tmp_path / "out")
    assert written["md"] == [] and written["json"] == []
    assert not (tmp_path / "out" / "testbirds" / f"bug_{note.id}").exists()
    assert "Tiny text" not in written["notes"][0].read_text(encoding="utf-8")
    assert "The fine print is 9 px." in written["notes"][0].read_text(encoding="utf-8")


def test_the_markdown_lists_the_fields_in_form_order(tmp_path: Path) -> None:
    item = finding("Broken link", check="links", evidence={"status": 404})
    result = result_with(item)
    draft = testbirds.draft_for(item, result)
    text = testbirds.render_markdown(draft, result)
    order = [
        "# Bug Title", "## Bug Category", "## Occurrence", "## Severity", "## Quick check",
        "## Confirmation checkboxes", "## Steps that led to the Bug", "## Expected Result",
        "## Actual Result", "## Screenshots", "## Screencast", "## Ready to submit?",
    ]
    assert [text.index(heading) for heading in order] == sorted(
        text.index(heading) for heading in order
    )
    assert f"{draft.title}\n" in text
    assert "- [ ] I checked this is a Bug and not a Usability issue" in text
    assert "never submits anything to Testbirds" in text
    assert "- Recommended to submit: no" in text


def test_the_json_round_trips_with_its_duplicates(tmp_path: Path) -> None:
    item = finding("Broken link", check="links", evidence={"status": 404})
    result = result_with(item)
    first = testbirds.draft_for(item, result)
    known = [testbirds.KnownBug(first.title, first.page_url)]
    draft = testbirds.draft_for(item, result, known)
    paths = testbirds.write_draft(draft, result, tmp_path / "bug")
    payload = json.loads(paths[1].read_text(encoding="utf-8"))
    restored = testbirds.BugDraft.from_dict(payload)
    assert restored.title == draft.title
    assert restored.duplicates[0].known.title == draft.title
    assert restored.duplicates[0].percent == 100
    assert restored.confirmations == {key: False for key, _ in testbirds.CONFIRMATIONS}


def test_the_usability_notes_are_kept_apart_from_the_bugs() -> None:
    note = finding("Tiny text", category="usability", review_label="usability", check="content",
                   actual="The fine print is 9 px.", expected="At least 12 px.")
    result = result_with(note)
    drafts = testbirds.drafts_for(result)
    text = testbirds.render_usability_notes(drafts, result)
    assert "**not** Testbirds bug reports" in text
    assert drafts[0].title in text
    assert "The fine print is 9 px." in text
    assert "Nothing marked as a usability problem." not in text


def test_the_notes_say_so_when_nothing_was_marked(tmp_path: Path) -> None:
    result = result_with(finding("Broken link", check="links", evidence={"status": 404}))
    text = testbirds.render_usability_notes(testbirds.drafts_for(result), result)
    assert "Nothing marked as a usability problem." in text


def test_the_draft_folder_defaults_to_the_scan_output_dir() -> None:
    result = result_with(finding("Broken link"))
    assert testbirds.draft_folder(result, "BH-1") == Path("reports") / SCAN / "testbirds" / "bug_BH-1"
    assert testbirds.draft_folder(result, "BH-1", Path("elsewhere")).parent.name == "testbirds"
