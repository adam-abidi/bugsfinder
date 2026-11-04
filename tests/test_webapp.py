"""The local web UI: form and JSON entry points, report serving, review labels and drafts."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from bughunter import testbirds, webapp
from bughunter.config import EXTERNAL_BROWSERS
from bughunter.db import ScanStore
from bughunter.models import Severity
from tests.conftest import finding, make_result

BASE = "https://shop.example"
SCAN = "stored-scan"


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch):
    """Keep Playwright out of the UI tests: a job finishes instantly."""

    def fake_run(self: webapp.Job) -> None:
        self.status = "done"

    monkeypatch.setattr(webapp.Job, "_run", fake_run)


@pytest.fixture
def client(tmp_path: Path, stubbed) -> TestClient:
    return TestClient(webapp.create_app(tmp_path / "ui.sqlite3"))


@pytest.fixture
def stored(tmp_path: Path) -> tuple[Path, str, Path]:
    """A scan already in the history database, with its report folder on disk."""
    db = tmp_path / "history.sqlite3"
    directory = tmp_path / SCAN
    (directory / "annotated").mkdir(parents=True)
    (directory / "report.html").write_text("<h1>BugsFinder report</h1>", encoding="utf-8")
    (directory / "annotated" / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "secret.txt").write_text("do not read me", encoding="utf-8")
    result = make_result(SCAN, [
        finding("Broken link", severity=Severity.MAJOR, suggested_fix="Repoint it"),
        finding("Tiny text", severity=Severity.MINOR, category="usability"),
    ], BASE)
    result.output_dir = directory
    ScanStore(db).save_scan(result)
    return db, SCAN, directory


# -------------------------------------------------------------------------- shell


def test_the_ui_offers_the_documented_choices(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    body = page.text
    assert 'name="url"' in body
    for device in ("desktop", "laptop", "tablet", "mobile"):
        assert device in body
    for browser in ("chromium", "firefox", "webkit"):
        assert browser in body
    assert 'value="operagx"' in body and "Opera GX" in body
    assert "polite" in body
    assert "Broken link" not in body                 # no scan has run yet


def test_a_browser_this_machine_cannot_launch_is_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUGHUNTER_OPERAGX_PATH", r"C:\nowhere\opera_gx.exe")
    monkeypatch.setitem(EXTERNAL_BROWSERS["operagx"], "paths", ("~/definitely-not-here",))
    assert client.post("/scan", data={"url": BASE, "browsers": "operagx"}).status_code == 422
    response = client.post("/api/scan", json={"url": BASE, "browsers": ["operagx"]})
    assert response.status_code == 422
    assert "Opera GX was not found" in response.json()["detail"]


def test_healthz_reports_the_build(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok", "version": webapp.__version__}


# -------------------------------------------------------------------------- starting scans


def test_the_form_starts_a_job_and_moves_to_its_page(client: TestClient) -> None:
    response = client.post(
        "/scan",
        data={"url": BASE, "max_pages": "3", "devices": ["mobile"], "polite": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/scans/")
    job_id = location.rsplit("/", 1)[-1]
    page = client.get(location)
    assert page.status_code == 200
    assert job_id in page.text
    status = client.get(f"/api/status/{job_id}").json()
    assert status["status"] == "done"
    assert status["url"] == BASE


def test_the_form_honours_the_polite_checkbox(client: TestClient, monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(
        webapp, "_new_job",
        lambda config, jobs, lock: seen.append(config) or _FakeJob(),
    )
    client.post("/scan", data={"url": BASE, "devices": ["desktop"]}, follow_redirects=False)
    client.post("/scan", data={"url": BASE, "polite": "true"}, follow_redirects=False)
    assert [config.polite for config in seen] == [False, True]


def test_showing_the_browser_window_switches_headless_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window photograph needs a window, which a headless browser never opens."""
    seen: list = []
    monkeypatch.setattr(
        webapp, "_new_job",
        lambda config, jobs, lock: seen.append(config) or _FakeJob(),
    )
    client.post("/scan", data={"url": BASE}, follow_redirects=False)
    client.post("/scan", data={"url": BASE, "headful": "true"}, follow_redirects=False)
    client.post("/api/scan", json={"url": BASE, "headful": True})
    assert [config.headless for config in seen] == [True, False, False]


class _FakeJob:
    scan_id = "fake-1"

    def as_dict(self) -> dict:
        return {"scan_id": "fake-1", "status": "queued"}


def test_a_finished_scan_leaves_a_pdf_in_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PDF is the copy that gets sent to a client, so no scan should finish without it."""
    written: list[list[str]] = []

    class _Engine:
        """A scan that completes without a browser, so only the job's bookkeeping runs."""

        def __init__(self, config, options) -> None:  # noqa: ANN001
            self.result = make_result("job-1", [finding("Broken link")], BASE)
            self.result.output_dir = tmp_path / "job-1"

        def run(self):
            return self

    def spy(result, out_dir, formats=None):  # noqa: ANN001
        written.append(list(formats))
        return {}

    monkeypatch.setattr(webapp, "ScanEngine", _Engine)
    monkeypatch.setattr(webapp, "write_reports", spy)
    config = webapp._config_from(
        {"url": BASE, "devices": ["desktop"], "browsers": ["chromium"]}, tmp_path / "h.sqlite3"
    )
    job = webapp.Job("job-1", config)
    job._run()
    assert job.status == "done"
    assert written == [["html", "pdf", "json", "csv"]]


def test_the_json_api_accepts_the_same_request(client: TestClient) -> None:
    response = client.post("/api/scan", json={"url": BASE, "max_pages": 2, "devices": ["desktop"]})
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "done"                  # the stub completes immediately
    assert client.get(f"/api/status/{body['scan_id']}").status_code == 200


def test_a_bad_target_is_rejected_not_scanned(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webapp.Job, "start", lambda self: None)
    assert client.get("/api/status/nope").status_code == 404
    assert client.get("/scans/nope").status_code == 404
    assert client.post("/api/scan", json={"url": "not-a-url"}).status_code == 422
    assert client.post("/scan", data={"url": "ftp://x"}).status_code == 422


# -------------------------------------------------------------------------- reports


def test_the_report_url_redirects_so_relative_assets_resolve(client: TestClient, stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    response = scoped.get(f"/report/{scan_id}", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"/report/{scan_id}/"
    page = scoped.get(f"/report/{scan_id}/")
    assert page.status_code == 200
    assert "BugsFinder report" in page.text


def test_report_assets_come_from_the_scan_folder(client: TestClient, stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    shot = scoped.get(f"/files/{scan_id}/annotated/shot.png")
    assert shot.status_code == 200
    assert shot.content.startswith(b"\x89PNG")
    assert scoped.get(f"/report/{scan_id}/annotated/shot.png").status_code == 200


def test_a_missing_report_is_regenerated_on_the_fly(stored) -> None:
    db, scan_id, directory = stored
    (directory / "report.html").unlink()
    scoped = TestClient(webapp.create_app(db))
    page = scoped.get(f"/report/{scan_id}/")
    assert page.status_code == 200
    assert "Broken link" in page.text
    assert (directory / "report.html").is_file()


def test_paths_cannot_escape_a_scan_folder(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    for path in (f"/files/{scan_id}/..%2fsecret.txt", f"/files/{scan_id}/../secret.txt",
                 f"/files/{scan_id}/secret.txt", "/report/ghost/"):
        assert scoped.get(path).status_code == 404, path


def test_the_scan_page_shows_a_stored_scan_without_a_live_job(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    page = scoped.get(f"/scans/{scan_id}")
    assert page.status_code == 200
    assert scan_id in page.text


# -------------------------------------------------------------------------- review


def test_the_review_page_lists_findings_for_reclassification(client: TestClient, stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    page = scoped.get(f"/review/{scan_id}")
    assert page.status_code == 200
    assert "Broken link" in page.text and "Tiny text" in page.text
    for label in webapp.REVIEW_LABELS:
        assert label in page.text


def test_a_reviewer_choice_survives_a_reload(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    target = ScanStore(db).load_result(scan_id).findings[0]
    response = scoped.post(f"/review/{scan_id}",
                           data={target.id: "not-a-problem", "submit": "Save"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"/review/{scan_id}?saved=1"
    reloaded = ScanStore(db).load_result(scan_id)
    assert reloaded.findings[0].review_label == "not-a-problem"
    assert "saved" in scoped.get(f"/review/{scan_id}?saved=1").text.lower()


def test_only_known_labels_are_written(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    findings = ScanStore(db).load_result(scan_id).findings
    scoped.post(f"/review/{scan_id}", data={findings[0].id: "wibble", findings[1].id: "bug"})
    labels = [f.review_label for f in ScanStore(db).load_result(scan_id).findings]
    assert labels == ["needs-review", "bug"]


def test_reviewing_an_unknown_scan_is_404(client: TestClient) -> None:
    assert client.get("/review/ghost").status_code == 404
    assert client.post("/review/ghost", data={"x": "bug"}).status_code == 404


# -------------------------------------------------------------------------- testbirds drafts


def _first_id(db: Path, scan_id: str, index: int = 0) -> str:
    return ScanStore(db).load_result(scan_id).findings[index].id


def filled_form(draft: testbirds.BugDraft) -> dict[str, str]:
    """The body a tester would send after ticking every confirmation."""
    body = {
        "area": draft.area,
        "description": draft.description,
        "category": draft.category,
        "occurrence": "Always",
        "severity": "High",
        "kind": "bug",
        "steps": "Open the page.\nClick the broken link.\n",
        "expected": "The page opens.",
        "actual": "The server answers HTTP 404.",
        "screenshots": "screenshots/01-annotated.png\n",
        "submit": "Save",
    }
    body.update({key: "on" for key, _ in testbirds.CONFIRMATIONS})
    return body


def test_the_draft_list_keeps_the_safety_line_on_screen(client: TestClient, stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    page = scoped.get(f"/testbirds/{scan_id}")
    assert page.status_code == 200
    assert "Review before submitting" in page.text
    assert "never logs in and never submits anything to Testbirds" in page.text
    result = ScanStore(db).load_result(scan_id)
    for item in result.findings:
        assert testbirds.draft_for(item, result).title in page.text


def test_the_scan_page_offers_the_drafts(client: TestClient, stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    assert f"/testbirds/{scan_id}" in scoped.get(f"/scans/{scan_id}").text


def test_a_usability_problem_is_listed_as_a_note_not_as_a_bug(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    note_id = _first_id(db, scan_id, 1)
    scoped.post(f"/review/{scan_id}", data={note_id: "usability", "submit": "Save"})
    page = scoped.get(f"/testbirds/{scan_id}")
    assert "Usability notes" in page.text and "not bugs" in page.text
    assert "Bug drafts" in page.text


def test_the_form_page_shows_the_ten_fields_in_form_order(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    page = scoped.get(f"/testbirds/{scan_id}/{_first_id(db, scan_id)}")
    assert page.status_code == 200
    headings = [
        "1. Bug Title", "2. Bug Category", "3. Occurrence", "4. Severity", "5. Quick check",
        "6. Confirmation checkboxes", "7. Steps that led to the Bug",
        "8. Expected and Actual Result", "9. Screenshots", "10. Screencast",
    ]
    positions = [page.text.index(heading) for heading in headings]
    assert positions == sorted(positions)
    for category in testbirds.TESTBIRDS_CATEGORIES:
        assert f'<option value="{category}"' in page.text


def test_no_confirmation_arrives_pre_ticked(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    page = scoped.get(f"/testbirds/{scan_id}/{_first_id(db, scan_id)}")
    for key, _ in testbirds.CONFIRMATIONS:
        fragment = page.text.split(f'name="{key}"', 1)[1].split(">", 1)[0]
        assert "checked" not in fragment, key


def test_an_edit_saved_from_the_form_comes_back_on_the_next_load(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    finding_id = _first_id(db, scan_id)
    draft = testbirds.draft_for(
        ScanStore(db).load_result(scan_id).findings[0], ScanStore(db).load_result(scan_id)
    )
    response = scoped.post(
        f"/testbirds/{scan_id}/{finding_id}", data=filled_form(draft), follow_redirects=False
    )
    assert response.status_code == 303
    saved = ScanStore(db).load_draft(scan_id, finding_id)
    assert saved.steps == ["Open the page.", "Click the broken link."]
    assert saved.kind == "bug" and saved.occurrence == "Always"
    assert saved.title == f"{draft.area} - {draft.description}"
    assert saved.title_valid and all(saved.confirmations.values())
    assert saved.ready, saved.blockers
    assert "Saved to the history database" in scoped.get(
        response.headers["location"]).text


def test_a_box_missing_from_the_body_is_stored_unticked(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    finding_id = _first_id(db, scan_id)
    draft = testbirds.draft_for(
        ScanStore(db).load_result(scan_id).findings[0], ScanStore(db).load_result(scan_id)
    )
    scoped.post(f"/testbirds/{scan_id}/{finding_id}", data=filled_form(draft))
    scoped.post(f"/testbirds/{scan_id}/{finding_id}", data={"area": draft.area})
    saved = ScanStore(db).load_draft(scan_id, finding_id)
    assert not any(saved.confirmations.values())
    assert not saved.duplicate_acknowledged and not saved.screencast_needed


def test_a_value_outside_the_dropdown_options_is_not_saved(stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    finding_id = _first_id(db, scan_id)
    before = ScanStore(db).load_result(scan_id).findings[0]
    scoped.post(
        f"/testbirds/{scan_id}/{finding_id}",
        data={"category": "Security", "severity": "Blocker", "occurrence": "Weekly",
              "kind": "wibble"},
    )
    saved = ScanStore(db).load_draft(scan_id, finding_id)
    assert saved.category == testbirds.suggest_category(before)[0]
    assert saved.occurrence == "Always" and saved.severity == "High"
    assert saved.kind == "needs-review"


def test_the_export_button_writes_the_files_into_the_scan_folder(stored) -> None:
    db, scan_id, directory = stored
    scoped = TestClient(webapp.create_app(db))
    scoped.post(f"/review/{scan_id}", data={_first_id(db, scan_id, 1): "usability"})
    response = scoped.post(f"/testbirds/{scan_id}/export", data={"submit": "Write the files"},
                           follow_redirects=False)
    assert response.status_code == 303
    root = directory / "testbirds"
    assert (root / "usability_notes.md").is_file()
    folders = sorted(path.name for path in root.iterdir() if path.is_dir())
    assert folders == [f"bug_{_first_id(db, scan_id)}"]
    markdown = (root / folders[0] / f"{folders[0]}.md").read_text(encoding="utf-8")
    assert "never submits anything to Testbirds" in markdown
    assert "written" in scoped.get(response.headers["location"]).text


def test_an_unknown_draft_is_404(client: TestClient, stored) -> None:
    db, scan_id, _ = stored
    scoped = TestClient(webapp.create_app(db))
    assert client.get("/testbirds/ghost").status_code == 404
    assert scoped.post("/testbirds/ghost/export").status_code == 404
    assert scoped.get(f"/testbirds/{scan_id}/BH-nope").status_code == 404
    assert scoped.post(f"/testbirds/{scan_id}/BH-nope", data={"area": "x"}).status_code == 404


# -------------------------------------------------------------------------- job bookkeeping


def test_a_job_reports_progress_and_result(stubbed, tmp_path: Path) -> None:
    job = webapp.Job("job-1", webapp.ScanConfig.from_dict({"url": BASE}))
    job.progress.done = 3
    job.progress.total = 8
    assert job.as_dict()["done"] == 3
    assert job.as_dict()["report"] is None
    result = make_result("job-1", [finding("Broken link")], BASE)
    result.output_dir = tmp_path
    job.result = result
    payload: Optional[dict] = job.as_dict()
    assert payload["score"] == pytest.approx(42.0)
    assert payload["findings"] == 1
    assert payload["report"].endswith("report.html")


def test_label_counts_cover_every_option(stubbed) -> None:
    counts = webapp._label_counts(make_result("s", [
        finding("a", review_label="bug"), finding("b"), finding("c", review_label="bug")], BASE))
    assert counts == {"needs-review": 1, "bug": 2, "usability": 0, "not-a-problem": 0}


def test_the_ui_uses_the_history_file_it_was_given(tmp_path: Path, stubbed) -> None:
    db = tmp_path / "explicit.sqlite3"
    scoped = TestClient(webapp.create_app(db))
    assert db.is_file()                              # the store is opened at startup
    assert f'"{db}"' in scoped.get("/").text or str(db) in scoped.get("/").text
    scan_id = scoped.post("/api/scan", json={"url": BASE}).json()["scan_id"]
    assert scoped.get(f"/api/status/{scan_id}").status_code == 200
    assert "no running job ghost" in scoped.get("/api/status/ghost").json()["detail"]
