"""Check 2 - JavaScript errors, failed network requests and mixed content."""

from __future__ import annotations

import re

from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Category, Finding, Severity

#: Console noise that is not the site's fault and should not be filed.
IGNORE_PATTERNS = (
    re.compile(r"favicon", re.I),
    re.compile(r"net::ERR_ABORTED.*DevTools", re.I),
    re.compile(r"ResizeObserver loop", re.I),
    re.compile(r"Extensions is not defined", re.I),
)

CRITICAL_CONSOLE = re.compile(
    r"uncaught|referenceerror|typeerror|syntaxerror|cannot read propert"
    r"|is not a function|undefined is not|failed to fetch dynamically",
    re.I,
)

_ASSET_RE = re.compile(r"\.(js|mjs|css|json)(\?|$)", re.I)

#: How the browser layer records a navigation the browser gave up on.
NAVIGATION_FAILURE = re.compile(r"^navigation error:", re.I)


def _ignored(message: str) -> bool:
    return any(pattern.search(message) for pattern in IGNORE_PATTERNS)


def _classify_failed_request(entry: str) -> tuple[Severity, Category, str]:
    """Weight a failed subresource by how much it can break the page."""
    if _ASSET_RE.search(entry):
        return Severity.MAJOR, Category.BUG, "script or stylesheet"
    if re.search(r"\.(png|jpe?g|gif|webp|avif|svg)(\?|$)", entry, re.I):
        return Severity.MINOR, Category.BUG, "image"
    if re.search(r"\.(woff2?|ttf|otf)(\?|$)", entry, re.I):
        return Severity.MINOR, Category.USABILITY, "font"
    return Severity.MINOR, Category.BUG, "resource"


@register_check("console")
def check_console(ctx: CheckContext) -> list[Finding]:
    """Turn captured browser events into findings."""
    snap = ctx.snapshot
    findings: list[Finding] = []

    for message in snap.page_errors:
        if _ignored(message):
            continue
        if NAVIGATION_FAILURE.search(message):
            title = f"Page did not load: {_first_token(message.split('navigation error:', 1)[1])}"
            severity = Severity.MAJOR
            expected = "The page should load without the browser giving up on it."
            fix = ("Fix the URL or the redirect chain it answers with - the browser could not "
                   "finish the navigation.")
            steps = ["Reload the URL directly and follow it in the network panel."]
            kind = "navigation"
        else:
            title = f"Uncaught script error: {_first_token(message)}"
            severity = Severity.CRITICAL if CRITICAL_CONSOLE.search(message) else Severity.MAJOR
            expected = "The page should run without uncaught JavaScript exceptions."
            fix = "Guard the failing code path and handle the error so the feature keeps working."
            steps = ["Open DevTools console and reproduce the exception."]
            kind = "pageerror"
        findings.append(
            ctx.finding(
                check="console",
                title=title,
                severity=severity,
                category=Category.BUG,
                expected=expected,
                actual=message,
                fix=fix,
                extra_steps=steps,
                evidence={"error": message, "type": kind},
            )
        )

    for message in snap.console_errors:
        if _ignored(message):
            continue
        findings.append(
            ctx.finding(
                check="console",
                title=f"Console error: {_first_token(message)}",
                severity=Severity.MAJOR if CRITICAL_CONSOLE.search(message) else Severity.MINOR,
                category=Category.BUG,
                expected="The console should be free of errors on a healthy page.",
                actual=message,
                fix="Resolve the reported error, or remove the code that logs it.",
                extra_steps=["Open DevTools console on this page."],
                evidence={"error": message, "type": "console"},
            )
        )

    seen_kinds: dict[str, list[str]] = {}
    urls_by_kind: dict[str, str] = {}
    for entry in snap.failed_requests:
        if _ignored(entry):
            continue
        url = entry.split(" (", 1)[0]
        if _ASSET_RE.search(url):
            key = "asset"
        elif re.search(r"\.(png|jpe?g|gif|webp|avif|svg|ico)(\?|$)", url, re.I):
            key = "image"
        else:
            key = "other"
        seen_kinds.setdefault(key, []).append(entry)
        urls_by_kind.setdefault(key, url)

    for key, entries in seen_kinds.items():
        severity, category, label = _classify_failed_request(urls_by_kind[key])
        sample = entries[:5]
        findings.append(
            ctx.finding(
                check="console",
                title=(
                    f"{len(entries)} failed request{'s' if len(entries) > 1 else ''} "
                    f"({label}): {_first_token(sample[0])}"
                ),
                severity=severity,
                category=category,
                expected="Every resource the page requests should load successfully.",
                actual="; ".join(sample),
                fix="Restore the missing file or update the URL it is requested from.",
                extra_steps=["Open DevTools network panel and filter for failed requests."],
                evidence={"count": len(entries), "sample": sample},
            )
        )

    for entry in snap.mixed_content:
        findings.append(
            ctx.finding(
                check="console",
                title=f"Mixed content: insecure resource on a secure page",
                severity=Severity.MAJOR,
                category=Category.BUG,
                expected="On an https page every subresource must also be loaded over https.",
                actual=entry,
                fix="Serve the asset over https, or use a protocol-relative/https URL.",
                evidence={"resource": entry},
            )
        )
    return findings


def _first_token(message: str, limit: int = 60) -> str:
    cleaned = re.sub(r"\s+", " ", message).strip()
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")
