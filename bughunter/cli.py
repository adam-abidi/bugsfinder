"""BugsFinder command line: ``bughunter scan|report|history|diff|testbirds|config|demo|ui``."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer

from bughunter import DISPLAY_NAME, __version__, scoring
from bughunter.config import (
    ALL_CHECKS,
    BROWSERS,
    DEVICE_PROFILES,
    ScanConfig,
    coerce_list,
    require_browser,
)
from bughunter.db import ScanStore
from bughunter.engine import ScanEngine, ScanOptions, ScanOutcome
from bughunter.models import Finding, ScanResult, Severity
from bughunter.progress import Progress, configure_logging, get_logger
from bughunter.repro import (
    DEFAULT_RUNS,
    apply_captures,
    apply_measurement,
    apply_screencast,
    capture_whole_window,
    measure_occurrence,
    record_screencast,
)
from bughunter.testbirds import (
    MAX_BUGS_PER_REPORT,
    BugDraft,
    KnownBug,
    attach_scan_screenshots,
    draft_for,
    draft_folder,
    drafts_for,
    find_duplicates,
    load_known_bugs,
    rank,
    screencast_requirement,
    split_kinds,
    write_draft,
    write_draft_files,
)
from bughunter.reports import FORMATS, shorturl, write_reports

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help=f"{DISPLAY_NAME} - scan a website for bugs and usability problems.",
)
config_app = typer.Typer(no_args_is_help=True, help="Saved scan profiles (YAML).")
app.add_typer(config_app, name="config")
testbirds_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Drafts that mirror the Testbirds bug-report form. Nothing here is ever sent to "
        "Testbirds - read the fields out of the folder and copy them in by hand."
    ),
)
app.add_typer(testbirds_app, name="testbirds")

SEVERITIES = "/".join(severity.value.lower() for severity in Severity)


def _load_config(
    url: Optional[str], config_path: Optional[Path], overrides: dict[str, object]
) -> ScanConfig:
    """YAML profile (given, or ./bughunter.yaml when present) plus CLI overrides."""
    payload = {key: value for key, value in overrides.items() if value is not None}
    for key in ("devices", "browsers", "check", "allowed_domains"):
        if key in payload:
            payload[key] = coerce_list(payload[key])
    profile = config_path or (Path("bughunter.yaml") if Path("bughunter.yaml").is_file() else None)
    if profile is None:
        if not url:
            raise typer.BadParameter("a target URL is required (or create bughunter.yaml)")
        return ScanConfig.from_dict({"url": url, **payload})
    if url:
        payload["url"] = url
    return ScanConfig.from_yaml(profile, payload)


def _check_browser(engine_name: str) -> None:
    """Turn an unlaunchable browser into a clean CLI error instead of a traceback."""
    try:
        require_browser(engine_name)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--browser") from error


def _run_scan(config: ScanConfig, quiet: bool) -> ScanOutcome:
    """Execute a scan with progress reporting and return its outcome."""
    for engine_name in config.browsers:
        _check_browser(engine_name)
    store = ScanStore(config.db_path)
    total = config.max_pages * len(config.devices) * len(config.browsers)
    progress = Progress(total=total, label="scan", quiet=quiet)
    engine = ScanEngine(
        config,
        ScanOptions(output_root=Path(config.output_dir), store=store, progress=progress, quiet=quiet),
    )
    return engine.run()


def _print_findings(findings: list[Finding], limit: int = 12) -> None:
    """Compact one-line-per-finding table: severity, category, title, page."""
    for finding in sorted(findings, key=lambda f: f.severity.rank)[:limit]:
        typer.echo(
            f"  {finding.severity.value:<9} {finding.category.value:<14} "
            f"{finding.title[:44]:<46} {shorturl(finding.page_url, 22)}"
        )


def _echo_summary(result: ScanResult, written: dict[str, Path], db_path: str) -> None:
    """Print the end-of-scan block shared by ``scan`` and ``demo --scan``."""
    summary = scoring.summary(result.findings, len(result.crawled_urls))
    typer.echo("")
    typer.echo(f"Scan {result.scan_id} of {result.target_url}")
    typer.echo(
        f"  {len(result.crawled_urls)} pages, {len(result.findings)} findings, "
        f"score {result.score}/100 ({scoring.grade(result.score)})"
    )
    typer.echo(
        "  "
        + "  ".join(f"{key}={summary['by_severity'][key]}" for key in [s.value for s in Severity])
    )
    _print_findings(result.findings)
    for name, path in written.items():
        typer.echo(f"  {name:<5} {path}")
    typer.echo(f"  history {db_path}")
    if result.errors:
        typer.echo(f"  {len(result.errors)} scanner note(s) - see the report")


@app.command()
def scan(
    url: Optional[str] = typer.Argument(None, help="Site to scan, e.g. https://example.com"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML profile to load"),
    output: Optional[Path] = typer.Option(None, "--out", "-o", help="Report output folder"),
    max_pages: Optional[int] = typer.Option(None, "--max-pages", min=1, help="Pages to crawl"),
    max_depth: Optional[int] = typer.Option(None, "--max-depth", min=0, help="Crawl depth"),
    device: Optional[str] = typer.Option(
        None, "--device", "-d", help="Device profiles, comma separated: " + ", ".join(DEVICE_PROFILES)
    ),
    browser: Optional[str] = typer.Option(
        None,
        "--browser",
        "-b",
        help="Browsers, comma separated: "
        + ", ".join(BROWSERS)
        + " (operagx drives your locally installed Opera GX)",
    ),
    checks: Optional[str] = typer.Option(
        None, "--check", help="Checks to run (default: all): " + ", ".join(ALL_CHECKS)
    ),
    allow_domain: Optional[str] = typer.Option(
        None, "--allow-domain", help="Extra domain the crawler may visit besides the start host"
    ),
    formats: Optional[str] = typer.Option(
        None, "--format", "-f", help="Report formats, comma separated: " + ", ".join(FORMATS)
    ),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file"),
    impolite: bool = typer.Option(
        False, "--impolite", help="Turn polite mode off: no rate limit, no robots.txt, forms may be used"
    ),
    headful: bool = typer.Option(False, "--headful", help="Show the browser while scanning"),
    fail_on: Optional[str] = typer.Option(
        None, "--fail-on", help=f"Exit 1 when a {SEVERITIES} finding appears (CI gate)"
    ),
    verbose: int = typer.Option(1, "--verbose", "-v", count=True, help="-vv for debug logs"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="No progress bar"),
) -> None:
    """Scan a site and write its report."""
    log = configure_logging(0 if quiet else verbose)
    if impolite:
        log.warning("polite mode is OFF - the scanner will interact with submit-style controls")
    settings = _load_config(
        url,
        config,
        {
            "max_pages": max_pages,
            "max_depth": max_depth,
            "devices": device,
            "browsers": browser,
            "check": checks,
            "allowed_domains": allow_domain,
            "polite": False if impolite else None,
            "headless": False if headful else None,
            "db_path": str(db) if db else None,
            "output_dir": str(output) if output else None,
        },
    )
    outcome = _run_scan(settings, quiet)
    result = outcome.result
    written = write_reports(
        result, result.output_dir, formats=coerce_list(formats) or ["html", "json", "csv"]
    )
    _echo_summary(result, written, settings.db_path)

    if fail_on:
        wanted = Severity.from_str(fail_on)
        if any(finding.severity.rank <= wanted.rank for finding in result.findings):
            typer.echo(f"failing: at least one {wanted.value} finding", err=True)
            raise typer.Exit(code=1)


@app.command()
def report(
    scan_id: str = typer.Argument(..., help="Scan ID from `bughunter history`"),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file"),
    out: Optional[Path] = typer.Option(None, "--out", help="Target folder (default: the scan's own)"),
    formats: Optional[str] = typer.Option(None, "--format", "-f", help="html, pdf, json, csv"),
) -> None:
    """Re-render reports for a stored scan."""
    configure_logging(1)
    store = ScanStore(db or _default_db())
    result = store.load_result(scan_id)
    if result is None:
        typer.echo(f"no scan {scan_id!r} in {store.path}", err=True)
        raise typer.Exit(code=1)
    written = write_reports(
        result, out or result.output_dir, formats=coerce_list(formats) or ["html", "json", "csv"]
    )
    for name, path in written.items():
        typer.echo(f"{name:<5} {path}")


@app.command()
def history(
    db: Optional[Path] = typer.Option(None, "--db"),
    limit: int = typer.Option(15, "--limit", min=1),
    as_json: bool = typer.Option(False, "--json", help="Machine readable output"),
) -> None:
    """List stored scans, newest first."""
    store = ScanStore(db or _default_db())
    scans = store.list_scans(limit)
    if as_json:
        typer.echo(json.dumps([item.as_dict() for item in scans], indent=2))
        return
    if not scans:
        typer.echo(f"no scans stored in {store.path}")
        return
    typer.echo(f"{'scan id':<24} {'score':>6} {'findings':>9} {'pages':>6}  started              target")
    for item in scans:
        typer.echo(
            f"{item.scan_id:<24} {str(item.score if item.score is not None else '-'):>6} "
            f"{item.finding_count:>9} {str(item.pages_crawled if item.pages_crawled is not None else '-'):>6}"
            f"  {item.started_at[:19]:<20} {item.target_url}"
        )


@app.command()
def diff(
    baseline: str = typer.Argument(..., help="Older scan ID"),
    current: str = typer.Argument(..., help="Newer scan ID"),
    db: Optional[Path] = typer.Option(None, "--db"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show which findings are new, fixed or unchanged between two scans."""
    store = ScanStore(db or _default_db())
    result = store.diff(baseline, current)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "baseline": baseline,
                    "current": current,
                    "counts": result.counts,
                    "new": [finding.as_dict() for finding in result.new],
                    "fixed": [finding.as_dict() for finding in result.fixed],
                    "changed": [
                        {
                            "id": new.id,
                            "title": new.title,
                            "from": old.severity.value,
                            "to": new.severity.value,
                        }
                        for old, new in result.changed
                    ],
                },
                indent=2,
            )
        )
        return
    typer.echo(f"{baseline} -> {current}")
    typer.echo(
        f"  new {result.counts['new']}   fixed {result.counts['fixed']}"
        f"   unchanged {result.counts['unchanged']}   rescored {result.counts['changed']}"
    )
    for label, items in (("new", result.new), ("fixed", result.fixed)):
        for finding in items[:15]:
            typer.echo(f"  [{label:<5}] {finding.severity.value:<9} {finding.title[:66]}")
    for old, new in result.changed[:15]:
        typer.echo(f"  [rescored] {old.severity.value} -> {new.severity.value} {new.title[:58]}")


# --- Testbirds drafts -----------------------------------------------------------


def _stored_result(store: ScanStore, scan_id: str) -> ScanResult:
    """Load a stored scan, or stop with a one-line error instead of a traceback."""
    result = store.load_result(scan_id)
    if result is None:
        typer.echo(f"no scan {scan_id!r} in {store.path}", err=True)
        raise typer.Exit(code=1)
    return result


def _finding_by_id(result: ScanResult, finding_id: str) -> Finding:
    """Pick one finding, listing the IDs when the caller typed the wrong one."""
    for finding in result.findings:
        if finding.id == finding_id:
            return finding
    ids = ", ".join(finding.id for finding in result.findings[:15]) or "none"
    typer.echo(f"no finding {finding_id!r} in {result.scan_id} (ids: {ids})", err=True)
    raise typer.Exit(code=1)


def _known_or_exit(path: Optional[Path]) -> list[KnownBug]:
    """Read the CSV of bugs other testers already submitted, for the duplicate check."""
    if path is None:
        return []
    if not path.is_file():
        typer.echo(f"{path} does not exist", err=True)
        raise typer.Exit(code=1)
    return load_known_bugs(path)


def _scan_settings(
    result: ScanResult, browser: Optional[str], device: Optional[str], headful: bool
) -> ScanConfig:
    """The settings this scan ran with, so a re-run replays it the same way."""
    payload = dict(result.config or {})
    payload.setdefault("url", result.target_url)
    if browser:
        payload["browsers"] = coerce_list(browser)
    if device:
        payload["devices"] = coerce_list(device)
    if headful:
        payload["headless"] = False
    return ScanConfig.from_dict(payload)


@dataclass
class _Repro:
    """One stored draft plus what it takes to re-run it in a browser."""

    store: ScanStore
    result: ScanResult
    finding: Finding
    draft: BugDraft
    settings: ScanConfig
    folder: Path

    @property
    def engine(self) -> str:
        return self.settings.browsers[0]

    def finish(self) -> None:
        """Keep the measured field for the review screen and rewrite the text files.

        Only the markdown and JSON are written; captures already in the folder stay.
        """
        self.draft.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.store.save_draft(self.draft)
        for path in write_draft(self.draft, self.result, self.folder):
            typer.echo(f"  wrote {path}")


def _repro_target(
    scan_id: str,
    finding_id: str,
    db: Optional[Path],
    out: Optional[Path],
    browser: Optional[str],
    device: Optional[str],
    headful: bool,
) -> _Repro:
    """Open a stored draft for one of the reproduction commands."""
    configure_logging(1)
    store = ScanStore(db or _default_db())
    result = _stored_result(store, scan_id)
    finding = _finding_by_id(result, finding_id)
    folder = draft_folder(result, finding_id, out)
    draft = store.load_draft(scan_id, finding_id)
    if draft is None:
        draft = attach_scan_screenshots(draft_for(finding, result), finding, result, folder)
    settings = _scan_settings(result, browser, device, headful)
    for engine_name in settings.browsers:
        _check_browser(engine_name)
    return _Repro(store, result, finding, draft, settings, folder)


@testbirds_app.command("export")
def testbirds_export(
    scan_id: str = typer.Argument(..., help="Scan ID from `bughunter history`"),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file"),
    out: Optional[Path] = typer.Option(None, "--out", help="Target folder (default: the scan's own)"),
    known_bugs: Optional[Path] = typer.Option(
        None, "--known-bugs", help="CSV of bugs other testers already submitted"
    ),
    max_bugs: Optional[int] = typer.Option(
        None,
        "--max-bugs",
        min=1,
        help=f"How many drafts to mark "
        f'"Recommended to submit" (default: max_bugs_per_report = {MAX_BUGS_PER_REPORT})',
    ),
) -> None:
    """Write every draft as bug_<id>.md plus .json, in Testbirds form order."""
    configure_logging(1)
    store = ScanStore(db or _default_db())
    result = _stored_result(store, scan_id)
    known = _known_or_exit(known_bugs)
    limit = max_bugs or _scan_settings(result, None, None, False).max_bugs_per_report
    stored = {draft.finding_id: draft for draft in store.load_drafts(scan_id)}
    drafts: list[BugDraft] = []
    for draft in drafts_for(result, known, limit):
        kept = stored.get(draft.finding_id)
        if kept is None:
            drafts.append(draft)
            continue
        if known:
            kept.duplicates = find_duplicates(kept.title, kept.page_url, known)
        drafts.append(kept)
    drafts = rank(drafts, limit)
    written = write_draft_files(drafts, result, out)
    store.save_drafts(drafts)

    buckets = split_kinds(drafts)
    typer.echo(f"Testbirds drafts for scan {result.scan_id} of {result.target_url}")
    typer.echo(
        f"  {len(buckets['bug'])} bug draft(s)  {len(buckets['usability'])} usability note(s)  "
        f"{len(buckets['needs-review'])} not labelled yet"
    )
    for draft in drafts:
        typer.echo(
            f"  {'*' if draft.recommended else ' '} {draft.finding_id:<21} "
            f"{draft.kind:<13} {draft.severity:<9} {draft.title[:50]:<52} "
            f"{shorturl(draft.page_url, 18)}"
        )
        if draft.recommended and not draft.ready:
            typer.echo(f"    {len(draft.blockers)} open: {'; '.join(draft.blockers[:2])}")
    typer.echo("  (* = recommended to submit, up to max_bugs_per_report)")
    typer.echo(f"  folder {draft_folder(result, '_', out).parent}")
    typer.echo(f"  notes  {written['notes'][0]}")
    typer.echo("")
    typer.echo("  Nothing is sent to Testbirds. Copy each field into the form by hand.")
    typer.echo("  Usability problems are not bugs: they stay in usability_notes.md.")


@testbirds_app.command("occurrence")
def testbirds_occurrence(
    scan_id: str = typer.Argument(..., help="Scan ID from `bughunter history`"),
    finding_id: str = typer.Argument(..., help="Finding ID, e.g. BH-4"),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file"),
    out: Optional[Path] = typer.Option(None, "--out", help="Draft folder (default: the scan's own)"),
    browser: Optional[str] = typer.Option(None, "--browser", "-b", help="Browser to re-run with"),
    device: Optional[str] = typer.Option(None, "--device", "-d", help="Device profile to re-run with"),
    runs: int = typer.Option(
        DEFAULT_RUNS, "--runs", min=1, help="Re-productions; the form asks for 5"
    ),
    headful: bool = typer.Option(False, "--headful", help="Show the browser while it re-runs"),
    shots: bool = typer.Option(False, "--shots", help="Keep a capture of every run"),
) -> None:
    """Field 3: re-open the page and count how often the bug comes back."""
    target = _repro_target(scan_id, finding_id, db, out, browser, device, headful)
    measurement = measure_occurrence(
        target.settings,
        target.finding,
        runs=runs,
        engine=target.engine,
        companion_urls=[
            url for url in target.result.crawled_urls if url != target.finding.page_url
        ][:3],
        out_dir=target.folder / "runs" if shots else None,
        capture_shots=shots,
        headless=not headful,
    )
    apply_measurement(target.draft, measurement)
    typer.echo(f"{finding_id}: {measurement.text}")
    if measurement.note:
        typer.echo(f"  {measurement.note}")
    typer.echo(f"  occurrence: {target.draft.occurrence or 'set it by hand'}")
    target.finish()


@testbirds_app.command("captures")
def testbirds_captures(
    scan_id: str = typer.Argument(..., help="Scan ID from `bughunter history`"),
    finding_id: str = typer.Argument(..., help="Finding ID, e.g. BH-4"),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file"),
    out: Optional[Path] = typer.Option(None, "--out", help="Draft folder (default: the scan's own)"),
    browser: Optional[str] = typer.Option(None, "--browser", "-b", help="Browser to capture with"),
    device: Optional[str] = typer.Option(None, "--device", "-d", help="Device profile to capture"),
) -> None:
    """Field 9: re-open the page and capture the visible window at each profile.

    The window is shown, not rendered headless, because the form wants a real capture.
    Playwright only sees the page viewport, so the browser window itself is photographed
    with an OS grab to get the tab strip and the address bar in; a headless session or a
    window that will not paint falls back to the viewport and says so in the warnings.
    """
    target = _repro_target(scan_id, finding_id, db, out, browser, device, True)
    names, warnings = capture_whole_window(
        target.settings,
        target.finding,
        target.folder / "captures",
        devices=target.settings.devices,
        engine=target.engine,
        first_index=len(target.draft.screenshots) + 1,
    )
    apply_captures(target.draft, [f"captures/{name}" for name in names], warnings)
    typer.echo(f"{finding_id}: {len(names)} capture(s)")
    for name in target.draft.screenshots:
        typer.echo(f"  {name}")
    for warning in warnings:
        typer.echo(f"  warning: {warning}", err=True)
    target.finish()


@testbirds_app.command("screencast")
def testbirds_screencast(
    scan_id: str = typer.Argument(..., help="Scan ID from `bughunter history`"),
    finding_id: str = typer.Argument(..., help="Finding ID, e.g. BH-4"),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file"),
    out: Optional[Path] = typer.Option(None, "--out", help="Draft folder (default: the scan's own)"),
    browser: Optional[str] = typer.Option(None, "--browser", "-b", help="Browser to record with"),
    device: Optional[str] = typer.Option(None, "--device", "-d", help="Device profile to record"),
    headful: bool = typer.Option(False, "--headful", help="Show the browser while it records"),
) -> None:
    """Field 10: record the reproduction and hand back an accepted container.

    Nothing unsafe is clicked: the recording only re-does what polite mode allowed.
    """
    target = _repro_target(scan_id, finding_id, db, out, browser, device, headful)
    needed, reason = screencast_requirement(target.finding, target.draft.category)
    target.draft.screencast_needed = target.draft.screencast_needed or needed
    if needed and not target.draft.screencast_reason:
        target.draft.screencast_reason = reason
    recording = record_screencast(
        target.settings,
        target.finding,
        target.folder / "video",
        engine=target.engine,
        device=device,
        headless=not headful,
    )
    apply_screencast(target.draft, recording)
    typer.echo(f"{finding_id}: {target.draft.screencast or 'no uploadable video'}")
    if target.draft.screencast_needed:
        typer.echo(f"  needed: {reason}")
    for step in recording.actions:
        typer.echo(f"  filmed: {step}")
    if recording.raw:
        typer.echo(f"  raw: {recording.raw}")
    if recording.warning:
        typer.echo(f"  warning: {recording.warning}", err=True)
    target.finish()


@config_app.command("show")
def config_show(config: Path = typer.Argument(Path("bughunter.yaml"))) -> None:
    """Print a saved profile."""
    if not config.is_file():
        typer.echo(f"{config} does not exist yet - run `bughunter config init`", err=True)
        raise typer.Exit(code=1)
    typer.echo(config.read_text(encoding="utf-8"))


@config_app.command("init")
def config_init(
    config: Path = typer.Argument(Path("bughunter.yaml")),
    url: Optional[str] = typer.Option(None, "--url", help="Target to store in the profile"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing file"),
) -> None:
    """Write a default profile to edit."""
    if config.exists() and not force:
        typer.echo(f"{config} already exists (use --force to overwrite)", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"wrote {ScanConfig.from_dict({'url': url or 'https://example.com'}).to_yaml(config)}")


@app.command()
def demo(
    port: int = typer.Option(8000, "--port", min=1, max=65535),
    host: str = typer.Option("127.0.0.1", "--host"),
    run_scan: bool = typer.Option(False, "--scan", help="Scan the demo site instead of serving it"),
    formats: Optional[str] = typer.Option(None, "--format", "-f"),
    db: Optional[Path] = typer.Option(None, "--db", help="SQLite history file for the demo scan"),
) -> None:
    """Serve the bundled site with planted bugs, and optionally scan it."""
    from bughunter.demo import DemoServer

    configure_logging(1)
    server = DemoServer(host, port)
    typer.echo(f"demo site on {server.url}")
    if run_scan:
        with server:
            settings = ScanConfig.from_dict(
                {
                    "url": server.url,
                    "max_pages": 8,
                    "db_path": str(db) if db else "reports/demo/bughunter.sqlite3",
                    "output_dir": "reports/demo",
                }
            )
            result = _run_scan(settings, quiet=False).result
            write_reports(result, result.output_dir, formats=coerce_list(formats) or ["html", "pdf"])
            typer.echo(f"report: {result.output_dir / 'report.html'}")
            return
    typer.echo("it carries deliberate bugs: broken links, a 500, a redirect loop, missing")
    typer.echo("alt text, low contrast, overlapping text, a fake viewport page and more.")
    typer.echo("press Ctrl+C to stop")
    server.serve_forever()
    typer.echo("stopped")


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8777, "--port", min=1, max=65535),
    db: Optional[Path] = typer.Option(None, "--db"),
) -> None:
    """Start the local web UI for scans, reports and review labels."""
    import uvicorn

    from bughunter.webapp import create_app

    configure_logging(1)
    get_logger().info(f"{DISPLAY_NAME} UI on http://{host}:{port}")
    uvicorn.run(create_app(db), host=host, port=port, log_level="warning")


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(f"{DISPLAY_NAME} {__version__}")


def _default_db() -> str:
    return ScanConfig.from_dict({"url": "https://example.com"}).db_path


def main() -> None:  # pragma: no cover - console entry point
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
