"""Scan-scope checks: the ones that need every page capture, not one DOM."""

from __future__ import annotations

from typing import Any

import pytest

from bughunter.checks import content as content_check
from bughunter.checks import responsive as responsive_check
from bughunter.checks import seo as seo_check
from bughunter.checks.base import entries_for, is_registered, registry, run_check
from bughunter.config import DEVICE_PROFILES, ScanConfig
from bughunter.models import Severity
from tests.conftest import URL, box, context, dom, snapshot, text_block

OTHER = "https://shop.example/about.html"


def page(device: str, dom_data: dict[str, Any]):
    """A capture whose document width matches the profile screen."""
    width = DEVICE_PROFILES[device]["width"]
    return snapshot(dom(counters={"doc_client_w": width, "doc_scroll_w": width}, **dom_data),
                    device=device)


def wide(device: str, overflow_px: float = 200) -> Any:
    """The same page on one profile, with sideways scroll on top."""
    width = DEVICE_PROFILES[device]["width"]
    return snapshot(
        dom(counters={"doc_client_w": width, "doc_scroll_w": width + overflow_px},
            text_blocks=[text_block("wide", box=box(width - 90, 0, 400, 40))]),
        device=device,
    )


def nav_link(text: str, *, shown: bool = True) -> dict[str, Any]:
    return {
        "href_prop": f"https://shop.example/{text.lower()}", "href_attr": f"/{text.lower()}",
        "text": text, "box": box(0, 0, 60, 20), "path": f"nav > a.{text.lower()}",
        "shown": shown, "target": "", "rel": "", "onclick": "", "download": False,
        "aria": "", "title": "", "id": "", "cls": "nav-link", "role": "",
    }


# -------------------------------------------------------------------------- responsive


def test_a_breakpoint_that_only_breaks_small_is_the_bug() -> None:
    ctx = context(page("desktop", {}), siblings=[page("desktop", {}), wide("mobile")])
    findings = responsive_check.check_responsive(ctx)
    assert len(findings) == 1
    finding = findings[0]
    assert "Layout breaks at 390px" in finding.title
    assert finding.severity is Severity.MAJOR
    # attached to the narrow capture, not to whichever profile crawled first
    assert finding.device == "mobile"
    assert finding.evidence["overflow_px"] == pytest.approx(200.0)


def test_a_page_that_overflows_everywhere_is_not_a_breakpoint_bug() -> None:
    ctx = context(wide("desktop", 400), siblings=[wide("desktop", 400), wide("mobile")])
    assert responsive_check.check_responsive(ctx) == []


def test_one_capture_per_page_gives_responsive_nothing_to_compare() -> None:
    ctx = context(wide("mobile"), siblings=[wide("mobile")])
    assert responsive_check.check_responsive(ctx) == []


def test_a_scaled_desktop_page_faking_a_phone_viewport_is_major() -> None:
    fake = snapshot(dom(counters={"doc_client_w": 980, "doc_scroll_w": 980}), device="mobile")
    ctx = context(page("desktop", {}), siblings=[page("desktop", {}), fake])
    findings = responsive_check.check_responsive(ctx)
    assert [f.title for f in findings] == ["Page fakes a 980px viewport on mobile"]
    assert findings[0].severity is Severity.MAJOR


def test_text_clipped_only_on_the_small_screen_is_minor() -> None:
    clipped = text_block("Long label", scroll_w=400, client_w=180, overflow_hidden=True)
    small = snapshot(dom(counters={"doc_client_w": 390, "doc_scroll_w": 390},
                         text_blocks=[clipped]), device="mobile")
    big = page("desktop", {})
    findings = responsive_check.check_responsive(context(big, siblings=[big, small]))
    assert [f.title for f in findings] == ["Content truncated only on mobile"]
    assert findings[0].severity is Severity.MINOR


def _nav(hidden_on_mobile: bool, *, with_toggle: bool = False) -> list[Any]:
    links = [nav_link("About", shown=not hidden_on_mobile),
             nav_link("Contact", shown=not hidden_on_mobile)]
    controls = [{"tag": "button", "type": "button", "text": "", "box": box(340, 10, 40, 30),
                 "path": "button#menu", "shown": True, "disabled": False,
                 "id": "menu", "cls": "burger", "aria": "Open menu"}] if with_toggle else []
    small = snapshot(dom(counters={"doc_client_w": 390, "doc_scroll_w": 390},
                         links=links, controls=controls), device="mobile")
    big = snapshot(dom(counters={"doc_client_w": 1920, "doc_scroll_w": 1920},
                       links=[nav_link("About"), nav_link("Contact")]), device="desktop")
    return [big, small]


def test_navigation_that_vanishes_without_a_menu_button_is_critical() -> None:
    siblings = _nav(True)
    findings = responsive_check.check_responsive(context(siblings[0], siblings=siblings))
    assert [f.severity for f in findings] == [Severity.CRITICAL]
    assert "navigation links unreachable on mobile" in findings[0].title


def test_a_visible_menu_button_explains_the_hidden_navigation() -> None:
    siblings = _nav(True, with_toggle=True)
    assert responsive_check.check_responsive(context(siblings[0], siblings=siblings)) == []


def test_snapshots_from_another_browser_are_not_compared() -> None:
    big = page("desktop", {})
    small = snapshot(dom(counters={"doc_client_w": 390, "doc_scroll_w": 590}),
                     device="mobile", browser="firefox")
    assert responsive_check.check_responsive(context(big, siblings=[big, small])) == []


# -------------------------------------------------------------------------- seo:scan


def test_the_same_title_on_two_pages_is_a_duplicate() -> None:
    first = snapshot(dom(title="Example shop"), url=URL)
    second = snapshot(dom(title="example shop"), url=OTHER)
    findings = [f for f in seo_check.check_seo_scan(context(first, siblings=[first, second]))
                if f.title.startswith("Duplicate title")]
    assert len(findings) == 1
    assert findings[0].title == 'Duplicate title on 2 pages: “example shop”'
    assert sorted(findings[0].occurrences) == [OTHER, URL]


def test_one_page_seen_on_two_devices_is_not_two_pages() -> None:
    desktop = snapshot(dom(title="Example shop"), url=URL, device="desktop")
    mobile = snapshot(dom(title="Example shop"), url=URL, device="mobile")
    assert seo_check.check_seo_scan(
        context(desktop, siblings=[desktop, mobile])) == []


def test_duplicate_descriptions_are_cosmetic() -> None:
    metas = {"description": "the very same sentence on two different pages of this shop"}
    first = snapshot(dom(metas=metas), url=URL)
    second = snapshot(dom(metas=metas), url=OTHER)
    findings = [f for f in seo_check.check_seo_scan(context(first, siblings=[first, second]))
                if "description" in f.title]
    assert len(findings) == 1
    assert findings[0].severity is Severity.COSMETIC


# -------------------------------------------------------------------------- content:scan


def _body(text: str, url: str) -> Any:
    return snapshot(dom(body_text=text), url=url)


def test_mixed_regional_spellings_are_reported_once_per_site() -> None:
    pages = [_body("Choose your favourite colour colour today", URL),
             _body("A color that suits you", OTHER)]
    findings = content_check.check_content_scan(
        context(pages[0], siblings=pages, visited=[URL, OTHER]))
    assert len(findings) == 1
    assert "Mixed spelling variants" in findings[0].title
    assert findings[0].evidence["counts"]["colour"] == 2
    assert sorted(findings[0].occurrences) == [OTHER, URL]


def test_a_consistent_site_passes() -> None:
    pages = [_body("Choose your favourite colour", URL), _body("Your favourite colours", OTHER)]
    assert content_check.check_content_scan(context(pages[0], siblings=pages)) == []


# -------------------------------------------------------------------------- registry


def test_page_and_scan_scopes_are_registered_separately() -> None:
    assert is_registered("links", "page") and not is_registered("links", "scan")
    assert is_registered("responsive", "scan") and not is_registered("responsive", "page")
    assert set(registry()) == {
        "links@page", "console@page", "layout@page", "images@page", "accessibility@page",
        "content@page", "interactive@page", "performance@page", "seo@page", "seo@scan",
        "content@scan", "responsive@scan",
    }


def test_run_check_picks_the_scope_that_exists() -> None:
    ctx = context(page("desktop", {}), siblings=[page("desktop", {}), wide("mobile")])
    assert len(run_check("responsive", ctx)) == 1          # only registered at scan scope
    assert len(run_check("responsive:scan", ctx)) == 1
    assert run_check("seo", ctx) == []                     # bare name stays page-scope
    assert run_check("seo:scan", ctx) == []


def test_an_unknown_check_name_is_an_error() -> None:
    with pytest.raises(KeyError):
        run_check("nosuchcheck", context(page("desktop", {})))


def test_entries_for_follows_the_configured_check_list() -> None:
    config = ScanConfig.from_dict({"url": URL, "check": ["seo", "responsive"]})
    assert [entry.name for entry in entries_for(config, "scan")] == ["seo:scan", "responsive:scan"]
    assert [entry.name for entry in entries_for(config, "page")] == ["seo"]
