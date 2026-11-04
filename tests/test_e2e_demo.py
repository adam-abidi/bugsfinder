"""End to end: scan the bundled buggy site with a real browser and audit what came back.

This is the only test that launches Chromium. It is skipped when the browser is
not installed, so ``pytest`` stays runnable on a machine without Playwright.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from bughunter import testbirds
from bughunter.config import ScanConfig, browser_executable
from bughunter.db import ScanStore
from bughunter.demo import DemoServer
from bughunter.engine import ScanEngine, ScanOptions
from bughunter.models import Severity
from bughunter.reports import write_reports


def _chromium_installed() -> bool:
    roots = [
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        str(Path.home() / "AppData" / "Local" / "ms-playwright"),
        str(Path.home() / ".cache" / "ms-playwright"),
    ]
    return any(
        root and Path(root).is_dir() and any("chromium" in p.name for p in Path(root).iterdir())
        for root in roots
    )


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not _chromium_installed(), reason="Playwright Chromium is not installed"),
]


@pytest.fixture(scope="module")
def scanned(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """One real scan of the demo site, shared by every assertion below."""
    root = tmp_path_factory.mktemp("e2e")
    server = DemoServer("127.0.0.1", 0)
    server.start()
    try:
        config = ScanConfig.from_dict(
            {
                "url": server.url,
                "max_pages": 6,
                "max_depth": 2,
                "devices": ["desktop"],
                "browsers": ["chromium"],
                "db_path": str(root / "history.sqlite3"),
                "output_dir": str(root / "reports"),
                "requests_per_second": 4,
                "headless": True,
            }
        )
        store = ScanStore(config.db_path)
        outcome = ScanEngine(
            config, ScanOptions(output_root=Path(config.output_dir), store=store)
        ).run()
        written = write_reports(outcome.result, outcome.result.output_dir,
                                formats=["html", "json", "csv"])
        yield {
            "result": outcome.result,
            "server": server,
            "store": store,
            "written": written,
            "root": root,
        }
    finally:
        server.stop()


def _titles(scan: dict) -> str:
    return " | ".join(finding.title for finding in scan["result"].findings)


# -------------------------------------------------------------------------- the scan ran


def test_it_walked_the_site_and_stayed_on_the_demo_host(scanned: dict) -> None:
    result = scanned["result"]
    visited = {Path(url.split("://", 1)[1]).parts[0] for url in result.crawled_urls}
    assert visited == {f"127.0.0.1:{scanned['server'].port}"}
    assert len(result.crawled_urls) >= 4
    statuses = {page.url.rsplit("/", 1)[-1]: page.status for page in result.pages}
    assert statuses["index.html"] == 200
    assert any(status != 200 for status in statuses.values()), statuses
    assert result.findings and result.score < 100
    assert result.finished_at > result.started_at


def test_polite_mode_stayed_on_the_demo_host_and_inside_the_budget(scanned: dict) -> None:
    """Nothing off-site was crawled and the crawl stopped where the config said."""
    result = scanned["result"]
    port = f"127.0.0.1:{scanned['server'].port}"
    assert len(result.crawled_urls) <= 6
    assert all(port in url for url in result.crawled_urls)
    hostnames = {url.split("/")[2] for url in result.crawled_urls}
    assert hostnames == {port}
    # off-site links are only HEAD-probed, never fetched into the crawl
    assert not any("example.com" in url for url in result.crawled_urls)
    assert not any("bughunter.local" in url for url in result.crawled_urls)


# -------------------------------------------------------------------------- planted bugs


def test_broken_links_were_found_and_merged_across_pages(scanned: dict) -> None:
    links = [f for f in scanned["result"].findings if f.check == "links"]
    haystack = " | ".join(f"{f.title} {f.actual}" for f in links)
    assert "500" in haystack                       # /boom
    assert any("loop" in f.actual.lower() for f in links)
    assert any("redirect" in f.title.lower() for f in links)   # the 3-hop chain
    # a host that does not resolve is a broken link, even off-site and even over HEAD
    assert any("demo.bughunter.local" in f.actual for f in links), haystack

    # the same dead URL linked from two different anchors stays two defects
    spare_part = [f for f in links if "missing-page.html" in f.actual]
    assert len(spare_part) == 2, [f.title for f in spare_part]

    # the site-wide nav is the duplicate: one finding, one occurrence per page
    nav = [f for f in links if f.title.endswith("Blog")]
    assert len(nav) == 1, [f.title for f in nav]
    assert nav[0].url_count >= 3, nav[0].occurrences


def test_the_page_errors_and_dead_assets_show_up(scanned: dict) -> None:
    console = [f for f in scanned["result"].findings if f.check == "console"]
    assert console, "the demo page throws a JavaScript error on purpose"
    assert any("failed request" in f.title.lower() or "error" in f.title.lower() for f in console)


def test_no_finding_is_blamed_on_the_browsers_own_error_page(
    scanned: dict, tmp_path: Path
) -> None:
    """A page that never loads leaves the browser's error page on screen - not the site."""
    loop = f"{scanned['server'].url.rsplit('/', 1)[0]}/loop"
    config = ScanConfig.from_dict(
        {
            "url": loop,
            "max_pages": 1,
            "max_depth": 0,
            "devices": ["desktop"],
            "browsers": ["chromium"],
            "db_path": str(tmp_path / "loop.sqlite3"),
            "output_dir": str(tmp_path / "loop"),
            "requests_per_second": 4,
        }
    )
    outcome = ScanEngine(
        config, ScanOptions(output_root=Path(config.output_dir), store=ScanStore(config.db_path))
    ).run()
    findings = outcome.result.findings
    assert not [f.page_url for f in findings if not f.page_url.startswith("http://")], findings
    loop_findings = [f for f in findings if f.page_url == loop]
    assert loop_findings, "the redirect loop was not reported against its own URL"
    assert any("REDIRECT" in f.actual.upper() for f in loop_findings), [f.actual for f in findings]
    # the error page's own contrast, viewport and script crash are the browser's, not ours
    assert not any("chromewebdata" in f.actual for f in findings), [f.actual for f in findings]
    assert not [f for f in findings if f.check in ("accessibility", "responsive", "layout")], [
        f.title for f in findings
    ]


def test_the_missing_images_are_reported_as_alt_and_broken(scanned: dict) -> None:
    images = [f for f in scanned["result"].findings if f.check == "images"]
    titles = " | ".join(f.title for f in images)
    assert "alt" in titles.lower()
    assert "failed to load" in titles.lower()           # /missing-product.png


def test_accessibility_contrast_and_language_problems_are_filed(scanned: dict) -> None:
    a11y = [f for f in scanned["result"].findings if f.check == "accessibility"]
    assert a11y
    assert any(f.category.value == "Accessibility" for f in a11y)


def test_placeholder_copy_and_duplicate_titles_are_caught(scanned: dict) -> None:
    by_check = {f.check for f in scanned["result"].findings}
    assert {"content", "seo"} <= by_check
    text = _titles(scanned)
    assert "Lorem" in text or "Placeholder" in text
    assert "Duplicate title" in text


def test_performance_budget_and_layout_are_measured(scanned: dict) -> None:
    by_check = {f.check for f in scanned["result"].findings}
    assert "performance" in by_check or "layout" in by_check
    page = scanned["result"].pages[0]
    assert page.load_ms > 0 and page.requests > 0 and page.transferred_bytes > 0


# -------------------------------------------------------------------------- artefacts


def test_every_format_landed_in_the_scan_folder(scanned: dict) -> None:
    written = scanned["written"]
    assert set(written) == {"html", "json", "csv"}
    assert all(path.is_file() and path.stat().st_size > 0 for path in written.values())
    html = written["html"].read_text(encoding="utf-8")
    assert "Executive summary" in html and "Bug or usability problem?" in html
    payload = json.loads(written["json"].read_text(encoding="utf-8"))
    assert payload["findings"][0]["severity"] in {s.value for s in Severity}
    assert payload["pages_crawled"] == len(scanned["result"].crawled_urls)


def test_screenshots_and_annotations_are_real_files(scanned: dict) -> None:
    shots = list(Path(scanned["result"].output_dir).rglob("*.png"))
    assert shots, "each capture should be saved"
    annotated = [p for p in shots if "annotated" in p.parts]
    assert annotated, "findings should carry an annotated screenshot"
    assert all(p.stat().st_size > 1000 for p in shots)


def test_the_testbirds_drafts_lay_beside_the_report(scanned: dict) -> None:
    """The draft export writes files into the scan folder and contacts nothing."""
    result = scanned["result"]
    drafts = testbirds.drafts_for(result)
    written = testbirds.write_draft_files(drafts, result)
    assert written["md"] and len(written["md"]) == len(written["json"])
    root = Path(result.output_dir) / "testbirds"
    assert (root / "usability_notes.md").is_file()
    assert sum(draft.recommended for draft in drafts) <= testbirds.MAX_BUGS_PER_REPORT
    for path in written["md"]:
        assert path.parent.parent == root
        assert "never submits anything to Testbirds" in path.read_text(encoding="utf-8")
    shots = [path for path in written["screenshot"] if path.suffix == ".png"]
    assert shots, "the scan's own captures should be copied next to each draft"
    assert all(path.stat().st_size > 1000 for path in shots)


def test_the_scan_is_replayable_from_the_history_database(scanned: dict) -> None:
    store: ScanStore = scanned["store"]
    result = scanned["result"]
    loaded = store.load_result(result.scan_id)
    assert loaded is not None
    assert len(loaded.findings) == len(result.findings)
    assert loaded.crawled_urls == result.crawled_urls
    assert [f.id for f in loaded.findings][:3] == [f.id for f in result.findings][:3]


def test_rescanning_the_same_site_reports_no_new_defects(scanned: dict) -> None:
    """The second run is the reviewer's proof that the findings are stable."""
    server = scanned["server"]
    root = Path(scanned["root"])
    config = ScanConfig.from_dict(
        {
            "url": server.url,
            "max_pages": 3,
            "devices": ["desktop"],
            "browsers": ["chromium"],
            "db_path": str(root / "history.sqlite3"),
            "output_dir": str(root / "reports2"),
            "requests_per_second": 4,
        }
    )
    store = ScanStore(config.db_path)
    second = ScanEngine(config, ScanOptions(output_root=Path(config.output_dir), store=store)).run()
    diff = store.diff(scanned["result"].scan_id, second.result.scan_id)
    assert diff.counts["unchanged"] > 0
    assert diff.counts["new"] == 0, [f.title for f in diff.new]


@pytest.mark.skipif(browser_executable("operagx") is None, reason="Opera GX is not installed here")
def test_a_locally_installed_chromium_fork_scans_like_the_rest(tmp_path: Path) -> None:
    """``--browser operagx`` must drive the real Opera GX, not Playwright's own build."""
    server = DemoServer("127.0.0.1", 0)
    server.start()
    try:
        config = ScanConfig.from_dict(
            {
                "url": server.url,
                "max_pages": 1,
                "max_depth": 0,
                "devices": ["desktop"],
                "browsers": ["operagx"],
                "db_path": str(tmp_path / "history.sqlite3"),
                "output_dir": str(tmp_path / "reports"),
                "requests_per_second": 4,
                "headless": True,
            }
        )
        outcome = ScanEngine(
            config, ScanOptions(output_root=Path(config.output_dir), store=ScanStore(config.db_path))
        ).run()
    finally:
        server.stop()
    assert outcome.result.browsers == ["operagx"]
    assert outcome.result.crawled_urls, "Opera GX rendered no page at all"
    page = outcome.result.pages[0]
    assert page.browser == "operagx" and page.status == 200
    assert outcome.result.findings, "the Opera GX run found nothing to report"
