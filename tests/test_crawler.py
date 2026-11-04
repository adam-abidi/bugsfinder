"""Crawling policy: scope, depth, budget, robots.txt and skippable hrefs."""

from __future__ import annotations

import pytest

from bughunter.config import ScanConfig
from bughunter.crawler import (
    CrawlPlan,
    RobotsCache,
    crawl,
    host_of,
    in_scope,
    is_asset_link,
    is_skippable,
    normalize_url,
)

START = "https://shop.example/index.html"


class FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


def test_normalize_url_drops_fragments_and_default_ports() -> None:
    assert normalize_url("https://shop.example:443/a#b") == "https://shop.example/a"
    assert normalize_url("http://shop.example:80/a?x=1#y") == "http://shop.example/a?x=1"
    assert normalize_url("HTTPS://SHOP.Example/A") == "https://shop.example/A"
    assert normalize_url("about.html", base=START) == "https://shop.example/about.html"
    assert normalize_url("mailto:hi@example.com") == "mailto:hi@example.com"


def test_host_of_and_in_scope_use_suffix_matching() -> None:
    assert host_of(START) == "shop.example"
    assert in_scope("https://shop.example/a", ["shop.example"])
    assert in_scope("https://www.shop.example/a", ["shop.example"])
    assert not in_scope("https://evil-shop.example/a", ["shop.example"])
    assert not in_scope("https://example.com/a", ["shop.example"])
    assert not in_scope("not a url", ["shop.example"])


@pytest.mark.parametrize(
    "href", ["", "#top", "mailto:a@b.c", "tel:123", "javascript:void(0)", "data:image/png,x"]
)
def test_non_http_href_is_skipped(href: str) -> None:
    assert is_skippable(href)


def test_asset_links_are_not_crawled_as_pages() -> None:
    assert is_asset_link("https://shop.example/manual.pdf")
    assert is_asset_link("https://shop.example/app.zip?v=2")
    assert not is_asset_link("https://shop.example/pricing")


def make_plan(**overrides) -> CrawlPlan:
    config = ScanConfig.from_dict({"url": START, "respect_robots_txt": False, **overrides})
    robots = RobotsCache(config)
    return CrawlPlan(config, robots)


def test_bfs_respects_max_pages_and_reports_why_it_stopped() -> None:
    links = {
        START: [f"{START}?p={i}" for i in range(10)],
    }

    def links_of(url: str) -> list[str]:
        return links.get(url, [])

    visited, skipped = crawl(
        ScanConfig.from_dict({"url": START, "max_pages": 3, "max_depth": 1,
                              "respect_robots_txt": False}),
        links_of,
    )
    assert len(visited) == 3
    assert any(reason.startswith("max_pages") for _, reason in skipped)


def test_depth_limit_stops_the_frontier() -> None:
    config = ScanConfig.from_dict(
        {"url": START, "max_pages": 50, "max_depth": 0, "respect_robots_txt": False}
    )
    visited, skipped = crawl(config, lambda url: [f"{START}?deeper=1"])
    assert visited == [START]
    assert skipped and skipped[0][1].startswith("depth")


def test_offsite_links_are_never_visited_unless_allowed() -> None:
    config = ScanConfig.from_dict({"url": START, "max_pages": 10, "respect_robots_txt": False})
    visited, _ = crawl(config, lambda url: ["https://other.test/page", "https://shop.example/x"])
    assert visited == [START, "https://shop.example/x"]

    allowed = ScanConfig.from_dict(
        {"url": START, "max_pages": 10, "allowed_domains": ["other.test"],
         "respect_robots_txt": False}
    )
    visited, _ = crawl(allowed, lambda url: ["https://other.test/page"])
    assert "https://other.test/page" in visited


def test_duplicates_are_only_queued_once() -> None:
    plan = make_plan(max_pages=10)
    node = plan.next()
    assert node is not None and node.url == START
    added = plan.discover(
        node, [f"{START}?x=1", f"{START}?x=1#frag", f"{START}?x=2", "mailto:a@b.c"]
    )
    assert added == 2
    assert plan.discover(node, [START, f"{START}#top"]) == 0
    queued = [entry.url for entry in plan._queue]
    assert queued == [f"{START}?x=1", f"{START}?x=2"]
    assert all(entry.depth == 1 for entry in plan._queue)


def test_robots_txt_disallow_is_respected(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setattr(
        httpx, "get", lambda url, **kw: FakeResponse("User-agent: *\nDisallow: /private\n")
    )
    config = ScanConfig.from_dict({"url": START, "max_pages": 10})
    robots = RobotsCache(config)
    assert robots.allowed(f"{START}") is True
    assert robots.allowed("https://shop.example/private/secret") is False

    visited, skipped = crawl(config, lambda url: [
        "https://shop.example/private/secret", "https://shop.example/public"
    ], robots=robots)
    assert visited == [START, "https://shop.example/public"]
    assert any(reason == "disallowed by robots.txt" for _, reason in skipped)


def test_missing_robots_txt_does_not_block_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, **kw: FakeResponse("", status_code=404))
    robots = RobotsCache(ScanConfig.from_dict({"url": START}))
    assert robots.allowed("https://shop.example/anything") is True


def test_network_failure_in_robots_txt_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def boom(url, **kw):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "get", boom)
    robots = RobotsCache(ScanConfig.from_dict({"url": START}))
    assert robots.allowed("https://shop.example/anything") is True


def test_polite_off_skips_robots_entirely(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def boom(url, **kw):
        raise AssertionError("robots.txt must not be fetched when respect_robots_txt is off")

    monkeypatch.setattr(httpx, "get", boom)
    config = ScanConfig.from_dict({"url": START, "respect_robots_txt": False})
    assert RobotsCache(config).allowed("https://shop.example/private") is True


def test_a_page_that_throws_does_not_abort_the_crawl() -> None:
    def links_of(url: str) -> list[str]:
        if url == START:
            raise RuntimeError("browser exploded")
        return []

    visited, _ = crawl(
        ScanConfig.from_dict({"url": START, "respect_robots_txt": False}), links_of
    )
    assert visited == [START]
