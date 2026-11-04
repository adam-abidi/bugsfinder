"""Playwright plumbing: browser lifecycle, device contexts, telemetry, polite guards.

Every navigation and every interaction in the scanner goes through this module so
that polite mode (rate limiting, no form submission, no destructive clicks) cannot
be bypassed by an individual check.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Response,
    sync_playwright,
)

from bughunter import windowcapture
from bughunter.annotator import fit_to_budget
from bughunter.config import EXTERNAL_BROWSERS, ScanConfig, browser_executable
from bughunter.progress import get_logger

#: A window small enough to show its whole viewport on any screen, used once per browser
#: to measure how tall the browser's own strip is (see ``Session._measure_strip``).
PROBE_VIEWPORT = {"width": 800, "height": 600}
PROBE_SETTLE_S = 0.4

#: Substrings that mark an element as unsafe to activate in polite mode.
UNSAFE_CLICK_TOKENS = (
    "buy",
    "checkout",
    "pay",
    "purchase",
    "order now",
    "delete",
    "remove",
    "destroy",
    "cancel",
    "unsubscribe",
    "submit",
    "send",
    "sign out",
    "signout",
    "sign in",
    "signin",
    "log out",
    "logout",
    "log in",
    "login",
    "reset password",
    "download",
    "install",
)

#: Selector matching elements that would navigate away or mutate state.
UNSAFE_SELECTOR = (
    "form button[type=submit], form input[type=submit], button[form], "
    "input[type=file], [data-role=checkout], [href*='logout'], [href*='signout']"
)

#: Collects the Largest Contentful Paint before any check inspects the page.
LCP_INIT_SCRIPT = """
(() => {
  window.__bhLCP = null;
  try {
    const po = new PerformanceObserver((list) => {
      const entries = list.getEntries();
      const last = entries[entries.length - 1];
      if (last) window.__bhLCP = Math.round(last.startTime);
    });
    po.observe({type: 'largest-contentful-paint', buffered: true});
  } catch (e) { /* browsers without LCP support keep the null value */ }
})();
"""


@dataclass
class NetworkSummary:
    """Request accounting gathered while a page loads."""

    requests: int = 0
    failed: int = 0
    transferred_bytes: int = 0
    by_type: dict[str, int] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)


@dataclass
class PageTelemetry:
    """Everything the browser layer observed for one page load."""

    url: str
    final_url: str
    status: Optional[int]
    load_ms: float
    dom_content_loaded_ms: float
    lcp_ms: Optional[float]
    console_errors: list[str]
    page_errors: list[str]
    failed_requests: list[str]
    mixed_content: list[str]
    network: NetworkSummary
    evaluate_failures: list[str] = field(default_factory=list)
    response_chain: list[tuple[int, str]] = field(default_factory=list)


class Throttle:
    """Global minimum delay between network hits, shared by crawler and checks."""

    def __init__(self, delay_seconds: float) -> None:
        self.delay = max(delay_seconds, 0.0)
        self._last: float = 0.0

    def wait(self) -> float:
        """Sleep as needed; returns the time actually spent waiting."""
        now = time.monotonic()
        remaining = self.delay - (now - self._last)
        if remaining > 0:
            time.sleep(remaining)
            now = time.monotonic()
        self._last = now
        return max(remaining, 0.0)


class Session:
    """Owns the Playwright driver and caches one browser instance per engine."""

    def __init__(self, config: ScanConfig) -> None:
        self.config = config
        self.throttle = Throttle(config.delay_seconds)
        self._playwright: Any = None
        self._browsers: dict[str, Browser] = {}
        self._driver_pid: Optional[int] = None
        self._pids: dict[str, set[int]] = {}
        self._strips: dict[str, Optional[int]] = {}
        self.log = get_logger()

    def __enter__(self) -> "Session":
        self._playwright = sync_playwright().start()
        self._driver_pid = windowcapture.driver_pid(self._playwright)
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def browser(self, engine: str) -> Browser:
        """Launch and cache one browser, driving an installed Chromium fork if asked."""
        if engine not in self._browsers:
            spec = EXTERNAL_BROWSERS.get(engine)
            executable = browser_executable(engine) if spec else None
            if spec and executable is None:
                raise ValueError(f"{spec['label']} is not installed on this machine")
            launcher: Callable[..., Browser] = getattr(
                self._playwright, spec["launcher"] if spec else engine
            )
            # the browser is a child of the driver, so the new children are its own process
            before = windowcapture.child_pids(self._driver_pid)
            self._browsers[engine] = launcher.launch(
                headless=self.config.headless,
                executable_path=str(executable) if executable else None,
            )
            self._pids[engine] = windowcapture.child_pids(self._driver_pid) - before
        return self._browsers[engine]

    def window_capture(
        self,
        engine: str,
        path: Path,
        title_hint: str = "",
        css_width: float = 0.0,
        css_height: float = 0.0,
    ) -> Optional[windowcapture.WindowShot]:
        """Photograph the browser's own window: tab strip, address bar and page.

        Only a browser that is actually on screen can be photographed this way, so a
        headless session, another platform or a window that refuses to paint answers
        ``None`` and the caller keeps its viewport capture.
        """
        if self.config.headless or not windowcapture.supported():
            return None
        return windowcapture.capture(
            sorted(self._pids.get(engine, set())),
            path,
            title_hint,
            css_width,
            css_height,
            self.strip_px(engine),
        )

    def strip_px(self, engine: str) -> Optional[int]:
        """Height of the browser's own strip, in screen pixels, measured once."""
        if engine not in self._strips:
            self._strips[engine] = self._measure_strip(engine)
        return self._strips[engine]

    def _measure_strip(self, engine: str) -> Optional[int]:
        """Measure the strip on a small window, which always fits on any screen.

        A desktop profile as tall as the display cannot show its whole viewport under the
        strip, so its own geometry gives no answer; the strip is the same height in every
        window of that browser, so a window that does fit lends it.
        """
        if self.config.headless or not windowcapture.supported():
            return None
        try:
            context = self.browser(engine).new_context(viewport=dict(PROBE_VIEWPORT))
        except PlaywrightError:
            return None
        try:
            context.new_page()
            time.sleep(PROBE_SETTLE_S)
            hwnd = windowcapture.window_for(
                sorted(self._pids.get(engine, set())), client_width=PROBE_VIEWPORT["width"]
            )
            if hwnd is None:
                return None
            return windowcapture.measure_strip(
                hwnd, float(PROBE_VIEWPORT["height"]), float(PROBE_VIEWPORT["width"])
            )
        finally:
            try:
                context.close()
            except PlaywrightError:
                pass

    def new_context(
        self, engine: str, device_name: str, record_video_dir: Optional[Path] = None
    ) -> BrowserContext:
        profile = self.config.device_profile(device_name)
        kwargs: dict[str, Any] = {
            "viewport": {"width": profile["width"], "height": profile["height"]},
            "device_scale_factor": profile["dpr"],
            "is_mobile": profile["mobile"],
            "has_touch": profile["mobile"],
            "user_agent": profile["user_agent"],
            "ignore_https_errors": True,
        }
        if record_video_dir is not None:
            # a video smaller than the profile would hide the very defect being recorded
            kwargs["record_video_dir"] = str(record_video_dir)
            kwargs["record_video_size"] = {
                "width": profile["width"],
                "height": min(profile["height"], 1080),
            }
        context = self.browser(engine).new_context(**kwargs)
        context.set_default_timeout(self.config.page_timeout_s * 1000)
        context.add_init_script(LCP_INIT_SCRIPT)
        return context

    def close(self) -> None:
        for browser in self._browsers.values():
            try:
                browser.close()
            except PlaywrightError:
                pass
        self._browsers.clear()
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except PlaywrightError:
                pass
            self._playwright = None


def is_unsafe_interaction(target: dict[str, Any]) -> Optional[str]:
    """Return the reason an element must not be activated, or ``None`` if it is safe.

    Accepts both the snapshot field names (``cls``/``aria``) and the long forms, so a
    check can pass a DOM record or a hand-built descriptor.
    """
    tag = str(target.get("tag", "")).lower()
    input_type = str(target.get("type", "")).lower()
    in_form = bool(target.get("in_form")) or tag == "form"
    haystacks = [
        str(target.get("text", "")),
        str(target.get("aria_label") or target.get("aria", "")),
        str(target.get("id", "")),
        str(target.get("class") or target.get("cls", "")),
        str(target.get("href", "") or target.get("href_attr", "")),
        input_type,
    ]
    joined = " ".join(haystacks).lower()

    if in_form:
        return "polite mode: control is inside a form that could be submitted"
    if input_type in ("submit", "file", "image"):
        return f"polite mode: input type={input_type} is not activated"
    for token in UNSAFE_CLICK_TOKENS:
        if token in joined:
            return f"polite mode: element mentions {token!r}"
    return None


def same_origin(base: str, candidate: str) -> bool:
    base_host = (urlparse(base).hostname or "").lower()
    candidate_host = (urlparse(candidate).hostname or "").lower()
    return bool(base_host) and base_host == candidate_host


class TrackedPage:
    """A Playwright page that records console output, network results and timings."""

    def __init__(
        self, context: BrowserContext, engine: str, device: str, timeout_ms: int = 25_000
    ) -> None:
        self.engine = engine
        self.device = device
        self.timeout_ms = timeout_ms
        self.page = context.new_page()
        self._console_errors: list[str] = []
        self._page_errors: list[str] = []
        self._failed_requests: list[str] = []
        self._mixed: list[str] = []
        self._evaluate_failures: list[str] = []
        self._network = NetworkSummary()
        self._chain: list[tuple[int, str]] = []
        self._current_url = ""
        self.page.on("console", self._on_console)
        self.page.on("pageerror", self._on_pageerror)
        self.page.on("requestfailed", self._on_requestfailed)
        self.page.on("response", self._on_response)
        self.page.on("request", self._on_request)

    def reset(self) -> None:
        """Forget everything observed on the previous navigation."""
        self._console_errors.clear()
        self._page_errors.clear()
        self._failed_requests.clear()
        self._mixed.clear()
        self._evaluate_failures.clear()
        self._chain.clear()
        self._network = NetworkSummary()

    def _on_console(self, message: Any) -> None:
        if message.type == "error":
            text = (message.text or "").strip()
            if text and text not in self._console_errors:
                self._console_errors.append(text[:400])

    def _on_pageerror(self, error: Any) -> None:
        text = str(error).strip().splitlines()[0] if str(error) else "unknown script error"
        if text not in self._page_errors:
            self._page_errors.append(text[:400])

    def _on_requestfailed(self, request: Any) -> None:
        url = request.url
        failure = getattr(request, "failure", None) or "failed"
        entry = f"{url} ({failure})"
        if entry not in self._failed_requests:
            self._failed_requests.append(entry[:400])
        self._network.failed += 1

    def _on_request(self, request: Any) -> None:
        self._network.requests += 1
        resource = request.resource_type or "other"
        self._network.by_type[resource] = self._network.by_type.get(resource, 0) + 1
        if request.url.startswith("http://") and self._current_url.startswith("https://"):
            entry = f"{request.url} loaded over http on a https page"
            if entry not in self._mixed:
                self._mixed.append(entry)

    def _on_response(self, response: Response) -> None:
        status = response.status
        self._network.statuses[str(status)] = self._network.statuses.get(str(status), 0) + 1
        self._chain.append((status, response.url))
        try:
            length = response.headers.get("content-length")
            if length:
                self._network.transferred_bytes += int(length)
        except (ValueError, AttributeError):
            pass

    def navigate(self, url: str, throttle: Throttle) -> PageTelemetry:
        """Load ``url`` after respecting the polite-mode delay.

        Accumulated observations are cleared first so each page reports only its
        own console output and network results.
        """
        self.reset()
        self._current_url = url
        throttle.wait()
        start = time.monotonic()
        status: Optional[int] = None
        try:
            response = self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout_ms,
            )
            status = response.status if response else None
        except PlaywrightError as error:
            self._page_errors.append(f"navigation error: {str(error).splitlines()[0]}"[:300])
        try:
            self.page.wait_for_load_state("load", timeout=10_000)
        except PlaywrightError:
            pass
        load_ms = (time.monotonic() - start) * 1000
        telemetry = self.telemetry(load_ms=load_ms)
        telemetry.status = status
        return telemetry

    def settle(self, wait_ms: int) -> None:
        """Let late scripts and lazy content finish before the checks run."""
        try:
            self.page.wait_for_load_state("networkidle", timeout=wait_ms + 5_000)
        except PlaywrightError:
            pass
        self.page.wait_for_timeout(wait_ms)

    def telemetry(self, load_ms: float = 0.0) -> PageTelemetry:
        timings = self.evaluate(TIMINGS_JS) or {}
        lcp = self.evaluate("() => window.__bhLCP")
        return PageTelemetry(
            url=self._current_url,
            final_url=self.page.url,
            status=None,
            load_ms=load_ms,
            dom_content_loaded_ms=float(timings.get("dcl", 0.0)),
            lcp_ms=float(lcp) if lcp else None,
            console_errors=list(self._console_errors),
            page_errors=list(self._page_errors),
            failed_requests=list(self._failed_requests),
            mixed_content=list(self._mixed),
            network=self._network,
            evaluate_failures=list(self._evaluate_failures),
            response_chain=list(self._chain),
        )

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        """Run JS in the page; failures are recorded, never turned into page errors."""
        try:
            return self.page.evaluate(expression, arg)
        except PlaywrightError as error:
            note = f"evaluate failed: {str(error).splitlines()[0]}"[:220]
            if note not in self._evaluate_failures:
                self._evaluate_failures.append(note)
            return None

    def request_count(self) -> int:
        """Total network requests seen so far on this page (monotonic)."""
        return self._network.requests

    def viewport(self) -> tuple[float, float]:
        """The layout viewport in CSS pixels - the space the annotation boxes are in.

        ``window.innerWidth`` is not it: under phone emulation Chromium reports it in
        device pixels, which would put every box on the wrong scale.
        """
        size = self.evaluate(
            "() => [document.documentElement.clientWidth, document.documentElement.clientHeight]"
        ) or []
        try:
            width, height = float(size[0]), float(size[1])
        except (IndexError, TypeError, ValueError):
            return 0.0, 0.0
        return width, height

    def title(self) -> str:
        """The page title, which the browser window carries in its own title bar."""
        try:
            return str(self.page.title() or "")
        except PlaywrightError:
            return ""

    def screenshot(self, path: Path, full_page: bool = True) -> Optional[Path]:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.page.screenshot(path=str(path), full_page=full_page)
        except PlaywrightError:
            try:
                self.page.screenshot(path=str(path), full_page=False)
            except PlaywrightError:
                return None
        return fit_to_budget(path)

    def close(self) -> None:
        try:
            self.page.close()
        except PlaywrightError:
            pass


TIMINGS_JS = """
() => {
  const nav = performance.getEntriesByType('navigation')[0];
  if (!nav) return {};
  return {dcl: nav.domContentLoadedEventEnd - nav.startTime, load: nav.loadEventEnd - nav.startTime};
}
"""


def absolute(base: str, href: str) -> str:
    return urljoin(base, href.strip())


def is_http_url(url: str) -> bool:
    return urlparse(url).scheme in ("http", "https")
