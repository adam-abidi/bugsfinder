"""Site crawler: URL policy, robots.txt handling and breadth-first discovery.

The BFS core takes a ``links_of`` callable instead of a browser, so crawl ordering
and scope rules are unit-testable without Playwright.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import httpx

from bughunter import DISPLAY_NAME
from bughunter.config import ScanConfig
from bughunter.progress import get_logger

#: Href schemes that never lead to a crawlable page.
NON_HTTP_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "file:", "ftp:", "blob:", "about:")

#: Downloadable assets that should not be treated as pages.
ASSET_SUFFIXES = (
    ".pdf", ".zip", ".gz", ".tgz", ".bz2", ".rar", ".7z",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".svg", ".ico", ".bmp",
    ".mp3", ".mp4", ".webm", ".ogg", ".mov", ".avi", ".wmv",
    ".css", ".js", ".mjs", ".json", ".xml", ".woff", ".woff2", ".ttf", ".otf", ".wasm",
    ".exe", ".dmg", ".apk", ".iso",
)


def normalize_url(url: str, base: Optional[str] = None) -> str:
    """Resolve, drop the fragment and lowercase the host so duplicates collapse."""
    if base:
        url = urljoin(base, url)
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return url
    scheme = parsed.scheme.lower()
    host = (parsed.netloc or "").lower()
    path = parsed.path or "/"
    if scheme == "https" and host.endswith(":443"):
        host = host[: -len(":443")]
    if scheme == "http" and host.endswith(":80"):
        host = host[: -len(":80")]
    rebuilt = urlunparse((scheme, host, path, parsed.params, parsed.query, ""))
    return rebuilt


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def in_scope(url: str, allowed_domains: Iterable[str]) -> bool:
    """True when ``url`` belongs to one of the allowed domains (suffix match on host)."""
    host = host_of(url)
    if not host:
        return False
    for domain in allowed_domains:
        domain = domain.lower().lstrip(".")
        if host == domain or host.endswith(f".{domain}"):
            return True
    return False


def is_asset_link(url: str) -> bool:
    path = urlparse(url).path.lower()
    return any(path.endswith(suffix) for suffix in ASSET_SUFFIXES)


def is_skippable(href: str) -> bool:
    lowered = (href or "").strip().lower()
    if not lowered or lowered.startswith(NON_HTTP_SCHEMES):
        return True
    if lowered.startswith("#"):
        return True
    return False


@dataclass
class CrawlNode:
    """One discovered page and how it was reached."""

    url: str
    depth: int
    via: Optional[str] = None


@dataclass
class CrawlPlan:
    """Applies scope, robots and budget rules to a frontier."""

    config: ScanConfig
    robots: "RobotsCache"
    visited: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)
    _queue: deque[CrawlNode] = field(default_factory=deque)
    _page_count: int = 0

    def __post_init__(self) -> None:
        start = normalize_url(self.config.url)
        self._seen.add(start)
        self._queue.append(CrawlNode(url=start, depth=0))

    @property
    def exhausted(self) -> bool:
        return not self._queue

    def seed(self, url: str) -> None:
        """Force a URL into the frontier (used for manual sitemap entries)."""
        normalized = normalize_url(url)
        if normalized not in self._seen:
            self._seen.add(normalized)
            self._queue.append(CrawlNode(url=normalized, depth=0))

    def next(self) -> Optional[CrawlNode]:
        while self._queue:
            node = self._queue.popleft()
            reason = self._reject(node)
            if reason:
                self.skipped.append((node.url, reason))
                continue
            self.visited.append(node.url)
            self._page_count += 1
            return node
        return None

    def _reject(self, node: CrawlNode) -> Optional[str]:
        if node.depth > self.config.max_depth:
            return f"depth {node.depth} exceeds max_depth {self.config.max_depth}"
        if self._page_count >= self.config.max_pages:
            return f"max_pages {self.config.max_pages} reached"
        if not in_scope(node.url, self.config.effective_allowed_domains):
            return "outside allowed domains"
        if is_asset_link(node.url):
            return "downloadable asset, not a page"
        if self.config.respect_robots_txt and not self.robots.allowed(node.url):
            return "disallowed by robots.txt"
        return None

    def discover(self, node: CrawlNode, hrefs: Iterable[str]) -> int:
        """Add links found on ``node`` to the frontier; returns how many were new."""
        added = 0
        for href in hrefs:
            if is_skippable(href):
                continue
            url = normalize_url(href, base=node.url)
            if not url or url in self._seen:
                continue
            self._seen.add(url)
            if in_scope(url, self.config.effective_allowed_domains):
                added += 1
                self._queue.append(CrawlNode(url=url, depth=node.depth + 1, via=node.url))
        return added


class RobotsCache:
    """Per-host robots.txt reader with polite-mode enforcement."""

    def __init__(self, config: ScanConfig, timeout_s: float = 8.0) -> None:
        self.config = config
        self.timeout_s = timeout_s
        self.log = get_logger()
        self._parsers: dict[str, Optional[RobotFileParser]] = {}

    def _for(self, url: str) -> Optional[RobotFileParser]:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._parsers:
            if not self.config.respect_robots_txt:
                self._parsers[origin] = None
            else:
                parser = RobotFileParser()
                parser.set_url(f"{origin}/robots.txt")
                try:
                    response = httpx.get(
                        f"{origin}/robots.txt",
                        timeout=self.timeout_s,
                        follow_redirects=True,
                        headers={"User-Agent": _crawler_agent()},
                    )
                    if response.status_code < 400:
                        parser.parse(response.text.splitlines())
                        self.log.debug("loaded robots.txt for %s", origin)
                    else:
                        parser.parse([])
                except (httpx.HTTPError, OSError) as error:
                    self.log.debug("robots.txt unavailable for %s: %s", origin, error)
                    parser.parse([])
                self._parsers[origin] = parser
        return self._parsers[origin]

    def allowed(self, url: str) -> bool:
        if not self.config.respect_robots_txt:
            return True
        parser = self._for(url)
        if parser is None:
            return True
        try:
            return parser.can_fetch(_crawler_agent(), url)
        except Exception:
            return True


def _crawler_agent() -> str:
    return f"{DISPLAY_NAME} QA scanner"


def crawl(
    config: ScanConfig,
    links_of: Callable[[str], Iterable[str]],
    on_visit: Optional[Callable[[CrawlNode], None]] = None,
    robots: Optional[RobotsCache] = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Drive the BFS: for each queued page call ``links_of`` and enqueue the results.

    Returns the visited URLs and ``(url, reason)`` pairs for everything skipped.
    """
    log = get_logger()
    plan = CrawlPlan(config, robots or RobotsCache(config))
    while not plan.exhausted:
        node = plan.next()
        if node is None:
            break
        log.debug("crawling d%d %s", node.depth, node.url)
        if on_visit:
            on_visit(node)
        try:
            discovered = list(links_of(node.url))
        except Exception as error:  # a broken page must not abort the crawl
            log.warning("link extraction failed on %s: %s", node.url, error)
            discovered = []
        plan.discover(node, discovered)
    return plan.visited, plan.skipped
