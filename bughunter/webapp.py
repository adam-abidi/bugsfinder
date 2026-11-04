"""BugsFinder local web UI: start scans, watch progress, read reports, label findings.

Deliberately small - a form, a status page and a review screen on top of the same
:class:`~bughunter.db.ScanStore` the CLI writes to. Bind it to localhost only.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from bughunter import DISPLAY_NAME, TAGLINE, __version__, scoring
from bughunter.config import (
    ALL_CHECKS,
    ScanConfig,
    browser_label,
    browser_options,
    check_options,
    device_options,
    require_browser,
)
from bughunter.db import ScanStore
from bughunter.engine import ScanEngine, ScanOptions
from bughunter.models import Finding, ScanResult
from bughunter.progress import Progress
from bughunter.reports import write_reports
from bughunter.testbirds import (
    CONFIRMATIONS,
    MAX_BUGS_PER_REPORT,
    OCCURRENCES,
    SCREENSHOT_RULES,
    SEVERITIES,
    TESTBIRDS_CATEGORIES,
    VIDEO_FORMATS,
    BugDraft,
    draft_for,
    rank,
    refresh_title,
    split_kinds,
    write_draft_files,
)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
# the report's browser names ("Opera GX", not "operagx") in the UI as well
TEMPLATES.env.filters["browserlabel"] = browser_label

REVIEW_LABELS = ("needs-review", "bug", "usability", "not-a-problem")


class Job:
    """One scan started from the UI, running in its own thread."""

    def __init__(self, scan_id: str, config: ScanConfig) -> None:
        self.scan_id = scan_id
        self.config = config
        self.status = "queued"
        self.error = ""
        self.progress = Progress(total=config.max_pages * len(config.devices) * len(config.browsers),
                                 label="scan", quiet=True)
        self.result: Optional[ScanResult] = None
        self.started_at = datetime.now(timezone.utc)
        self.thread = threading.Thread(target=self._run, name=f"bughunter-{scan_id}", daemon=True)

    def start(self) -> "Job":
        self.thread.start()
        return self

    def _run(self) -> None:
        self.status = "running"
        try:
            store = ScanStore(self.config.db_path)
            outcome = ScanEngine(
                self.config,
                ScanOptions(
                    output_root=Path(self.config.output_dir),
                    store=store,
                    progress=self.progress,
                    scan_id=self.scan_id,
                    quiet=True,
                ),
            ).run()
            self.result = outcome.result
            # every format, PDF included: printing one takes seconds and it is the copy
            # a client or another tester actually gets sent
            write_reports(
                self.result, self.result.output_dir, formats=["html", "pdf", "json", "csv"]
            )
            self.status = "done"
        except Exception as error:  # pragma: no cover - surfaced in the UI
            self.error = str(error).splitlines()[0][:300]
            self.status = "failed"

    def as_dict(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "status": self.status,
            "url": self.config.url,
            "done": self.progress.done,
            "total": self.progress.total,
            "note": self.progress.note,
            "error": self.error,
            "score": self.result.score if self.result else None,
            "findings": len(self.result.findings) if self.result else None,
            "report": str(self.result.output_dir / "report.html") if self.result else None,
        }


class ScanRequest(BaseModel):
    """JSON body accepted by ``POST /api/scan``."""

    url: str
    max_pages: int = 8
    max_depth: int = 2
    devices: list[str] = ["desktop", "mobile"]
    browsers: list[str] = ["chromium"]
    checks: Optional[list[str]] = None
    polite: bool = True
    headful: bool = False


async def _form(request: Request) -> dict[str, list[str]]:
    """Parse an urlencoded HTML form with stdlib only (no python-multipart needed)."""
    body = (await request.body()).decode("utf-8", "replace")
    return parse_qs(body, keep_blank_values=True)


def _first(fields: dict[str, list[str]], key: str, default: Any) -> Any:
    values = fields.get(key)
    return values[0] if values else default


def _config_from(payload: dict[str, Any], db_path: Path | str) -> ScanConfig:
    data = {
        "url": str(payload.get("url", "")).strip(),
        "max_pages": int(payload.get("max_pages") or 8),
        "max_depth": int(payload.get("max_depth") or 2),
        "devices": payload.get("devices") or ["desktop"],
        "browsers": payload.get("browsers") or ["chromium"],
        "polite": bool(payload.get("polite", True)),
        "db_path": str(db_path),
    }
    if payload.get("headful"):
        data["headless"] = False
    checks = payload.get("checks")
    if checks:
        data["check"] = checks
    config = ScanConfig.from_dict(data)
    # catch a browser this machine cannot launch before a job is queued
    for engine in config.browsers:
        require_browser(engine)
    return config


def _lines(value: str) -> list[str]:
    """One entry per non-blank line, for the list-shaped fields of the review form."""
    return [line.strip() for line in (value or "").splitlines() if line.strip()]


def _apply_form(draft: BugDraft, form: dict[str, list[str]]) -> BugDraft:
    """Copy the tester's edits off the review form onto the draft, field by field.

    A checkbox missing from the body was not ticked: nothing here is pre-filled on the
    tester's behalf, and the five confirmations stay a human decision.
    """
    draft.area = str(_first(form, "area", draft.area)).strip()
    draft.description = str(_first(form, "description", draft.description)).strip()
    for name, allowed in (
        ("category", TESTBIRDS_CATEGORIES),
        ("occurrence", OCCURRENCES),
        ("severity", SEVERITIES),
    ):
        value = _first(form, name, getattr(draft, name))
        if value in allowed:
            setattr(draft, name, str(value))
    kind = _first(form, "kind", draft.kind)
    if kind in REVIEW_LABELS:
        draft.kind = str(kind)
    draft.workaround_exists = "workaround_exists" in form
    draft.blocks_main_task = "blocks_main_task" in form
    draft.duplicate_acknowledged = "duplicate_acknowledged" in form
    for key, _ in CONFIRMATIONS:
        draft.confirmations[key] = key in form
    if "steps" in form:
        draft.steps = _lines(_first(form, "steps", ""))
    draft.expected = str(_first(form, "expected", draft.expected)).strip()
    draft.actual = str(_first(form, "actual", draft.actual)).strip()
    if "screenshots" in form:
        draft.screenshots = _lines(_first(form, "screenshots", ""))
    draft.screencast_needed = "screencast_needed" in form
    draft.screencast = str(_first(form, "screencast", draft.screencast)).strip()
    draft.screencast_reason = str(_first(form, "screencast_reason", draft.screencast_reason)).strip()
    return refresh_title(draft)


def create_app(db_path: Optional[Path | str] = None) -> FastAPI:
    """Build the FastAPI application; ``db_path`` defaults to the configured history file."""
    default_db = str(db_path) if db_path else ScanConfig.from_dict(
        {"url": "https://example.com"}
    ).db_path
    store = ScanStore(default_db)
    jobs: dict[str, Job] = {}
    lock = threading.Lock()

    app = FastAPI(title=DISPLAY_NAME, version=__version__, docs_url=None, redoc_url=None)

    def context(request: Request, **extra: Any) -> dict[str, Any]:
        base = {
            "request": request,
            "product": DISPLAY_NAME,
            "tagline": TAGLINE,
            "version": __version__,
            "db_path": str(store.path),
            # so a screen can colour a score the same way the report does
            "grade": scoring.grade,
        }
        base.update(extra)
        return base

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "ui.html.jinja",
            context(
                request,
                active="new",
                devices=device_options(),
                browsers=browser_options(),
                checks=check_options(),
                jobs=sorted(jobs.values(), key=lambda j: j.started_at, reverse=True),
                scans=store.list_scans(20),
            ),
        )

    @app.post("/scan")
    async def start_scan(request: Request) -> RedirectResponse:
        fields = await _form(request)
        try:
            config = _config_from(
                {
                    "url": fields.get("url", [""])[0],
                    "max_pages": _first(fields, "max_pages", 8),
                    "max_depth": _first(fields, "max_depth", 2),
                    "devices": fields.get("devices", ["desktop"]),
                    "browsers": fields.get("browsers", ["chromium"]),
                    "checks": fields.get("checks", list(ALL_CHECKS)),
                    "polite": _first(fields, "polite", "false") == "true",
                    "headful": _first(fields, "headful", "false") == "true",
                },
                store.path,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        job = _new_job(config, jobs, lock)
        return RedirectResponse(f"/scans/{job.scan_id}", status_code=303)

    @app.post("/api/scan")
    def start_scan_api(payload: ScanRequest) -> JSONResponse:
        try:
            config = _config_from(payload.model_dump(), store.path)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        job = _new_job(config, jobs, lock)
        return JSONResponse(job.as_dict(), status_code=202)

    @app.get("/api/status/{scan_id}")
    def status(scan_id: str) -> dict[str, Any]:
        job = jobs.get(scan_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"no running job {scan_id}")
        return job.as_dict()

    @app.get("/scans/{scan_id}", response_class=HTMLResponse)
    def scan_page(request: Request, scan_id: str) -> HTMLResponse:
        job = jobs.get(scan_id)
        stored = store.load_result(scan_id)
        if job is None and stored is None:
            raise HTTPException(status_code=404, detail=f"unknown scan {scan_id}")
        return TEMPLATES.TemplateResponse(
            request,
            "scan.html.jinja",
            context(
                request,
                active="history",
                job=job.as_dict() if job else None,
                result=stored,
                scan_id=scan_id,
                refresh=job is not None and job.status in ("queued", "running"),
            ),
        )

    def _scan_dir(scan_id: str) -> Path:
        summary = store.get_scan(scan_id)
        if summary is None or not summary.output_dir:
            raise HTTPException(status_code=404, detail=f"unknown scan {scan_id}")
        return Path(summary.output_dir).resolve()

    def _artefact(scan_id: str, relpath: str) -> FileResponse:
        """Serve one file from a scan's output directory, refusing to escape it."""
        root = _scan_dir(scan_id)
        target = (root / relpath).resolve()
        if not str(target).startswith(str(root)) or not target.is_file():
            raise HTTPException(status_code=404, detail=f"no file {relpath} in scan {scan_id}")
        return FileResponse(target)

    @app.get("/report/{scan_id}", include_in_schema=False)
    def report_redirect(scan_id: str) -> RedirectResponse:
        """Send browsers to the trailing-slash URL so relative assets resolve."""
        return RedirectResponse(f"/report/{scan_id}/", status_code=303)

    @app.get("/report/{scan_id}/", response_class=HTMLResponse)
    def report_page(scan_id: str) -> FileResponse:
        directory = _scan_dir(scan_id)
        html = directory / "report.html"
        if not html.is_file():
            result = store.load_result(scan_id)
            if result is None:  # pragma: no cover - get_scan already checked
                raise HTTPException(status_code=404, detail=f"unknown scan {scan_id}")
            write_reports(result, directory, formats=["html"])
        return FileResponse(html, media_type="text/html")

    @app.get("/report/{scan_id}/{path:path}", include_in_schema=False)
    def report_asset(scan_id: str, path: str) -> FileResponse:
        return _artefact(scan_id, path)

    @app.get("/files/{scan_id}/{path:path}")
    def artefact(scan_id: str, path: str) -> FileResponse:
        """Serve screenshots and annotations next to a report."""
        return _artefact(scan_id, path)

    @app.get("/review/{scan_id}", response_class=HTMLResponse)
    async def review(request: Request, scan_id: str) -> HTMLResponse:
        result = store.load_result(scan_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"unknown scan {scan_id}")
        return TEMPLATES.TemplateResponse(
            request,
            "review.html.jinja",
            context(
                request,
                active="history",
                result=result,
                labels=REVIEW_LABELS,
                counts=_label_counts(result),
                saved=request.query_params.get("saved") == "1",
            ),
        )

    @app.post("/review/{scan_id}")
    async def save_review(request: Request, scan_id: str) -> RedirectResponse:
        if store.get_scan(scan_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown scan {scan_id}")
        form = await _form(request)
        for finding_id, values in form.items():
            if finding_id == "submit":
                continue
            value = values[0] if values else ""
            if value in REVIEW_LABELS:
                store.set_review_label(scan_id, finding_id, value)
        return RedirectResponse(f"/review/{scan_id}?saved=1", status_code=303)

    def _result_or_404(scan_id: str) -> ScanResult:
        result = store.load_result(scan_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"unknown scan {scan_id}")
        return result

    def _max_bugs(result: ScanResult) -> int:
        """How many drafts the scan's own profile wants recommended."""
        try:
            settings = ScanConfig.from_dict({**(result.config or {}), "url": result.target_url})
        except ValueError:
            return MAX_BUGS_PER_REPORT
        return settings.max_bugs_per_report

    def _drafts(result: ScanResult) -> list[BugDraft]:
        """Stored drafts win - they hold the tester's edits and ticked confirmations."""
        stored = {draft.finding_id: draft for draft in store.load_drafts(result.scan_id)}
        return rank(
            [stored.get(finding.id) or draft_for(finding, result) for finding in result.findings],
            _max_bugs(result),
        )

    def _draft_to_edit(scan_id: str, finding_id: str) -> tuple[ScanResult, Finding, BugDraft]:
        result = _result_or_404(scan_id)
        finding = next((f for f in result.findings if f.id == finding_id), None)
        if finding is None:
            raise HTTPException(status_code=404, detail=f"no finding {finding_id} in {scan_id}")
        return result, finding, store.load_draft(scan_id, finding_id) or draft_for(finding, result)

    @app.get("/testbirds/{scan_id}", response_class=HTMLResponse)
    def testbirds_list(request: Request, scan_id: str) -> HTMLResponse:
        """The review-before-submitting list: every draft, bugs and notes kept apart."""
        result = _result_or_404(scan_id)
        drafts = _drafts(result)
        return TEMPLATES.TemplateResponse(
            request,
            "testbirds.html.jinja",
            context(
                request,
                active="history",
                result=result,
                drafts=drafts,
                buckets=split_kinds(drafts),
                ready=sum(1 for draft in drafts if draft.ready and draft.kind == "bug"),
                limit=_max_bugs(result),
                saved=request.query_params.get("saved") == "1",
                written=request.query_params.get("written") == "1",
            ),
        )

    @app.post("/testbirds/{scan_id}/export", include_in_schema=False)
    def testbirds_write(request: Request, scan_id: str) -> RedirectResponse:
        """Write bug_<id>.md, .json and the screenshots - files only, never a submission."""
        result = _result_or_404(scan_id)
        if result.output_dir is None:
            raise HTTPException(status_code=409, detail=f"scan {scan_id} has no output folder")
        write_draft_files(_drafts(result), result)
        return RedirectResponse(f"/testbirds/{scan_id}?written=1", status_code=303)

    @app.get("/testbirds/{scan_id}/{finding_id}", response_class=HTMLResponse)
    def testbirds_form(request: Request, scan_id: str, finding_id: str) -> HTMLResponse:
        """The form view: all ten fields in Testbirds order, each with its own Copy button."""
        result, finding, draft = _draft_to_edit(scan_id, finding_id)
        return TEMPLATES.TemplateResponse(
            request,
            "testbird_form.html.jinja",
            context(
                request,
                active="history",
                result=result,
                finding=finding,
                draft=draft,
                categories=TESTBIRDS_CATEGORIES,
                occurrences=OCCURRENCES,
                severities=SEVERITIES,
                labels=REVIEW_LABELS,
                confirmations=CONFIRMATIONS,
                rules=SCREENSHOT_RULES,
                video_formats=VIDEO_FORMATS,
                saved=request.query_params.get("saved") == "1",
            ),
        )

    @app.post("/testbirds/{scan_id}/{finding_id}")
    async def testbirds_save(request: Request, scan_id: str, finding_id: str) -> RedirectResponse:
        result, finding, draft = _draft_to_edit(scan_id, finding_id)
        store.save_draft(_apply_form(draft, await _form(request)))
        return RedirectResponse(f"/testbirds/{scan_id}/{finding_id}?saved=1", status_code=303)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app


def _new_job(config: ScanConfig, jobs: dict[str, Job], lock: threading.Lock) -> Job:
    from bughunter.engine import new_scan_id

    scan_id = new_scan_id()
    job = Job(scan_id, config)
    with lock:
        jobs[scan_id] = job
    job.start()
    return job


def _label_counts(result: ScanResult) -> dict[str, int]:
    counts = {label: 0 for label in REVIEW_LABELS}
    for finding in result.findings:
        counts[finding.review_label] = counts.get(finding.review_label, 0) + 1
    return counts
