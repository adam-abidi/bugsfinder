"""Shared fixtures: synthetic configs, page snapshots and check contexts.

The checks all read one JSON-shaped DOM snapshot, so the unit tests build that
shape directly instead of launching a browser. ``dom()`` mirrors the keys produced
by ``SNAPSHOT_JS`` in :mod:`bughunter.checks.base`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

from bughunter.checks.base import CheckContext, PageSnapshot
from bughunter.config import ScanConfig
from bughunter.db import ScanStore
from bughunter.models import Category, Finding, PageResult, ScanResult, Severity

URL = "https://shop.example/index.html"
START = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def config() -> ScanConfig:
    return ScanConfig.from_dict({"url": URL, "max_pages": 5, "db_path": ":memory:"})


def box(x: float = 0, y: float = 0, w: float = 100, h: float = 40) -> dict[str, float]:
    return {"x": x, "y": y, "w": w, "h": h}


def text_block(text: str = "Some copy", **extra: Any) -> dict[str, Any]:
    """A rendered paragraph as ``SNAPSHOT_JS`` reports it."""
    record: dict[str, Any] = {
        "tag": "p", "text": text, "path": f"p.{abs(hash(text))}", "box": box(0, 0, 300, 40),
        "scroll_w": 300, "client_w": 300, "scroll_h": 40, "client_h": 40,
        "style": {"textOverflow": "clip"}, "shown": True, "overflow_hidden": False,
        "clip": {"clipped": False, "by": "", "dx": 0, "dy": 0, "overflow": ""},
    }
    record.update(extra)
    return record


def dom(**overrides: Any) -> dict[str, Any]:
    """A clean, passing page; override only the slice a test cares about."""
    base: dict[str, Any] = {
        "url": URL,
        "title": "Example shop — everything in order",
        "html_lang": "en",
        "html_dir": "",
        "charset": "UTF-8",
        "metas": {
            "description": "A demo shop whose pages pass every content and metadata check.",
            "keywords": "",
            "viewport": "width=device-width, initial-scale=1",
            "og_title": "Example shop",
            "og_image": "",
            "twitter_card": "",
            "robots": "",
            "canonical": URL,
            "refresh": "",
        },
        "headings": [{"level": 1, "text": "Example shop", "box": box(), "shown": True,
                      "path": "h1"}],
        "links": [],
        "images": [],
        "controls": [],
        "selects": [],
        "forms": [],
        "lists": [],
        "tables": [],
        "text_blocks": [],
        "focusables": [],
        "resources": [],
        "counters": {
            "doc_scroll_w": 1280, "doc_scroll_h": 900, "doc_client_w": 1280,
            "doc_client_h": 900, "body_scroll_w": 1280, "body_scroll_h": 900,
            "inner_w": 1280, "inner_h": 900, "dpr": 1, "viewport_w": 1280,
        },
        "iframes": [],
        "body_text": "Example shop",
        "element_count": 40,
        "scripts": [],
        "has_skipped_nav": False,
        "fixed_sticky": [],
    }
    for key, value in overrides.items():
        if key == "metas":
            base["metas"].update(value)
        elif key == "counters":
            base["counters"].update(value)
        else:
            base[key] = value
    return base


def snapshot(
    dom_data: Optional[dict[str, Any]] = None,
    *,
    url: str = URL,
    device: str = "desktop",
    browser: str = "chromium",
    **overrides: Any,
) -> PageSnapshot:
    payload = dom_data if dom_data is not None else dom()
    payload.setdefault("url", url)
    return PageSnapshot(url=url, device=device, browser=browser, dom=payload, **overrides)


def context(
    snap: PageSnapshot,
    config: Optional[ScanConfig] = None,
    *,
    siblings: Optional[list[PageSnapshot]] = None,
    visited: Optional[list[str]] = None,
    shared: Optional[dict[str, Any]] = None,
    shots_dir: Optional[Path] = None,
) -> CheckContext:
    return CheckContext(
        config=config or ScanConfig.from_dict({"url": snap.url}),
        snapshot=snap,
        shots_dir=shots_dir or Path("scratch/test-shots"),
        page=None,
        siblings=siblings or [snap],
        visited_urls=visited if visited is not None else [snap.url],
        shared=shared if shared is not None else {},
    )


def finding(title: str = "Something is broken", **overrides: Any) -> Finding:
    """A finding with every required field filled in for pure-model tests."""
    payload: dict[str, Any] = {
        "severity": Severity.MAJOR,
        "category": Category.BUG,
        "page_url": URL,
        "device": "desktop",
        "browser": "chromium",
        "steps": [f"Open {URL}."],
        "expected": "It works.",
        "actual": "It does not.",
        "check": "links",
    }
    payload.update(overrides)
    if isinstance(payload["severity"], str):
        payload["severity"] = Severity.from_str(payload["severity"])
    if isinstance(payload["category"], str):
        payload["category"] = Category.from_str(payload["category"])
    return Finding(title=title, **payload)


def make_result(
    scan_id: str,
    findings: list[Finding],
    url: str = "https://shop.example",
    *,
    screenshot: Optional[Path] = None,
) -> ScanResult:
    """A finished scan with one desktop capture, ready for reports and the store."""
    return ScanResult(
        scan_id=scan_id,
        target_url=url,
        started_at=START,
        finished_at=START + timedelta(seconds=90),
        findings=findings,
        pages=[
            PageResult(
                url=f"{url}/index.html",
                device="desktop",
                browser="chromium",
                status=200,
                load_ms=812.34,
                lcp_ms=1400.0,
                requests=24,
                transferred_bytes=980_000,
                console_errors=["TypeError: x is undefined"],
                failed_requests=["https://shop.example/missing.js"],
                mixed_content=["https://shop.example → http://cdn.example/a.css"],
                screenshot=screenshot or Path("shots/desktop.png"),
            )
        ],
        crawled_urls=[f"{url}/index.html", f"{url}/about.html"],
        skipped_urls=[f"{url}/private"],
        devices=["desktop", "mobile"],
        browsers=["chromium"],
        config={"url": url, "polite": True},
        errors=["content: could not parse"],
        output_dir=Path("reports") / scan_id,
        score=42.0,
    )


@pytest.fixture
def store(tmp_path: Path) -> ScanStore:
    return ScanStore(tmp_path / "history.sqlite3")
