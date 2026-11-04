"""Scan orchestrator: crawl, capture, run checks, annotate, score and persist.

The engine owns the browser and the polite-mode throttle; check modules only ever
see a :class:`~bughunter.checks.base.CheckContext`.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from bughunter.annotator import annotate_findings
from bughunter.browser import Session, TrackedPage
from bughunter.config import ScanConfig, require_browser
from bughunter.crawler import CrawlNode, RobotsCache, crawl, normalize_url
from bughunter.checks import entries_for, run_check
from bughunter.checks.base import CheckContext, PageSnapshot, build_snapshot_script
from bughunter.checks.links import PROBE_KEY as LinkProbeKey
from bughunter.checks.links import LinkProbe
from bughunter.db import ScanStore
from bughunter.models import Category, Finding, PageResult, ScanResult, Severity
from bughunter.progress import Progress, get_logger
from bughunter import scoring
from bughunter.windowcapture import WindowShot

SNAPSHOT_SCRIPT = build_snapshot_script()


def new_scan_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


@dataclass
class ScanOptions:
    """Runtime switches that are not part of the saved YAML profile."""

    output_root: Path = Path("reports")
    store: Optional[ScanStore] = None
    progress: Optional[Any] = None
    scan_id: Optional[str] = None
    on_event: Optional[Callable[[str, dict[str, Any]], None]] = None
    screenshot: bool = True
    quiet: bool = False


@dataclass
class ScanOutcome:
    """Result of a run plus the artefacts written to disk."""

    result: ScanResult
    directory: Path
    screenshots: list[Path] = field(default_factory=list)


class ScanEngine:
    """Runs one complete scan of a site."""

    def __init__(self, config: ScanConfig, options: Optional[ScanOptions] = None) -> None:
        self.config = config
        self.options = options or ScanOptions()
        self.log = get_logger()
        self.progress = self.options.progress or Progress(
            total=config.max_pages, label="pages", quiet=self.options.quiet
        )
        self.snapshots: list[PageSnapshot] = []
        self.findings: list[Finding] = []
        self.visited: list[str] = []
        self.skipped: list[tuple[str, str]] = []
        self.errors: list[str] = []
        self._links: dict[str, list[str]] = {}
        self._css_widths: dict[str, float] = {}
        self._window_shots: dict[str, WindowShot] = {}

    @property
    def combos(self) -> list[tuple[str, str]]:
        """Every (browser, device) pair the page-level checks should run on."""
        return [(browser, device) for browser in self.config.browsers for device in self.config.devices]

    def run(self) -> ScanOutcome:
        """Execute the scan end to end and return the stored result."""
        # fail on a missing browser before crawling, annotating and storing anything
        for engine in self.config.browsers:
            require_browser(engine)
        scan_id = self.options.scan_id or new_scan_id()
        directory = Path(self.options.output_root) / scan_id
        shots_dir = directory / "screenshots"
        annotated_dir = directory / "annotated"
        started = datetime.now(timezone.utc)
        self.log.info("scan %s of %s (%d device/browser profile(s))", scan_id, self.config.url,
                      len(self.combos))

        if self.options.progress is None:
            self.progress = Progress(
                total=self.config.max_pages * len(self.combos),
                label=f"scan {scan_id}",
                quiet=self.options.quiet,
            )
        else:
            # a caller-supplied bar (the web UI polls it) is retargeted, not replaced
            self.progress = self.options.progress
            self.progress.total = self.config.max_pages * len(self.combos)
            self.progress.label = f"scan {scan_id}"
        shared: dict[str, Any] = {"throttle": None, "scan_stats": {}}

        with Session(self.config) as session:
            shared["throttle"] = session.throttle
            robots = RobotsCache(self.config)
            probe = LinkProbe(self.config, robots)
            shared[LinkProbeKey] = probe
            try:
                self._crawl_and_capture(session, robots, shots_dir, shared)
            finally:
                probe.close()

        self._run_scan_level_checks(shots_dir, shared)
        merged = _merge(self.findings)
        css_widths = {normalize_url(url): width for url, width in self._css_widths.items()}
        if self.options.screenshot and merged:
            annotate_findings(merged, annotated_dir, css_widths, window_shots=self._window_shots)

        result = ScanResult(
            scan_id=scan_id,
            target_url=self.config.url,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            findings=merged,
            pages=[_page_result(s) for s in self.snapshots],
            crawled_urls=list(dict.fromkeys(self.visited)),
            skipped_urls=[url for url, _ in self.skipped],
            devices=sorted({s.device for s in self.snapshots}),
            browsers=sorted({s.browser for s in self.snapshots}),
            config=self.config.as_dict(),
            errors=self.errors + list(shared.get("check_notes", [])),
            output_dir=directory,
        )
        result.score = scoring.score(merged, len(result.crawled_urls))

        directory.mkdir(parents=True, exist_ok=True)
        store = self.options.store or ScanStore(self.config.db_path)
        store.save_scan(result)
        self.progress.log(
            f"score {result.score}/100 - {len(merged)} findings across "
            f"{len(result.crawled_urls)} pages"
        )
        self.progress.finish()
        return ScanOutcome(
            result=result,
            directory=directory,
            screenshots=sorted(shots_dir.glob("*.png")) if shots_dir.is_dir() else [],
        )

    def _crawl_and_capture(
        self,
        session: Session,
        robots: RobotsCache,
        shots_dir: Path,
        shared: dict[str, Any],
    ) -> None:
        """Discover pages with the primary profile, then repeat captures per profile."""
        combos = self.combos
        primary_engine, primary_device = combos[0]
        context = session.new_context(primary_engine, primary_device)
        tracked = TrackedPage(
            context, primary_engine, primary_device, int(self.config.page_timeout_s * 1000)
        )
        page_lookup: dict[str, TrackedPage] = {f"{primary_engine}/{primary_device}": tracked}

        def links_of(url: str) -> list[str]:
            node_url = url
            snapshot = self._visit(
                tracked,
                node_url,
                primary_engine,
                primary_device,
                shots_dir,
                shared,
                first=True,
                session=session,
            )
            if snapshot is None:
                return []
            hrefs = [
                link.get("href_prop", "")
                for link in snapshot.dom.get("links", [])
                if link.get("href_prop")
            ]
            self._links[node_url] = hrefs
            return hrefs

        def on_visit(node: CrawlNode) -> None:
            self._emit("page", {"url": node.url, "depth": node.depth})

        visited, skipped = crawl(self.config, links_of, on_visit=on_visit, robots=robots)
        self.visited = list(visited)
        self.skipped = list(skipped)
        for url, reason in skipped:
            self.log.debug("skipped %s: %s", url, reason)
        self.log.info("crawled %d page(s), skipped %d", len(visited), len(skipped))

        for engine, device in combos[1:]:
            extra_context = session.new_context(engine, device)
            extra_page = TrackedPage(
                extra_context, engine, device, int(self.config.page_timeout_s * 1000)
            )
            page_lookup[f"{engine}/{device}"] = extra_page
            try:
                for url in self.visited[: self.config.max_pages]:
                    self._visit(extra_page, url, engine, device, shots_dir, shared, session=session)
            finally:
                extra_page.close()
                extra_context.close()
        tracked.close()
        context.close()

    def _visit(
        self,
        tracked: TrackedPage,
        url: str,
        engine: str,
        device: str,
        shots_dir: Path,
        shared: dict[str, Any],
        first: bool = False,
        session: Optional[Session] = None,
    ) -> Optional[PageSnapshot]:
        """Load a page, capture a snapshot and run every enabled page-level check."""
        throttle = shared.get("throttle") or _NullThrottle()
        try:
            telemetry = tracked.navigate(url, throttle)  # type: ignore[arg-type]
            tracked.settle(self.config.navigation_wait_ms)
            settled = tracked.telemetry(load_ms=telemetry.load_ms)
            settled.status = telemetry.status
        except Exception as error:  # pragma: no cover - browser specific
            self.errors.append(f"{url}: {error}")
            self.progress.advance(1, note=f"failed {url}")
            return None

        # a failed navigation leaves the browser showing its OWN error page, whose DOM,
        # scripts and styling belong to the browser - measuring that as if it were the
        # site invents defects, so only the network facts about the URL are kept.
        browser_error_page = _is_browser_error_page(tracked.page.url or "")
        if browser_error_page:
            self.log.debug("%s was answered by the browser's own error page", url)
        dom = {} if browser_error_page else (tracked.evaluate(SNAPSHOT_SCRIPT) or {})
        html = ""
        if not browser_error_page:
            try:
                html = tracked.page.content()
            except Exception:
                html = ""
        page_errors = list(settled.page_errors)
        console_errors = list(settled.console_errors)
        failed_requests = list(settled.failed_requests)
        if browser_error_page:
            # the site never ran, so anything its error page logged is the browser's noise;
            # the navigation failure itself and the requests it made are still the site's
            page_errors = [m for m in page_errors if NAVIGATION_ERROR.search(m)]
            console_errors = []
        counters = dom.get("counters") or {}
        css_width = float(counters.get("doc_scroll_w") or counters.get("viewport_w") or 0)
        if css_width:
            self._css_widths[url] = css_width

        shot: Optional[Path] = None
        window_shot: Optional[Path] = None
        if self.options.screenshot:
            safe_name = _shot_name(url, engine, device)
            shot = tracked.screenshot(shots_dir / safe_name)
            if shot is not None and session is not None:
                window_shot = self._live_window(session, tracked, engine, shot, device)

        snapshot = PageSnapshot(
            url=url if browser_error_page else (dom.get("url") or tracked.page.url),
            device=device,
            browser=engine,
            dom=dom,
            status=settled.status,
            load_ms=settled.load_ms,
            lcp_ms=settled.lcp_ms,
            requests=settled.network.requests,
            transferred_bytes=settled.network.transferred_bytes,
            console_errors=console_errors,
            page_errors=page_errors,
            failed_requests=failed_requests,
            mixed_content=settled.mixed_content,
            response_chain=settled.response_chain,
            evaluate_failures=settled.evaluate_failures,
            screenshot=shot,
            window_screenshot=window_shot,
            html=html,
        )
        self.snapshots.append(snapshot)
        self.findings.extend(_http_status_finding(snapshot, self.config, shots_dir))

        ctx = CheckContext(
            config=self.config,
            snapshot=snapshot,
            shots_dir=shots_dir,
            page=tracked,
            siblings=[snapshot],
            visited_urls=list(self.visited),
            shared=shared,
        )
        page_checks = entries_for(self.config, "page")
        if browser_error_page:
            # nothing of the site was rendered, so only the console/network facts stand
            page_checks = [entry for entry in page_checks if entry.name == "console"]
        for entry in page_checks:
            try:
                self.findings.extend(run_check(entry.name, ctx))
            except Exception as error:
                message = f"{entry.name} failed on {url}: {str(error).splitlines()[0]}"
                self.log.debug(message)
                self.errors.append(message)
        self.progress.advance(1, note=f"{device} {url}")
        for failure in snapshot.evaluate_failures:
            note = f"{url} [{device}]: {failure}"
            if note not in self.errors:
                self.errors.append(note)
        self._emit("checked", {"url": url, "device": device, "browser": engine, "first": first})
        return snapshot

    def _live_window(
        self, session: Session, tracked: TrackedPage, engine: str, shot: Path, device: str
    ) -> Optional[Path]:
        """Photograph the browser itself, so the report can show a real screen.

        The full-page render stays the base for anything below the first screen; this is
        the one image that carries the address bar, which is what a tester photographs.
        """
        css_width, css_height = tracked.viewport()
        try:
            window = session.window_capture(
                engine,
                shot.with_name(f"{shot.stem}-window.png"),
                tracked.title(),
                css_width,
                css_height,
            )
        except Exception as error:  # a lost window must not cost the page its crawl
            self.log.debug("live window capture failed on %s: %s", shot.name, error)
            return None
        if window is None:
            self.log.debug("no live window for %s (%s/%s)", shot.name, engine, device)
            return None
        self._window_shots[str(shot)] = window
        return window.path

    def _run_scan_level_checks(self, shots_dir: Path, shared: dict[str, Any]) -> None:
        """Feed all captures to the checks that compare pages against each other."""
        if not self.snapshots:
            return
        representative = self.snapshots[0]
        ctx = CheckContext(
            config=self.config,
            snapshot=representative,
            shots_dir=shots_dir,
            page=None,
            siblings=list(self.snapshots),
            visited_urls=list(self.visited),
            shared=shared,
        )
        for entry in entries_for(self.config, "scan"):
            try:
                self.findings.extend(run_check(entry.name, ctx))
            except Exception as error:
                message = f"{entry.name} failed: {str(error).splitlines()[0]}"
                self.log.debug(message)
                self.errors.append(message)

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        if self.options.on_event:
            try:
                self.options.on_event(event, payload)
            except Exception:  # pragma: no cover - callbacks must not break the scan
                pass


#: How TrackedPage records a navigation that never reached the site.
NAVIGATION_ERROR = re.compile(r"^navigation error: ", re.I)


def _is_browser_error_page(url: str) -> bool:
    """Is that the browser's own error page instead of anything from the site?

    ``page.goto`` raises on a redirect loop, an unreachable host or a refused
    connection and leaves the tab on ``chrome-error://chromewebdata/`` (or
    ``about:blank``). That DOM, its contrast and its scripts belong to the browser,
    so checking it files invented defects against a page that does not exist.
    """
    return not url.startswith(("http://", "https://"))


def _merge(findings: list[Finding]) -> list[Finding]:
    """Collapse duplicates: same defect on several pages becomes one finding."""
    from bughunter.models import merge_duplicates

    return merge_duplicates(findings)


def _page_result(snapshot: PageSnapshot) -> PageResult:
    return PageResult(
        url=snapshot.url,
        device=snapshot.device,
        browser=snapshot.browser,
        status=snapshot.status,
        load_ms=snapshot.load_ms,
        lcp_ms=snapshot.lcp_ms,
        requests=snapshot.requests,
        transferred_bytes=snapshot.transferred_bytes,
        console_errors=snapshot.console_errors,
        failed_requests=snapshot.failed_requests,
        mixed_content=snapshot.mixed_content,
        screenshot=snapshot.screenshot,
        window_screenshot=snapshot.window_screenshot,
    )


def _http_status_finding(
    snapshot: PageSnapshot, config: ScanConfig, shots_dir: Path
) -> list[Finding]:
    """A crawled page answering 4xx/5xx is a finding in its own right."""
    status = snapshot.status
    if status is None or status < 400:
        return []
    severity = Severity.CRITICAL if status >= 500 else Severity.MAJOR
    return [
        Finding(
            title=f"Page responds with HTTP {status}",
            severity=severity,
            category=Category.BUG,
            page_url=snapshot.url,
            device=snapshot.device,
            browser=snapshot.browser,
            steps=[
                f"Open {snapshot.url} in {snapshot.browser} ({snapshot.device}).",
                "Observe the server response for the document request.",
            ],
            expected="The page should answer HTTP 200.",
            actual=f"The document request returned HTTP {status}.",
            suggested_fix="Restore the page or route the URL to a live page; if the page was "
            "removed, redirect it to its replacement.",
            check="crawl",
            screenshot=snapshot.screenshot,
            evidence={"status": status},
        )
    ]


def _shot_name(url: str, engine: str, device: str) -> str:
    from urllib.parse import urlparse

    path = urlparse(url).path.strip("/") or "home"
    slug = path.replace("/", "_").replace("?", "_").replace("&", "_")[:48]
    return f"{device}-{engine}-{slug}.png"


class _NullThrottle:
    def wait(self) -> float:
        return 0.0
