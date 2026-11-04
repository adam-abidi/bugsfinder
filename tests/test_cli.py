"""The command line: argument handling, exit codes and the CI gate - no browser needed."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from bughunter import cli, testbirds
from bughunter.db import ScanStore
from bughunter.engine import ScanOutcome
from bughunter.models import Severity
from tests.conftest import START, finding, make_result

BASE = "https://shop.example"
runner = CliRunner()


def invoke(*args: str):
    return runner.invoke(cli.app, list(args), catch_exceptions=False)


@pytest.fixture
def history_db(tmp_path: Path) -> Path:
    db = tmp_path / "history.sqlite3"
    store = ScanStore(db)
    baseline = make_result("scan-a", [
        finding("Broken link", severity=Severity.MAJOR),
        finding("Old typo", severity=Severity.MINOR),
    ], BASE)
    current = make_result("scan-b", [
        finding("Broken link", severity=Severity.CRITICAL),
        finding("Missing alt text", severity=Severity.MINOR),
    ], BASE)
    for result in (baseline, current):
        result.output_dir = tmp_path / result.scan_id
        store.save_scan(result)
    return db


# -------------------------------------------------------------------------- basics


def test_version_reports_the_installed_build() -> None:
    result = invoke("version")
    assert result.exit_code == 0
    assert result.output.startswith("BugsFinder ")


def test_bare_command_shows_the_help() -> None:
    result = runner.invoke(cli.app, [])
    assert "scan" in result.output and "diff" in result.output


def test_a_scan_without_a_target_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)                      # no bughunter.yaml here
    with pytest.raises(typer.BadParameter):
        cli._load_config(None, None, {})
    result = invoke("scan")
    assert result.exit_code != 0
    assert "url" in result.output.lower()


# -------------------------------------------------------------------------- scan


@pytest.fixture
def fake_engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    captured: dict[str, object] = {}

    def install(findings: list) -> dict[str, object]:
        def run_scan(config: cli.ScanConfig, quiet: bool) -> ScanOutcome:
            captured["config"] = config
            captured["quiet"] = quiet
            result = make_result("scan-live", findings, BASE)
            result.output_dir = tmp_path / "reports" / "scan-live"
            result.score = 61.5
            return ScanOutcome(result=result, directory=result.output_dir)

        monkeypatch.setattr(cli, "_run_scan", run_scan)
        monkeypatch.chdir(tmp_path)
        return captured

    return install


def test_scan_prints_the_summary_and_writes_the_default_formats(fake_engine, tmp_path: Path) -> None:
    captured = fake_engine([finding("Broken link", severity=Severity.MAJOR, check="links")])
    result = invoke("scan", BASE, "--max-pages", "3", "--quiet")
    assert result.exit_code == 0, result.output
    assert captured["config"].max_pages == 3
    assert captured["quiet"] is True
    assert "Scan scan-live of https://shop.example" in result.output
    assert "score 61.5/100" in result.output
    assert "Major=1" in result.output
    out = tmp_path / "reports" / "scan-live"
    assert {p.name for p in out.iterdir()} >= {"report.html", "report.json", "findings.csv"}


def test_comma_lists_from_the_command_line_stay_lists(fake_engine) -> None:
    captured = fake_engine([])
    invoke("scan", BASE, "--device", "desktop,mobile", "--browser", "chromium,firefox",
           "--check", "links,seo", "--allow-domain", "cdn.example,shop.example")
    config = captured["config"]
    assert config.devices == ["desktop", "mobile"]
    assert config.browsers == ["chromium", "firefox"]
    assert config.check == ["links", "seo"]
    assert "cdn.example" in config.effective_allowed_domains
    assert "shop.example" in config.effective_allowed_domains      # the start host never drops out


def test_impolite_and_headful_only_flip_their_own_switches(fake_engine) -> None:
    captured = fake_engine([])
    invoke("scan", BASE, "--impolite", "--headful", "--format", "json")
    config = captured["config"]
    assert config.polite is False and config.headless is False
    assert config.requests_per_second == 1.5                       # only the click guard changes


def test_the_ci_gate_exits_non_zero_on_the_requested_severity(fake_engine, tmp_path: Path) -> None:
    fake_engine([finding("Broken link", severity=Severity.MAJOR)])
    assert invoke("scan", BASE, "--fail-on", "critical").exit_code == 0
    strict = invoke("scan", BASE, "--fail-on", "major", "-f", "json")
    assert strict.exit_code == 1
    assert "at least one Major finding" in strict.output


def test_a_profile_file_feeds_the_scan(tmp_path: Path, fake_engine) -> None:
    profile = tmp_path / "team.yaml"
    cli.ScanConfig.from_dict({"url": BASE, "max_pages": 4, "devices": ["tablet"]}).to_yaml(profile)
    captured = fake_engine([])
    invoke("scan", "--config", str(profile))
    assert captured["config"].max_pages == 4
    assert captured["config"].devices == ["tablet"]


# -------------------------------------------------------------------------- history


def test_history_lists_stored_scans_newest_first(history_db: Path) -> None:
    result = invoke("history", "--db", str(history_db))
    assert result.exit_code == 0
    # both scans share one timestamp, so the insert order decides
    assert result.output.index("scan-b") < result.output.index("scan-a")


def test_history_has_a_machine_readable_mode(history_db: Path) -> None:
    rows = json.loads(invoke("history", "--db", str(history_db), "--json").output)
    assert [row["scan_id"] for row in rows] == ["scan-b", "scan-a"]
    assert rows[0]["finding_count"] == 2


def test_history_sorts_by_when_the_scan_ran_not_by_id(tmp_path: Path) -> None:
    store = ScanStore(tmp_path / "h.sqlite3")
    older = make_result("aaa-older", [finding("Broken link")], BASE)
    newer = make_result("zzz-newer", [finding("Broken link")], BASE)
    older.started_at = START - timedelta(days=2)
    newer.started_at = START
    for result in (newer, older):                       # inserted in the opposite order
        result.output_dir = tmp_path / result.scan_id
        store.save_scan(result)
    rows = json.loads(invoke("history", "--db", str(tmp_path / "h.sqlite3"),
                             "--json").output)
    assert [row["scan_id"] for row in rows] == ["zzz-newer", "aaa-older"]


def test_history_on_a_fresh_database_says_so(tmp_path: Path) -> None:
    out = invoke("history", "--db", str(tmp_path / "nothing.sqlite3")).output
    assert "no scans stored" in out


# -------------------------------------------------------------------------- diff


def test_the_diff_separates_new_fixed_and_rescored(history_db: Path) -> None:
    out = invoke("diff", "scan-a", "scan-b", "--db", str(history_db)).output
    assert "new 1" in out and "fixed 1" in out and "rescored 1" in out
    assert "Missing alt text" in out and "Old typo" in out
    assert "Major -> Critical" in out


def test_the_diff_can_be_read_by_a_machine(history_db: Path) -> None:
    payload = json.loads(invoke("diff", "scan-a", "scan-b", "--db", str(history_db),
                                "--json").output)
    assert payload["counts"] == {"new": 1, "fixed": 1, "changed": 1, "unchanged": 0}
    assert [f["title"] for f in payload["new"]] == ["Missing alt text"]
    assert [f["title"] for f in payload["fixed"]] == ["Old typo"]
    assert payload["changed"][0]["title"] == "Broken link"
    assert payload["changed"][0]["from"] == "Major" and payload["changed"][0]["to"] == "Critical"


# -------------------------------------------------------------------------- report


def test_report_re_renders_a_stored_scan(history_db: Path, tmp_path: Path) -> None:
    out = tmp_path / "export"
    result = invoke("report", "scan-a", "--db", str(history_db), "--out", str(out),
                    "-f", "html,csv")
    assert result.exit_code == 0
    assert (out / "report.html").is_file() and (out / "findings.csv").is_file()
    assert "html" in result.output and "csv" in result.output


def test_reporting_an_unknown_scan_id_fails_plainly(history_db: Path) -> None:
    result = invoke("report", "nope", "--db", str(history_db))
    assert result.exit_code == 1
    assert "no scan 'nope'" in result.output


def test_an_unknown_format_is_named_not_ignored(history_db: Path) -> None:
    with pytest.raises(ValueError, match="unknown report format"):
        invoke("report", "scan-a", "--db", str(history_db), "-f", "xml")


# -------------------------------------------------------------------------- testbirds drafts


def test_the_testbirds_group_says_it_never_submits() -> None:
    result = invoke("testbirds", "--help")
    assert result.exit_code == 0
    for name in ("export", "occurrence", "captures", "screencast"):
        assert name in result.output
    # the help is wrapped by the console, so compare on one line
    assert "Nothing here is ever sent to Testbirds" in " ".join(result.output.split())


def test_export_writes_one_folder_per_draft_and_stars_the_top_three(
    history_db: Path, tmp_path: Path
) -> None:
    out = tmp_path / "tb"
    result = invoke("testbirds", "export", "scan-b", "--db", str(history_db), "--out", str(out))
    assert result.exit_code == 0, result.output
    assert sum(1 for line in result.output.splitlines() if line.startswith("  *")) == 2
    assert "Nothing is sent to Testbirds" in result.output
    root = out / "testbirds"
    folders = sorted(path.name for path in root.iterdir() if path.is_dir())
    assert len(folders) == 2
    for name in folders:
        assert (root / name / f"{name}.md").is_file()
        assert (root / name / f"{name}.json").is_file()
    assert (root / "usability_notes.md").is_file()


def test_export_honours_a_smaller_bug_limit(history_db: Path, tmp_path: Path) -> None:
    result = invoke("testbirds", "export", "scan-b", "--db", str(history_db),
                    "--out", str(tmp_path / "tb"), "--max-bugs", "1")
    assert result.exit_code == 0
    assert sum(1 for line in result.output.splitlines() if line.startswith("  *")) == 1


def test_a_known_bug_from_the_csv_blocks_the_draft_until_it_is_confirmed(
    history_db: Path, tmp_path: Path
) -> None:
    csv_path = tmp_path / "known.csv"
    csv_path.write_text(
        "Bug Title,Page URL\nIndex page - It does not,https://shop.example/index.html\n",
        encoding="utf-8",
    )
    result = invoke("testbirds", "export", "scan-b", "--db", str(history_db),
                    "--out", str(tmp_path / "tb"), "--known-bugs", str(csv_path))
    assert result.exit_code == 0
    assert "100% similar" in result.output


def test_export_reads_the_drafts_the_reviewer_already_saved(history_db: Path, tmp_path: Path) -> None:
    store = ScanStore(history_db)
    saved = store.load_result("scan-b").findings[0]
    draft = testbirds.draft_for(saved, store.load_result("scan-b"))
    draft.area, draft.description = "Checkout page", "The pay button answers HTTP 500"
    draft = testbirds.refresh_title(draft)
    store.save_draft(draft)
    result = invoke("testbirds", "export", "scan-b", "--db", str(history_db),
                    "--out", str(tmp_path / "tb"))
    assert result.exit_code == 0
    assert "Checkout page - The pay button answers HTTP 500" in result.output
    markdown = next((tmp_path / "tb" / "testbirds").glob("bug_*/*.md")).read_text(encoding="utf-8")
    assert "Checkout page - The pay button answers HTTP 500" in markdown


def test_exporting_an_unknown_scan_names_it(history_db: Path) -> None:
    result = invoke("testbirds", "export", "ghost", "--db", str(history_db))
    assert result.exit_code == 1
    assert "ghost" in result.output


def test_a_missing_known_bugs_file_stops_before_the_export(
    history_db: Path, tmp_path: Path
) -> None:
    result = invoke("testbirds", "export", "scan-b", "--db", str(history_db),
                    "--known-bugs", str(tmp_path / "nope.csv"))
    assert result.exit_code == 1
    assert "does not exist" in result.output


# -------------------------------------------------------------------------- config


def test_config_init_then_show(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    created = invoke("config", "init", "--url", BASE)
    assert created.exit_code == 0 and "wrote" in created.output
    assert (tmp_path / "bughunter.yaml").is_file()
    assert BASE in invoke("config", "show").output


def test_config_init_refuses_to_clobber_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bughunter.yaml").write_text("url: https://keep.me\n", encoding="utf-8")
    assert invoke("config", "init").exit_code == 1
    assert "keep.me" in (tmp_path / "bughunter.yaml").read_text(encoding="utf-8")
    assert invoke("config", "init", "--force", "--url", BASE).exit_code == 0
    assert BASE in (tmp_path / "bughunter.yaml").read_text(encoding="utf-8")


def test_config_show_on_a_missing_file_points_at_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = invoke("config", "show", "nothing.yaml")
    assert result.exit_code == 1 and "config init" in result.output
