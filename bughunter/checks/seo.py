"""Check 9 - SEO basics, per page and across the whole crawl."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Category, Finding, Severity
from bughunter.crawler import normalize_url

TITLE_MIN, TITLE_MAX = 15, 65
DESC_MIN, DESC_MAX = 50, 165


@register_check("seo")
def check_seo_page(ctx: CheckContext) -> list[Finding]:
    """Title, description, canonical and heading basics on a single page."""
    dom = ctx.dom
    metas: dict[str, Any] = dom.get("metas") or {}
    title = (dom.get("title") or "").strip()
    description = (metas.get("description") or "").strip()
    canonical = (metas.get("canonical") or "").strip()
    findings: list[Finding] = []

    if not title:
        findings.append(
            ctx.finding(
                check="seo",
                title="Page has no title",
                severity=Severity.MAJOR,
                category=Category.USABILITY,
                expected="Every page should ship a unique, descriptive <title>.",
                actual="<title> is missing or empty.",
                fix="Add a title of 15-65 characters naming the page and the site.",
                evidence={"title": ""},
            )
        )
    else:
        if len(title) < TITLE_MIN:
            findings.append(
                ctx.finding(
                    check="seo",
                    title=f"Title is very short ({len(title)} chars)",
                    severity=Severity.COSMETIC,
                    category=Category.USABILITY,
                    expected=f"A title of {TITLE_MIN}-{TITLE_MAX} characters.",
                    actual=f"“{title}”",
                    fix="Extend the title so it describes the page uniquely.",
                    evidence={"title": title},
                )
            )
        if len(title) > TITLE_MAX:
            findings.append(
                ctx.finding(
                    check="seo",
                    title=f"Title is truncated in search results ({len(title)} chars)",
                    severity=Severity.MINOR,
                    category=Category.USABILITY,
                    expected=f"A title of at most {TITLE_MAX} characters.",
                    actual=f"“{title[:90]}…”",
                    fix="Front-load the important words and cut the title length.",
                    evidence={"title": title},
                )
            )

    if not description:
        findings.append(
            ctx.finding(
                check="seo",
                title="Missing meta description",
                severity=Severity.MINOR,
                category=Category.USABILITY,
                expected="A meta description of 50-165 characters summarising the page.",
                actual='<meta name="description"> is absent or empty.',
                fix="Add a unique description; search engines use it as the result snippet.",
                evidence={"description": ""},
            )
        )
    elif not (DESC_MIN <= len(description) <= DESC_MAX):
        findings.append(
            ctx.finding(
                check="seo",
                title=f"Meta description length problem ({len(description)} chars)",
                severity=Severity.COSMETIC,
                category=Category.USABILITY,
                expected=f"A description of {DESC_MIN}-{DESC_MAX} characters.",
                actual=description[:180],
                fix="Rewrite to fit the recommended snippet length.",
                evidence={"description": description},
            )
        )

    if not canonical:
        findings.append(
            ctx.finding(
                check="seo",
                title="Missing canonical tag",
                severity=Severity.MINOR,
                category=Category.USABILITY,
                expected='<link rel="canonical"> pointing at the preferred URL.',
                actual="No canonical declared, so duplicate URLs compete with each other.",
                fix=f"Add <link rel=\"canonical\" href=\"{ctx.url}\"> to the page head.",
                evidence={"url": ctx.url},
            )
        )
    else:
        if not canonical.startswith(("http://", "https://", "/")):
            findings.append(
                ctx.finding(
                    check="seo",
                    title="Canonical href is not a usable URL",
                    severity=Severity.MINOR,
                    category=Category.BUG,
                    expected="An absolute or root-relative canonical URL.",
                    actual=f'canonical="{canonical}"',
                    fix="Use the full absolute URL of the canonical page.",
                    evidence={"canonical": canonical},
                )
            )
        count = _canonical_count(ctx.snapshot.html)
        if count > 1:
            findings.append(
                ctx.finding(
                    check="seo",
                    title=f"{count} canonical tags on one page",
                    severity=Severity.MAJOR,
                    category=Category.BUG,
                    expected="Exactly one canonical link per page.",
                    actual=f"Found {count} <link rel=\"canonical\"> declarations.",
                    fix="Remove the duplicate so the intended canonical is unambiguous.",
                    evidence={"count": count},
                )
            )

    h1s = [h for h in dom.get("headings", []) if h.get("level") == 1 and h.get("shown")]
    if not h1s:
        findings.append(
            ctx.finding(
                check="seo",
                title="No visible H1 heading",
                severity=Severity.MINOR,
                category=Category.USABILITY,
                expected="One H1 describing the main topic of the page.",
                actual="The page renders no H1 element.",
                fix="Promote the main page heading to <h1>.",
                evidence={"headings": [h.get("text") for h in dom.get("headings", [])][:6]},
            )
        )
    elif len(h1s) > 1:
        findings.append(
            ctx.finding(
                check="seo",
                title=f"{len(h1s)} competing H1 headings",
                severity=Severity.COSMETIC,
                category=Category.USABILITY,
                expected="A single H1 per page.",
                actual="; ".join(h.get("text", "") for h in h1s[:4]),
                fix="Keep one H1 and demote the others to H2.",
                elements=[h.get("path", "") for h in h1s[:4]],
                annotations=ctx.boxes(h1s[:4]),
            )
        )

    if not metas.get("viewport"):
        findings.append(
            ctx.finding(
                check="seo",
                title="Missing viewport meta tag",
                severity=Severity.MAJOR,
                category=Category.USABILITY,
                expected='<meta name="viewport" content="width=device-width, initial-scale=1">',
                actual="No viewport declared, so mobile browsers fake a desktop width.",
                fix="Add the viewport meta tag to the page head.",
                evidence={"metas": metas},
            )
        )
    return findings


@register_check("seo", level="scan")
def check_seo_scan(ctx: CheckContext) -> list[Finding]:
    """Duplicate titles and descriptions across the crawled pages."""
    by_title: dict[str, list[str]] = defaultdict(list)
    by_desc: dict[str, list[str]] = defaultdict(list)
    for snap in ctx.siblings:
        title = (snap.dom.get("title") or "").strip()
        desc = ((snap.dom.get("metas") or {}).get("description") or "").strip()
        if title:
            by_title[title.lower()].append(snap.url)
        if desc:
            by_desc[desc.lower()].append(snap.url)

    findings: list[Finding] = []
    for title, urls in sorted(by_title.items()):
        unique = sorted({normalize_url(u) for u in urls})
        if len(unique) > 1:
            first = unique[0]
            findings.append(
                ctx.finding_for_page(
                    page_url=first,
                    check="seo",
                    title=f"Duplicate title on {len(unique)} pages: “{title[:60]}”",
                    severity=Severity.MINOR,
                    category=Category.USABILITY,
                    expected="Each page should publish a unique title.",
                    actual=f"“{title}” is used by: {', '.join(unique[:8])}",
                    fix="Give every page a title that reflects its own content.",
                    occurrences=unique,
                    evidence={"urls": unique, "title": title},
                )
            )
    for desc, urls in sorted(by_desc.items()):
        unique = sorted({normalize_url(u) for u in urls})
        if len(unique) > 1:
            findings.append(
                ctx.finding_for_page(
                    page_url=unique[0],
                    check="seo",
                    title=f"Duplicate meta description on {len(unique)} pages",
                    severity=Severity.COSMETIC,
                    category=Category.USABILITY,
                    expected="Each page should describe itself uniquely.",
                    actual=f"“{desc[:80]}” repeats across: {', '.join(unique[:8])}",
                    fix="Write a per-page description instead of reusing a template.",
                    occurrences=unique,
                    evidence={"urls": unique},
                )
            )
    return findings


def _canonical_count(html: str) -> int:
    lowered = html.lower()
    return lowered.count('rel="canonical"') + lowered.count("rel='canonical'")
