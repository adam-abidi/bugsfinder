"""Page-level checks driven from synthetic DOM snapshots - no browser involved."""

from __future__ import annotations

from typing import Any, Optional

import pytest

from bughunter.checks import console as console_check
from bughunter.checks import content as content_check
from bughunter.checks import images as images_check
from bughunter.checks import interactive as interactive_check
from bughunter.checks import layout as layout_check
from bughunter.checks import links as links_check
from bughunter.checks import performance as performance_check
from bughunter.checks import seo as seo_check
from bughunter.checks.a11y import check_accessibility
from bughunter.checks.base import PageSnapshot, register_check
from bughunter.checks.links import PROBE_KEY, ProbeResult
from bughunter.config import ScanConfig
from bughunter.models import Severity
from tests.conftest import URL, box, context, dom, finding, snapshot, text_block

START = URL


def run(fn, snap: PageSnapshot, **kwargs) -> list:
    return fn(context(snap, **kwargs))


def link(href: str, text: str = "Buy now", *, shown: bool = True, **extra: Any) -> dict[str, Any]:
    """A link as the snapshot script would report it (absolute + raw attribute)."""
    from urllib.parse import urljoin

    record = {
        "href_prop": urljoin(START, href),
        "href_attr": href,
        "text": text,
        "box": box(0, 0, 80, 20),
        "path": "body > main > a",
        "shown": shown,
        "target": "",
        "rel": "",
        "onclick": "",
        "download": False,
        "aria": "",
        "title": "",
        "id": "",
        "cls": "",
        "role": "",
    }
    record.update(extra)
    return record


class FakeProbe:
    """Stands in for :class:`LinkProbe`; records what was asked and replies from a map."""

    def __init__(self, results: Optional[dict[str, ProbeResult]] = None,
                 default: Optional[ProbeResult] = None) -> None:
        self.results = results or {}
        self.default = default or ProbeResult(url="", status=200)
        self.asked: list[tuple[str, bool]] = []

    def probe(self, url: str, *, external: bool) -> ProbeResult:
        self.asked.append((url, external))
        result = self.results.get(url, self.default)
        return ProbeResult(url=url, status=result.status, final_url=result.final_url or url,
                           chain=list(result.chain), error=result.error, method=result.method)


def ctx_with_probe(links: list[dict[str, Any]], probe: FakeProbe):
    snap = snapshot(dom(links=links))
    return context(snap, shared={PROBE_KEY: probe})


# -------------------------------------------------------------------------- links


def test_links_check_is_a_no_op_without_a_probe() -> None:
    snap = snapshot(dom(links=[link("/a")]))
    assert links_check.check_links(context(snap)) == []


def test_unreachable_internal_link_is_major() -> None:
    href = "https://shop.example/missing"
    probe = FakeProbe({href: ProbeResult(url=href, error="[Errno -2] name not resolved")})
    findings = links_check.check_links(ctx_with_probe([link("/missing", text="Docs")], probe))
    assert len(findings) == 1
    assert findings[0].severity is Severity.MAJOR
    assert "Unreachable internal link" in findings[0].title
    assert findings[0].actual.count("Errno") == 1


def test_server_error_link_is_critical_and_client_error_is_major() -> None:
    boom = "https://shop.example/boom"
    gone = "https://shop.example/gone"
    probe = FakeProbe({boom: ProbeResult(url=boom, status=500),
                       gone: ProbeResult(url=gone, status=404)})
    findings = links_check.check_links(
        ctx_with_probe([link("/boom", text="Stock"), link("/gone", text="Blog")], probe)
    )
    by_title = {f.page_url: f for f in findings}
    assert len(findings) == 2
    severities = {f.severity for f in findings}
    assert severities == {Severity.CRITICAL, Severity.MAJOR}
    assert any("HTTP 500" in f.title for f in findings)
    assert any("HTTP 404" in f.title for f in findings)
    assert by_title  # each attached to its own page


def test_external_links_are_probed_with_head_only() -> None:
    """The prober is asked with ``external=True``; HEAD is what LinkProbe then uses."""
    href = "https://partner.test/deal"
    probe = FakeProbe(default=ProbeResult(url=href, status=200))
    links_check.check_links(ctx_with_probe([link(href, text="Partner")], probe))
    assert probe.asked == [(href, True)]
    internal = "https://shop.example/page"
    probe2 = FakeProbe(default=ProbeResult(url=internal, status=200))
    links_check.check_links(ctx_with_probe([link("/page")], probe2))
    assert probe2.asked == [(internal, False)]


def test_head_probes_stay_honest_about_dead_off_site_hosts() -> None:
    """A host that will not answer HEAD is unverifiable; a host that does not exist is broken."""
    config = ScanConfig.from_dict({"url": URL})

    def probing(answer: ProbeResult) -> links_check.LinkProbe:
        probe = links_check.LinkProbe(config)
        probe._request = lambda url, method: ProbeResult(
            url=url, status=answer.status, final_url=answer.final_url,
            chain=list(answer.chain), error=answer.error, method=method,
        )
        return probe

    refused = probing(ProbeResult(url="", status=405, error=""))
    assert refused.probe("https://partner.test/deal", external=True).status is None
    assert refused.probe("https://partner.test/deal", external=True).error == ""

    timed_out = probing(ProbeResult(url="", error="timed out after 10s"))
    assert timed_out.probe("https://slow.test/", external=True).error == ""

    # everything else is a real defect and must survive the HEAD pass
    for answer in (
        ProbeResult(url="", error="[Errno 11001] getaddrinfo failed"),
        ProbeResult(url="", error="redirect loop (too many redirects)"),
        ProbeResult(url="", status=404),
    ):
        result = probing(answer).probe("https://demo.bughunter.local/x.html", external=True)
        assert (result.error, result.status) == (answer.error, answer.status), answer

    robots = probing(ProbeResult(url="", error="skipped: disallowed by robots.txt"))
    assert robots.probe("https://partner.test/x", external=True).error.startswith("skipped:")

    # internal links are fetched with GET and never neutralised
    internal = probing(ProbeResult(url="", status=404))
    assert internal.probe(f"{URL}/gone", external=False).status == 404


def test_long_redirect_chain_is_reported_once_as_minor() -> None:
    href = "https://shop.example/chain"
    chain = [(301, "a"), (302, "b"), (302, "c")]
    probe = FakeProbe({href: ProbeResult(url=href, status=200, final_url=href, chain=chain)})
    findings = links_check.check_links(ctx_with_probe([link("/chain")], probe))
    assert [f.severity for f in findings] == [Severity.MINOR]
    assert "redirect chain" in findings[0].title.lower()


def test_internal_link_escaping_the_allowed_domains_is_flagged() -> None:
    href = "https://shop.example/outward"
    probe = FakeProbe({href: ProbeResult(url=href, status=200, final_url="https://elsewhere.test/x")})
    findings = links_check.check_links(ctx_with_probe([link("/outward")], probe))
    assert any("escapes" in f.title for f in findings)


def test_link_text_and_target_mismatch_is_a_bug() -> None:
    href = "https://acme.test/deal"
    probe = FakeProbe(default=ProbeResult(url=href, status=200))
    findings = links_check.check_links(
        ctx_with_probe([link(href, text="Read more on globex.com")], probe)
    )
    assert any("globex.com" in f.title and "acme.test" in f.title for f in findings)


def test_blank_external_link_without_noopener_is_cosmetic() -> None:
    href = "https://partner.test/deal"
    probe = FakeProbe(default=ProbeResult(url=href, status=200))
    findings = links_check.check_links(
        ctx_with_probe([link(href, target="_blank", rel="")], probe)
    )
    assert [f.severity for f in findings] == [Severity.COSMETIC]
    safe = links_check.check_links(
        ctx_with_probe([link(href, target="_blank", rel="noopener")], probe)
    )
    assert safe == []


def test_href_attribute_that_disagrees_with_the_resolved_target_is_a_bug() -> None:
    href = "https://shop.example/advertised"
    probe = FakeProbe(default=ProbeResult(url=href, status=200))
    snap = snapshot(dom(links=[link("/advertised")]))
    snap.dom["links"][0]["href_prop"] = "https://shop.example/actually-here"
    findings = links_check.check_links(
        context(snap, shared={PROBE_KEY: probe})
    )
    assert any("other than its href" in f.title for f in findings)


def test_fragments_and_non_http_hrefs_are_never_probed() -> None:
    probe = FakeProbe()
    links = [link("#top"), link("mailto:hi@example.com"), link(""), link("javascript:void(0)")]
    assert links_check.check_links(ctx_with_probe(links, probe)) == []
    assert probe.asked == []


def test_links_helper_functions() -> None:
    assert links_check._domain_mentioned_in_text({"text": "see acme.com for details",
                                                 "aria": "", "title": ""}) == "acme.com"
    assert links_check._domain_mentioned_in_text({"text": "nothing here",
                                                 "aria": "", "title": ""}) is None
    resolved = links_check._resolve_attribute(START, {"href_attr": "/a?x=1#frag"})
    assert resolved == "https://shop.example/a?x=1"
    assert links_check._resolve_attribute(START, {"href_attr": None}) is None
    assert links_check._short_error(RuntimeError("first line\nsecond line")) == "first line"
    assert links_check._short_error(RuntimeError("")) == "RuntimeError"


# -------------------------------------------------------------------------- console


def test_console_reports_errors_failed_requests_and_mixed_content() -> None:
    snap = snapshot(
        dom(),
        page_errors=["TypeError: cannot read property 'x' of undefined"],
        console_errors=["Failed to load resource: net::ERR_CONNECTION_REFUSED"],
        failed_requests=["https://shop.example/app.js (net::ERR_404)",
                         "https://shop.example/hero.png (net::ERR_404)"],
        mixed_content=["https://shop.example → http://cdn.example/a.css"],
    )
    findings = console_check.check_console(context(snap))
    titles = [f.title for f in findings]
    assert any("Uncaught script error" in t for t in titles)
    assert any("Console error" in t for t in titles)
    assert any("failed request" in t for t in titles)
    assert any("Mixed content" in t for t in titles)
    severities = {f.title.split(":")[0]: f.severity for f in findings}
    assert severities["Uncaught script error"] is Severity.CRITICAL
    assert severities["Mixed content"] is Severity.MAJOR


def test_console_noise_is_ignored() -> None:
    snap = snapshot(
        dom(),
        page_errors=["Failed to load resource: favicon.ico 404"],
        console_errors=["ResizeObserver loop completed with undelivered notifications."],
        failed_requests=["https://shop.example/favicon.ico (net::ERR_ABORTED DevTools)"],
    )
    assert console_check.check_console(context(snap)) == []


def test_failed_requests_are_grouped_by_resource_kind() -> None:
    snap = snapshot(
        dom(),
        failed_requests=[f"https://shop.example/{n}.js (404)" for n in ("a", "b", "c")],
    )
    findings = console_check.check_console(context(snap))
    assert len(findings) == 1
    assert "3 failed requests (script or stylesheet)" in findings[0].title
    assert findings[0].severity is Severity.MAJOR


# -------------------------------------------------------------------------- images


def image(src: str, *, alt: Optional[str] = "a car", path: str = "img", **extra: Any) -> dict:
    record = {
        "src_attr": src,
        "srcset": "",
        "current": f"https://shop.example/{src}",
        "alt": alt,
        "alt_present": alt is not None,
        "role": "",
        "loading": "",
        "decoding": "",
        "natural_w": 800,
        "natural_h": 600,
        "complete": True,
        "box": box(0, 0, 400, 300),
        "path": path,
        "shown": True,
        "in_link": False,
        "aria": "",
        "title": "",
        "style": {},
    }
    record.update(extra)
    return record


def test_images_missing_alt_becomes_one_accessibility_finding() -> None:
    snap = snapshot(dom(images=[
        image("a.png", alt=None, path="img.a"),
        image("b.png", alt=None, path="img.b"),
        image("c.png", alt="ok", path="img.c"),
    ]))
    findings = images_check.check_images(context(snap))
    assert len(findings) == 1
    assert findings[0].title.startswith("2 images without alt text")
    assert findings[0].severity is Severity.MAJOR
    assert sorted(findings[0].elements) == ["img.a", "img.b"]
    assert len(findings[0].annotations) == 2


def test_image_inside_a_linked_button_with_aria_label_is_fine() -> None:
    snap = snapshot(dom(images=[image("a.png", alt=None, in_link=True, aria="Cart")]))
    assert images_check.check_images(context(snap)) == []


def test_broken_and_zero_sized_images_are_separate_findings() -> None:
    snap = snapshot(dom(images=[
        image("gone.png", complete=True, natural_w=0, natural_h=0, path="img.gone"),
        image("tiny.png", box=box(0, 0, 0, 0), path="img.tiny"),
    ]))
    findings = images_check.check_images(context(snap))
    titles = [f.title for f in findings]
    assert any("failed to load" in t for t in titles)
    assert any("zero size" in t for t in titles)


def test_oversized_image_uses_the_resource_timing_and_merges_by_file_name() -> None:
    heavy = image("hero.png", path="img.hero", natural_w=2400, box=box(0, 0, 400, 300))
    snap = snapshot(dom(
        images=[heavy],
        resources=[{"name": heavy["current"], "type": "img", "transfer": 900_000,
                    "decoded": 3_000_000, "duration": 40}],
    ))
    findings = images_check.check_images(context(snap))
    oversized = [f for f in findings if f.title.startswith("Oversized image")]
    assert len(oversized) == 1
    assert oversized[0].elements == ["hero.png"]
    assert oversized[0].severity is Severity.MAJOR  # > 1 MB


def test_downscaled_image_is_flagged_even_when_the_file_is_small() -> None:
    snap = snapshot(dom(images=[image("wide.png", natural_w=2000, box=box(0, 0, 300, 200))]))
    findings = [f for f in images_check.check_images(context(snap))
                if f.title.startswith("Oversized image")]
    assert findings and "delivered at 2000px" in findings[0].title
    assert findings[0].severity is Severity.MINOR


def test_images_check_tolerates_an_empty_page() -> None:
    assert images_check.check_images(context(snapshot(dom(images=[])))) == []


# -------------------------------------------------------------------------- layout


def test_horizontal_overflow_is_reported_with_the_offending_elements() -> None:
    snap = snapshot(dom(
        counters={"doc_scroll_w": 1900, "doc_client_w": 1280},
        text_blocks=[text_block("wide", box=box(900, 0, 900, 40))],
    ))
    findings = layout_check.check_layout(context(snap))
    assert findings and findings[0].severity is Severity.MAJOR
    assert "Horizontal scrolling" in findings[0].title or "scroll" in findings[0].title.lower()


def test_no_overflow_finding_when_the_page_fits() -> None:
    snap = snapshot(dom(counters={"doc_scroll_w": 1280, "doc_client_w": 1280}))
    assert layout_check.check_layout(context(snap)) == []


def test_ellipsised_text_is_not_reported_as_clipped() -> None:
    snap = snapshot(dom(text_blocks=[
        text_block("cut", scroll_w=600, client_w=100, overflow_hidden=True,
                   style={"textOverflow": "ellipsis"}),
    ]))
    assert [f for f in layout_check.check_layout(context(snap)) if "clip" in f.title.lower()] == []


def test_truncated_text_without_ellipsis_is_reported() -> None:
    snap = snapshot(dom(text_blocks=[
        text_block("cut", scroll_w=600, client_w=100, overflow_hidden=True,
                   style={"textOverflow": ""}, path="p#intro"),
    ]))
    findings = layout_check.check_layout(context(snap))
    assert findings and findings[0].severity is Severity.MAJOR


def test_find_overlaps_pairs_only_genuinely_colliding_siblings() -> None:
    a = {"path": "h1", "box": box(0, 0, 100, 40), "text": "Title"}
    b = {"path": "p", "box": box(5, 0, 100, 40), "text": "Body"}
    far = {"path": "footer", "box": box(0, 900, 100, 40), "text": "Footer"}
    inside = {"path": "span", "box": box(10, 5, 50, 20), "text": "Inside"}
    # ratio is overlap / smaller box area: 95x40 over 100x40
    assert layout_check.find_overlaps([a, b, far]) == [(a, b, pytest.approx(0.95))]
    assert layout_check.find_overlaps([a, inside]) == []      # containment, not collision
    assert layout_check.find_overlaps([a, a]) == []           # same path prefix
    assert layout_check.find_overlaps([]) == []


def test_offscreen_control_is_a_bug() -> None:
    control = {"tag": "button", "type": "", "text": "Menu", "box": box(-60, 10, 50, 30),
               "path": "button#menu", "shown": True, "disabled": False}
    snap = snapshot(dom(controls=[control]))
    findings = layout_check.check_layout(context(snap))
    assert any(f.severity is Severity.MAJOR and "off" in f.title.lower() for f in findings)


# -------------------------------------------------------------------------- content


def test_content_finds_repeated_words_typos_and_placeholders() -> None:
    snap = snapshot(dom(
        text_blocks=[
            text_block("the the quick brown fox"),
            text_block("Please recieve my seperate package"),
        ],
        body_text="Lorem ipsum dolor sit amet, contact us below.",
    ))
    findings = content_check.check_content(context(snap))
    titles = " | ".join(f.title for f in findings)
    assert "Repeated word" in titles
    assert "recieve" in titles and "seperate" in titles
    assert "Placeholder text left published" in titles


def test_content_flags_empty_list_items_and_vague_links() -> None:
    snap = snapshot(dom(
        lists=[{"tag": "ul", "path": "ul", "box": box(), "shown": True, "role": "",
                "items": [{"text": "", "html": "<br>", "box": box(), "path": "li",
                           "shown": True, "marker_display": "list-item"}]}],
        links=[link("/manual", text="click here")],
    ))
    findings = content_check.check_content(context(snap))
    titles = " | ".join(f.title for f in findings)
    assert "empty list item" in titles
    assert "non-descriptive" in titles


def test_content_helper_contracts() -> None:
    assert content_check._repeated_words("we had had enough") == []
    assert content_check._repeated_words("the the cat")[0][0].lower() == "the the"
    # the stem regex needs 3+ letters, so "aa aa" is not treated as a doubled word
    assert content_check._repeated_words("aa aa cat") == []
    assert ("recieve", "receive", 0) in content_check._misspellings("recieve this")
    assert content_check._misspellings("clean text here") == []
    assert "lorem ipsum" in content_check._placeholders("Lorem ipsum here")[0].lower()
    assert content_check._placeholders("nothing") == []
    counts = content_check._variant_counts(content_check._tokens("colour colour center"))
    assert counts[("colour", "color")]["colour"] == 2


def test_missing_space_after_a_full_stop_is_cosmetic_and_reported_once() -> None:
    snap = snapshot(dom(text_blocks=[
        text_block("End of sentence.Next one here"), text_block("Also wrong.Next"),
    ]))
    findings = [f for f in content_check.check_content(context(snap)) if "Missing space" in f.title]
    assert len(findings) == 1
    assert findings[0].severity is Severity.COSMETIC


# -------------------------------------------------------------------------- seo


def test_seo_page_reports_metadata_problems() -> None:
    snap = snapshot(dom(
        title="Shop",
        metas={"description": "too short", "canonical": "shop.example", "viewport": ""},
        headings=[],
    ))
    findings = seo_check.check_seo_page(context(snap))
    titles = [f.title for f in findings]
    assert any("Title is very short" in t for t in titles)
    assert any("Meta description length problem" in t for t in titles)
    assert any("Canonical href is not a usable URL" in t for t in titles)
    assert any("No visible H1 heading" in t for t in titles)
    assert any("Missing viewport meta tag" in t for t in titles)


def test_seo_accepts_a_well_formed_page() -> None:
    assert seo_check.check_seo_page(context(snapshot(dom()))) == []


def test_absent_title_and_description_are_major_and_minor() -> None:
    snap = snapshot(dom(title="", metas={"description": "", "canonical": "", "viewport": ""}))
    findings = seo_check.check_seo_page(context(snap))
    assert any(f.title == "Page has no title" and f.severity is Severity.MAJOR for f in findings)
    assert any(f.title == "Missing meta description" for f in findings)


def test_duplicate_canonical_tags_are_counted_from_the_html() -> None:
    snap = snapshot(dom())
    snap.html = '<link rel="canonical" href="a"><link rel=\'canonical\' href="b">'
    findings = [f for f in seo_check.check_seo_page(context(snap)) if "canonical tags" in f.title]
    assert findings and findings[0].severity is Severity.MAJOR


def test_long_title_is_flagged_as_truncated() -> None:
    snap = snapshot(dom(title="x" * 80))
    assert any("truncated" in f.title for f in seo_check.check_seo_page(context(snap)))


# -------------------------------------------------------------------------- performance


def test_slow_load_lcp_weight_and_request_count_each_cost_a_finding() -> None:
    snap = snapshot(dom(), load_ms=9_000, lcp_ms=6_000, transferred_bytes=9_000_000, requests=140)
    findings = performance_check.check_performance(context(snap))
    titles = [f.title for f in findings]
    assert any("Slow page load" in t for t in titles)
    assert any("Largest Contentful Paint" in t for t in titles)
    assert any("Heavy page" in t for t in titles)
    assert any("requests to render" in t for t in titles)
    assert all(f.severity is Severity.MAJOR for f in findings if "Slow page load" in f.title)


def test_fast_page_with_a_sluggish_hero_is_only_a_timing_finding() -> None:
    # image *weight* belongs to the images check, but a 9s image is still slow here
    snap = snapshot(
        dom(resources=[
            {"name": "https://shop.example/hero.png", "type": "img", "transfer": 5_000_000,
             "decoded": 0, "duration": 9_000},
        ]),
        load_ms=400, lcp_ms=900, transferred_bytes=200_000, requests=20,
    )
    findings = performance_check.check_performance(context(snap))
    assert [f.title for f in findings] == ["Slow resource: 9000ms for hero.png"]


def test_a_fully_budgeted_page_passes() -> None:
    snap = snapshot(
        dom(resources=[
            {"name": "https://shop.example/hero.png", "type": "img", "transfer": 5_000_000,
             "decoded": 0, "duration": 400},
        ]),
        load_ms=400, lcp_ms=900, transferred_bytes=200_000, requests=20,
    )
    assert performance_check.check_performance(context(snap)) == []


def test_heavy_script_and_slow_resource_are_reported() -> None:
    snap = snapshot(
        dom(resources=[
            {"name": "https://shop.example/vendor.js", "type": "script", "transfer": 4_000_000,
             "decoded": 0, "duration": 5_000},
            {"name": "https://shop.example/slow.css", "type": "link", "transfer": 500_000,
             "decoded": 0, "duration": 4_000},
        ]),
        load_ms=400,
    )
    titles = [f.title for f in performance_check.check_performance(context(snap))]
    assert any("Very large file: vendor.js" in t for t in titles)
    assert any("Slow resource" in t for t in titles)


def test_config_thresholds_are_honoured() -> None:
    config = ScanConfig.from_dict(
        {"url": START, "load_time_warn_s": 0.1, "lcp_warn_ms": 1, "page_weight_warn_mb": 0.001}
    )
    snap = snapshot(dom(), load_ms=500, lcp_ms=50, transferred_bytes=10_000)
    findings = performance_check.check_performance(context(snap, config=config))
    assert len(findings) >= 3


# -------------------------------------------------------------------------- interactive / a11y


def test_dead_links_are_found_without_touching_a_browser() -> None:
    snap = snapshot(dom(links=[
        link("#", text="Do nothing button"),
        link("javascript:void(0)", text="Fake"),
        link("/real", text="Fine"),
    ]))
    findings = interactive_check.check_interactive(context(snap))
    assert len(findings) == 2
    assert {f.severity for f in findings} == {Severity.MAJOR}
    assert all(f.category.value == "Bug" for f in findings)


def test_interactive_stops_at_the_dead_links_when_there_is_no_page() -> None:
    """Everything after the dead-link pass needs a live page and must not run."""
    control = {"tag": "button", "type": "", "text": "Tab", "box": box(), "path": "button",
               "shown": True, "disabled": False, "has_onclick": True, "href_attr": "/x"}
    snap = snapshot(dom(controls=[control], links=[]))
    assert interactive_check.check_interactive(context(snap)) == []


def test_accessibility_dom_only_findings() -> None:
    snap = snapshot(dom(
        html_lang="",
        headings=[
            {"level": 1, "text": "Top", "box": box(), "shown": True, "path": "h1"},
            {"level": 4, "text": "Deep", "box": box(0, 40, 100, 20), "shown": True, "path": "h4"},
        ],
    ))
    findings = check_accessibility(context(snap))
    titles = [f.title for f in findings]
    assert any("missing a lang" in t for t in titles)
    assert any("Heading order skips from H1 to H4" in t for t in titles)


def test_accessibility_with_a_healthy_dom_reports_nothing_dom_only() -> None:
    findings = check_accessibility(context(snapshot(dom())))
    assert [f.title for f in findings if "lang" in f.title or "Heading order" in f.title] == []


def test_checks_are_registered_under_their_config_names() -> None:
    from bughunter.checks import registry
    from bughunter.config import ALL_CHECKS

    assert set(ALL_CHECKS) <= {entry.module for entry in registry().values()}
    assert "responsive@scan" in registry() and "responsive@page" not in registry()
