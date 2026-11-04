"""The engine's per-page capture: what it keeps when a page never actually loaded.

A navigation that fails (redirect loop, unreachable host, refused connection) leaves
the tab on the browser's own error page, and Playwright reports that page's DOM as if
it were the site. These tests pin the engine's answer to that trap, and how the engine
hangs a photographed browser window off the page it captured.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import pytest

from bughunter.browser import NetworkSummary, PageTelemetry
from bughunter.config import ScanConfig
from bughunter.engine import ScanEngine, ScanOptions, _is_browser_error_page
from bughunter.windowcapture import WindowShot

LOOP = "http://site.test/loop"
ERROR_PAGE_URL = "chrome-error://chromewebdata/"

NAVIGATION_MESSAGE = f"navigation error: Page.goto: net::ERR_TOO_MANY_REDIRECTS at {LOOP}"

#: What the browser's error page looks like to the snapshot script: Opera's own
#: styling, its own script crash and a viewport that fakes 980px on a phone.
ERROR_PAGE_DOM: dict[str, Any] = {
    "url": ERROR_PAGE_URL,
    "title": "This site can't be reached",
    "links": [{"href_prop": "https://help.opera.com"}],
    "anchors": [{"href": "https://help.opera.com"}],
    "counters": {"doc_client_w": 980, "doc_scroll_w": 980, "viewport_w": 980},
    "text_blocks": [{"text": "This site can't be reached", "client_w": 980, "scroll_w": 980}],
    "images": [],
    "controls": [],
    "headings": [],
    "metas": {},
    "body_text": "This site can't be reached",
}

GOOD_DOM: dict[str, Any] = {
    "url": "http://site.test/index.html",
    "title": "Home",
    "links": [{"href_prop": "/about.html"}],
    "anchors": [{"href": "/about.html"}],
    "counters": {"doc_client_w": 1920, "doc_scroll_w": 1920, "viewport_w": 1920},
    "text_blocks": [{"text": "Real copy", "client_w": 1920, "scroll_w": 1920}],
    "images": [],
    "controls": [],
    "headings": [{"level": 1, "text": "Home", "shown": True}],
    "metas": {"description": "A page"},
    "body_text": "Real copy",
}


class FakeBrowserPage:
    def __init__(self, url: str) -> None:
        self.url = url

    def content(self) -> str:
        return "<html><body>rendered</body></html>"


class FakeTracked:
    """The slice of :class:`~bughunter.browser.TrackedPage` that ``_visit`` uses."""

    def __init__(self, final_url: str, dom: dict[str, Any], page_errors: list[str],
                 console_errors: list[str]) -> None:
        self.page = FakeBrowserPage(final_url)
        self._final_url = final_url
        self._dom = dom
        self._page_errors = page_errors
        self._console_errors = console_errors
        self.evaluated: list[str] = []

    def navigate(self, url: str, throttle: Any) -> PageTelemetry:
        return self.telemetry(load_ms=120.0)

    def settle(self, wait_ms: int) -> None:
        pass

    def telemetry(self, load_ms: float = 0.0) -> PageTelemetry:
        return PageTelemetry(
            url=self._final_url,
            final_url=self._final_url,
            status=None,
            load_ms=load_ms,
            dom_content_loaded_ms=load_ms / 2,
            lcp_ms=None,
            console_errors=list(self._console_errors),
            page_errors=list(self._page_errors),
            failed_requests=[],
            mixed_content=[],
            network=NetworkSummary(requests=2, transferred_bytes=2048),
        )

    def evaluate(self, script: str) -> Optional[dict[str, Any]]:
        self.evaluated.append("snapshot")
        return dict(self._dom)

    def screenshot(self, path: Path, full_page: bool = True) -> Optional[Path]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"png")
        return path

    def viewport(self) -> tuple[float, float]:
        return (1280.0, 900.0)

    def title(self) -> str:
        return "Home"

    def close(self) -> None:
        pass


class FakeWindowSession:
    """The one extra thing ``_visit`` asks a live session for: its own photograph."""

    def __init__(self, shot: Optional[WindowShot]) -> None:
        self.shot = shot
        self.calls: list[tuple[str, str, float, float]] = []

    def window_capture(
        self,
        engine: str,
        path: Path,
        title_hint: str = "",
        css_width: float = 0.0,
        css_height: float = 0.0,
    ) -> Optional[WindowShot]:
        self.calls.append((title_hint, path.name, css_width, css_height))
        return self.shot


def _engine(screenshot: bool = False) -> ScanEngine:
    config = ScanConfig.from_dict(
        {
            "url": "http://site.test/index.html",
            "devices": ["desktop"],
            "browsers": ["chromium"],
            "max_pages": 1,
        }
    )
    return ScanEngine(config, ScanOptions(screenshot=screenshot, quiet=True))


def _visit(engine: ScanEngine, tracked: FakeTracked, url: str = LOOP, session=None,
           shots_dir: Path = Path("shots")):
    return engine._visit(
        tracked, url, "chromium", "desktop", shots_dir, {"throttle": None},
        session=session,
    )


def test_the_error_page_url_is_not_a_site_url() -> None:
    assert _is_browser_error_page(ERROR_PAGE_URL)
    assert _is_browser_error_page("about:blank")
    assert not _is_browser_error_page(LOOP)
    assert not _is_browser_error_page("https://site.test/index.html")


def test_a_failed_navigation_is_attributed_to_the_url_that_was_asked_for() -> None:
    """No finding may point at chrome-error://…, and the browser's own DOM is not read."""
    engine = _engine()
    tracked = FakeTracked(
        ERROR_PAGE_URL,
        ERROR_PAGE_DOM,
        page_errors=[NAVIGATION_MESSAGE, "Cannot read properties of undefined (reading 'x')"],
        console_errors=["Failed to load resource: the server responded with a status of 404"],
    )
    snapshot = _visit(engine, tracked)

    assert snapshot is not None
    assert snapshot.url == LOOP
    assert snapshot.dom == {} and snapshot.html == ""
    assert tracked.evaluated == []                    # the error page DOM was never read
    assert snapshot.page_errors == [NAVIGATION_MESSAGE]
    assert snapshot.console_errors == [] and snapshot.failed_requests == []
    assert not [f for f in engine.findings if "chromewebdata" in f.page_url]
    assert [f.page_url for f in engine.findings] == [LOOP] * len(engine.findings)
    assert any("REDIRECTS" in f.actual.upper() for f in engine.findings), engine.findings
    assert all(f.title.startswith("Page did not load:") for f in engine.findings), [
        f.title for f in engine.findings
    ]
    # the browser's error page is not the site: no layout, contrast or viewport noise
    assert not [f for f in engine.findings if f.category.value == "Accessibility"]
    assert not [f for f in engine.findings if "viewport" in f.title.lower()]


def test_the_failure_still_lets_the_crawler_move_on() -> None:
    """An empty DOM means no links, which the crawl loop must tolerate."""
    engine = _engine()
    snapshot = _visit(engine, FakeTracked(ERROR_PAGE_URL, ERROR_PAGE_DOM, [NAVIGATION_MESSAGE], []))
    assert snapshot is not None and not snapshot.dom.get("links")


def test_a_page_that_did_load_keeps_its_dom_and_its_console_noise() -> None:
    """The guard must not swallow the normal case."""
    engine = _engine()
    tracked = FakeTracked(
        "http://site.test/index.html", GOOD_DOM, page_errors=[], console_errors=["boom"]
    )
    snapshot = _visit(engine, tracked, url="http://site.test/index.html")

    assert snapshot is not None
    assert snapshot.url == "http://site.test/index.html"
    assert snapshot.dom == GOOD_DOM and snapshot.html
    assert tracked.evaluated  # the snapshot script ran, then the checks read the live page
    assert snapshot.console_errors == ["boom"]


@pytest.mark.parametrize(
    "url,expected",
    [
        ("chrome-error://chromewebdata/", True),
        ("data:text/html,", True),
        ("file:///C:/x.html", True),
        ("http://site.test", False),
        ("https://site.test/a", False),
    ],
)
def test_only_real_http_pages_are_measured(url: str, expected: bool) -> None:
    assert _is_browser_error_page(url) is expected


# ------------------------------------------------------------- the live window capture


def test_a_photographed_window_is_attached_to_its_page(tmp_path: Path) -> None:
    """The window shot is what the annotator later picks as a base, so it must survive."""
    window = WindowShot(tmp_path / "index-window.png", (8, 80, 1280, 900), 1280.0, 900.0)
    session = FakeWindowSession(window)
    engine = _engine(screenshot=True)
    snapshot = _visit(
        engine, FakeTracked("http://site.test/index.html", GOOD_DOM, [], []),
        url="http://site.test/index.html", session=session, shots_dir=tmp_path,
    )
    assert snapshot is not None
    assert snapshot.window_screenshot == window.path
    assert session.calls == [("Home", f"{snapshot.screenshot.stem}-window.png", 1280.0, 900.0)]
    assert engine._window_shots[str(snapshot.screenshot)] is window


def test_a_window_that_cannot_be_photographed_leaves_the_page_alone(tmp_path: Path) -> None:
    engine = _engine(screenshot=True)
    session = FakeWindowSession(None)
    snapshot = _visit(
        engine, FakeTracked("http://site.test/index.html", GOOD_DOM, [], []),
        url="http://site.test/index.html", session=session, shots_dir=tmp_path,
    )
    assert snapshot is not None
    assert snapshot.screenshot is not None, "the page keeps its own capture"
    assert snapshot.window_screenshot is None
    assert engine._window_shots == {}


def test_a_headless_scan_never_asks_for_a_window(tmp_path: Path) -> None:
    """``session=None`` is how a headless run reaches ``_visit``; nothing may break."""
    engine = _engine(screenshot=True)
    snapshot = _visit(
        engine, FakeTracked("http://site.test/index.html", GOOD_DOM, [], []),
        url="http://site.test/index.html", shots_dir=tmp_path,
    )
    assert snapshot is not None and snapshot.window_screenshot is None


def test_a_window_grab_that_raises_does_not_lose_the_page(tmp_path: Path) -> None:
    class Exploding(FakeWindowSession):
        def window_capture(self, *args, **kwargs) -> None:
            raise OSError("the window vanished")

    engine = _engine(screenshot=True)
    snapshot = _visit(
        engine, FakeTracked("http://site.test/index.html", GOOD_DOM, [], []),
        url="http://site.test/index.html", session=Exploding(None), shots_dir=tmp_path,
    )
    assert snapshot is not None and snapshot.screenshot is not None
    assert snapshot.window_screenshot is None
