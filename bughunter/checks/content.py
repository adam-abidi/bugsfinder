"""Check 6 - content quality: typos, repeated words, placeholders, empty items.

Spelling detection is rule-based (curated misspelling table plus regional variant
pairs) rather than dictionary-backed, so it stays dependency-free and errs on the
side of reporting too little instead of drowning the reviewer in false positives.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable

from bughunter.checks.base import CheckContext, register_check
from bughunter.checks.wordlists import (
    ALLOWED_REPEATED_PAIRS,
    COMMON_MISSPELLINGS,
    NON_DESCRIPTIVE_LINK_TEXT,
    PLACEHOLDER_PATTERNS,
    SPELLING_VARIANTS,
)
from bughunter.models import Category, Finding, Severity

REPEATED_WORD = re.compile(r"\b([A-Za-zÀ-ÿ]{3,})\s+\1\b", re.I)
WORD_TOKEN = re.compile(r"[A-Za-zÀ-ÿ']{2,}")
MISSING_SPACE = re.compile(r"[a-z][.!?][A-Z]")
SNIPPET = 90


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _around(text: str, index: int, length: int) -> str:
    start = max(0, index - 25)
    end = min(len(text), index + length + 25)
    snippet = text[start:end]
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{snippet}{suffix}"[:SNIPPET + 10]


def _repeated_words(text: str) -> list[tuple[str, int]]:
    hits: list[tuple[str, int]] = []
    for match in REPEATED_WORD.finditer(text):
        word = match.group(1).lower()
        pair = f"{word} {word}"
        if pair in ALLOWED_REPEATED_PAIRS:
            continue
        hits.append((match.group(0), match.start()))
    return hits


def _misspellings(text: str) -> list[tuple[str, str, int]]:
    hits = []
    for match in WORD_TOKEN.finditer(text):
        token = match.group(0).strip("'")
        correction = COMMON_MISSPELLINGS.get(token.lower())
        if correction:
            hits.append((token, correction, match.start()))
    return hits


def _placeholders(text: str) -> list[str]:
    lowered = text.lower()
    return [pattern for pattern in PLACEHOLDER_PATTERNS if pattern in lowered]


def _variant_counts(tokens: Iterable[str]) -> dict[tuple[str, ...], dict[str, int]]:
    """Count, per concept, how many times each regional spelling occurs."""
    tally: dict[tuple[str, ...], dict[str, int]] = {}
    for token in tokens:
        for group in SPELLING_VARIANTS:
            if token in group:
                bucket = tally.setdefault(group, {variant: 0 for variant in group})
                bucket[token] += 1
    return tally


def _tokens(text: str) -> list[str]:
    return [m.group(0).lower() for m in WORD_TOKEN.finditer(text or "")]


@register_check("content")
def check_content(ctx: CheckContext) -> list[Finding]:
    """Page-scope content findings."""
    findings: list[Finding] = []
    blocks = [b for b in ctx.dom.get("text_blocks", []) if _clean(b.get("text", ""))]
    seen_repeats: set[str] = set()

    for block in blocks:
        text = _clean(block["text"])
        for phrase, index in _repeated_words(text)[:3]:
            key = phrase.lower()
            if key in seen_repeats:
                continue
            seen_repeats.add(key)
            findings.append(
                ctx.finding(
                    check="content",
                    title=f"Repeated word “{phrase.split()[0]}” in body text",
                    severity=Severity.MINOR,
                    category=Category.CONTENT,
                    expected="Words should appear once; a doubled word is a copy/paste error.",
                    actual=_around(text, index, len(phrase)),
                    fix=f"Delete one occurrence of “{phrase.split()[0]}”.",
                    elements=[block.get("path", "")],
                    annotations=[ctx.box(block, label="repeated word")],
                    evidence={"phrase": phrase},
                )
            )
        for token, correction, index in _misspellings(text)[:3]:
            findings.append(
                ctx.finding(
                    check="content",
                    title=f"Probable typo “{token}” → “{correction}”",
                    severity=Severity.MINOR,
                    category=Category.CONTENT,
                    expected=f"The word should read “{correction}”.",
                    actual=_around(text, index, len(token)),
                    fix=f"Replace “{token}” with “{correction}”.",
                    elements=[block.get("path", "")],
                    annotations=[ctx.box(block, label="typo")],
                    evidence={"found": token, "suggest": correction},
                )
            )

    for block in blocks:
        text = _clean(block["text"])
        if MISSING_SPACE.search(text):
            match = MISSING_SPACE.search(text)
            findings.append(
                ctx.finding(
                    check="content",
                    title="Missing space after sentence-ending punctuation",
                    severity=Severity.COSMETIC,
                    category=Category.CONTENT,
                    expected="Sentences should be separated by a space.",
                    actual=_around(text, match.start(), 12),
                    fix="Add the missing space after the full stop.",
                    elements=[block.get("path", "")],
                    annotations=[ctx.box(block, label="spacing")],
                )
            )
            break

    empty_items = []
    for list_box in ctx.dom.get("lists", []):
        if not list_box.get("shown", True):
            continue
        for item in list_box.get("items", []):
            if _clean(item.get("text", "")):
                continue
            inner = _clean(str(item.get("html", "")))
            if not inner or inner in {"<br>", "&nbsp;", "​"}:
                empty_items.append(item)
    if empty_items:
        findings.append(
            ctx.finding(
                check="content",
                title=f"{len(empty_items)} empty list item{'s' if len(empty_items) > 1 else ''}",
                severity=Severity.MINOR,
                category=Category.CONTENT,
                expected="Lists should contain only items with content.",
                actual="; ".join(
                    f"{item.get('path', 'li')} renders as an empty bullet"
                    for item in empty_items[:6]
                ),
                fix="Remove the empty <li>/<dd> entries or fill them in.",
                elements=[item.get("path", "") for item in empty_items[:8]],
                annotations=ctx.boxes(empty_items, 8, label="empty item"),
                evidence={"count": len(empty_items)},
            )
        )

    body_text = _clean(ctx.dom.get("body_text", ""))
    placeholders = set(_placeholders(body_text))
    title = _clean(ctx.dom.get("title", ""))
    description = _clean((ctx.dom.get("metas") or {}).get("description", ""))
    placeholders.update(_placeholders(f"{title} {description}"))
    for pattern in sorted(placeholders):
        findings.append(
            ctx.finding(
                check="content",
                title=f"Placeholder text left published: “{pattern}”",
                severity=Severity.MAJOR,
                category=Category.CONTENT,
                expected="No template or filler copy should be visible to visitors.",
                actual=_around(body_text or title or description, (body_text or "").lower().find(pattern), len(pattern))
                if pattern in (body_text or "").lower()
                else f"Found “{pattern}” in page copy or metadata.",
                fix="Replace the placeholder with the real copy, or hide the unfinished block.",
                annotations=ctx.boxes(
                    [b for b in blocks if pattern in b.get("text", "").lower()][:3], 3,
                    label="placeholder",
                ),
                evidence={"pattern": pattern},
            )
        )

    vague = [
        link
        for link in ctx.dom.get("links", [])
        if link.get("shown")
        and _clean(link.get("text", "")).lower() in NON_DESCRIPTIVE_LINK_TEXT
    ]
    if vague:
        findings.append(
            ctx.finding(
                check="content",
                title=f"{len(vague)} link{'s' if len(vague) > 1 else ''} with non-descriptive text",
                severity=Severity.COSMETIC,
                category=Category.USABILITY,
                expected="Link text should describe the destination.",
                actual="; ".join(
                    f"“{_clean(link.get('text', ''))}” -> {link.get('href_prop', '')[:50]}"
                    for link in vague[:6]
                ),
                fix="Rewrite the anchor text (and add aria-label where space is tight).",
                elements=[link.get("path", "") for link in vague[:6]],
                annotations=ctx.boxes(vague, 6, label="vague link text"),
                evidence={"count": len(vague)},
            )
        )
    return findings


@register_check("content", level="scan")
def check_content_scan(ctx: CheckContext) -> list[Finding]:
    """Site-scope: the same words spelled both American and British across pages."""
    per_page: dict[str, dict[tuple[str, ...], dict[str, int]]] = {}
    site_totals: dict[tuple[str, ...], dict[str, int]] = {}
    for snap in ctx.siblings:
        counts = _variant_counts(_tokens(snap.dom.get("body_text", "")))
        per_page[snap.url] = counts
        for group, bucket in counts.items():
            total = site_totals.setdefault(group, {variant: 0 for variant in bucket})
            for variant, value in bucket.items():
                total[variant] += value

    findings: list[Finding] = []
    for group, totals in sorted(site_totals.items()):
        used = [(variant, count) for variant, count in totals.items() if count]
        if len(used) < 2:
            continue
        used.sort(key=lambda item: -item[1])
        majority = used[0][0]
        pages = sorted(
            url
            for url, counts in per_page.items()
            if any(count for count in counts.get(group, {}).values())
        )
        listing = ", ".join(f"“{variant}” x{count}" for variant, count in used)
        findings.append(
            ctx.finding_for_page(
                page_url=pages[0],
                check="content",
                title=f"Mixed spelling variants: {' vs '.join(variant for variant, _ in used)}",
                severity=Severity.MINOR,
                category=Category.CONTENT,
                expected="One regional spelling convention should be used consistently.",
                actual=f"{listing} across {len(pages)} page(s): {', '.join(pages[:6])}",
                fix=f"Standardise on “{majority}” and update the other spelling.",
                occurrences=pages,
                evidence={"counts": dict(used), "pages": pages},
            )
        )
    return findings
