"""Check 1 - broken links, redirect chains/loops and links that misreport their target.

Internal (in-scope) links are probed with a real request; external links are probed
with ``HEAD`` only, as required for polite mode.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse, urljoin

import httpx

from bughunter import DISPLAY_NAME
from bughunter.browser import Throttle
from bughunter.checks.base import CheckContext, register_check
from bughunter.crawler import is_skippable, normalize_url
from bughunter.models import Category, Finding, Severity
from bughunter.progress import get_logger

#: Redirect chains longer than this are reported as a maintenance problem.
REDIRECT_CHAIN_WARN = 3
#: A link label naming a domain that differs from the destination host.
DOMAIN_IN_TEXT = re.compile(r"(?:https?://)?([a-z0-9][a-z0-9-]*(?:\.[a-z]{2,}){1,2})\b", re.I)

PROBE_KEY = "link_probe"

#: Answers that mean "this server will not answer HEAD", not "this link is dead".
HEAD_METHOD_REFUSED = frozenset({400, 403, 405, 406, 411, 415, 501})


@dataclass
class ProbeResult:
    """Outcome of probing one link target."""

    url: str
    status: Optional[int] = None
    final_url: str = ""
    chain: list[tuple[int, str]] = field(default_factory=list)
    error: str = ""
    method: str = "GET"

    @property
    def broken(self) -> bool:
        if self.error:
            return True
        return self.status is not None and self.status >= 400

    @property
    def redirect_count(self) -> int:
        return len(self.chain)


class LinkProbe:
    """Rate-limited, cached link prober used across the whole scan."""

    def __init__(self, config: Any, robots: Any = None) -> None:
        self.config = config
        self.robots = robots
        self.throttle = Throttle(config.delay_seconds)
        self.log = get_logger()
        self._cache: dict[str, ProbeResult] = {}
        self._client = httpx.Client(
            timeout=config.external_link_timeout_s,
            follow_redirects=True,
            headers={"User-Agent": f"Mozilla/5.0 (compatible; {DISPLAY_NAME} QA scanner)"},
        )

    def close(self) -> None:
        self._client.close()

    def probe(self, url: str, *, external: bool) -> ProbeResult:
        cached = self._cache.get(url)
        if cached is not None:
            return cached
        result = self._request(url, "HEAD" if external else "GET")
        if external:
            result.method = "HEAD"
            if _head_was_refused(result):
                # The server would not answer HEAD; that says nothing about the link.
                result.error = ""
                result.status = None
                result.chain.append((0, "head-unsupported"))
        self._cache[url] = result
        return result

    def _request(self, url: str, method: str) -> ProbeResult:
        result = ProbeResult(url=url)
        if self.config.respect_robots_txt and self.robots and not self.robots.allowed(url):
            result.status = None
            result.error = "skipped: disallowed by robots.txt"
            return result
        self.throttle.wait()
        try:
            response = self._client.request(
                method, url, timeout=self.config.external_link_timeout_s
            )
            result.status = response.status_code
            result.final_url = str(response.url)
            result.chain = [(r.status_code, str(r.url)) for r in response.history]
            result.chain.append((response.status_code, str(response.url)))
        except httpx.TooManyRedirects:
            result.error = "redirect loop (too many redirects)"
        except httpx.TimeoutException:
            result.error = f"timed out after {self.config.external_link_timeout_s:.0f}s"
        except httpx.HTTPError as error:
            result.error = _short_error(error)
        except Exception as error:  # pragma: no cover - defensive
            result.error = _short_error(error)
        return result


def _short_error(error: Exception) -> str:
    text = str(error) or error.__class__.__name__
    first = text.strip().splitlines()[0]
    return first[:160]


def _head_was_refused(result: ProbeResult) -> bool:
    """Was this HEAD probe inconclusive for a reason other than the link being dead?

    Only a method refusal or a timeout counts. An unresolvable host, a refused
    connection or a redirect loop is a real defect and has to stay reported, which
    is why an earlier version that swallowed every error hid dead off-site links.
    """
    if result.status is not None:
        return result.status in HEAD_METHOD_REFUSED
    return result.error.startswith("timed out after")


def _domain_mentioned_in_text(link: dict[str, Any]) -> Optional[str]:
    """Extract a domain written inside the link text, if any."""
    haystack = f"{link.get('text', '')} {link.get('aria', '')} {link.get('title', '')}"
    for match in DOMAIN_IN_TEXT.finditer(haystack):
        candidate = match.group(1).lower()
        if "." in candidate and len(candidate) > 3:
            return candidate
    return None


def _resolve_attribute(page_url: str, link: dict[str, Any]) -> Optional[str]:
    attr = link.get("href_attr")
    if attr is None:
        return None
    return normalize_url(urljoin(page_url, str(attr)))


@register_check("links")
def check_links(ctx: CheckContext) -> list[Finding]:
    """Probe every anchor on the page and report the failures."""
    probe: Optional[LinkProbe] = ctx.shared.get(PROBE_KEY)
    if probe is None:
        return []
    findings: list[Finding] = []
    page_url = ctx.url
    in_scope = {d.lower() for d in ctx.config.effective_allowed_domains}
    inspected = 0

    for link in ctx.dom.get("links", []):
        attr = link.get("href_attr")
        resolved = link.get("href_prop") or ""
        if attr is None or str(attr).strip() == "" or is_skippable(str(attr)):
            continue
        if not resolved.startswith(("http://", "https://")):
            continue
        inspected += 1
        host = (urlparse(resolved).hostname or "").lower()
        external = not any(host == d or host.endswith(f".{d}") for d in in_scope)

        result = probe.probe(resolved, external=external)
        kind = "external" if external else "internal"
        selector = link.get("path", "a")
        label = (link.get("text") or link.get("aria") or resolved)[:90]

        if result.error and result.status is None:
            if "robots.txt" in result.error:
                continue
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"Unreachable {kind} link: {label}",
                    severity=Severity.MAJOR if not external else Severity.MINOR,
                    category=Category.BUG,
                    expected=f"The link resolves and returns a successful response.",
                    actual=f"{resolved} -> {result.error}",
                    fix="Point the link at a live URL, or remove it until the destination exists.",
                    elements=[selector],
                    annotations=ctx.boxes([link], 1),
                    evidence={"url": resolved, "kind": kind, "error": result.error},
                )
            )
            continue

        if result.status and result.status >= 400:
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"Broken {kind} link returns HTTP {result.status}: {label}",
                    severity=Severity.CRITICAL if result.status >= 500 else Severity.MAJOR,
                    category=Category.BUG,
                    expected="Links should lead to an existing page (HTTP 2xx).",
                    actual=f"{resolved} answered HTTP {result.status}.",
                    fix=(
                        "Update the href to the current destination, add a server-side "
                        "redirect from the old path, or drop the link."
                    ),
                    elements=[selector],
                    annotations=ctx.boxes([link], 1),
                    evidence={"url": resolved, "status": result.status, "kind": kind},
                )
            )
            continue

        if result.redirect_count >= REDIRECT_CHAIN_WARN:
            chain = " -> ".join(f"{s} {u}" for s, u in result.chain)
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"Long redirect chain ({result.redirect_count} hops): {label}",
                    severity=Severity.MINOR,
                    category=Category.PERFORMANCE,
                    expected="The link should point directly at its final destination.",
                    actual=chain[:500],
                    fix="Replace the href with the final URL to skip the redirect hops.",
                    elements=[selector],
                    annotations=ctx.boxes([link], 1),
                    evidence={"chain": result.chain},
                )
            )

        final_host = (urlparse(result.final_url or resolved).hostname or "").lower()
        if (
            not external
            and final_host
            and not any(final_host == d or final_host.endswith(f".{d}") for d in in_scope)
        ):
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"Internal link escapes to {final_host}: {label}",
                    severity=Severity.MINOR,
                    category=Category.USABILITY,
                    expected="A link labelled as site navigation should stay on the site.",
                    actual=f"{resolved} redirects off-site to {result.final_url}.",
                    fix="Link to the on-site page, or mark the off-site destination clearly.",
                    elements=[selector],
                    evidence={"final_url": result.final_url},
                )
            )

        mentioned = _domain_mentioned_in_text(link)
        if mentioned and host and not host.endswith(mentioned) and mentioned != host:
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"Link text says “{mentioned}” but opens “{host}”",
                    severity=Severity.MAJOR,
                    category=Category.BUG,
                    expected="The destination should match the domain named in the link text.",
                    actual=f"Text “{label}” opens {resolved}.",
                    fix="Correct the href, or restate the link text to match the destination.",
                    elements=[selector],
                    annotations=ctx.boxes([link], 1),
                    evidence={"mentioned": mentioned, "host": host, "url": resolved},
                )
            )

        target = (link.get("target") or "").lower()
        rel = (link.get("rel") or "").lower()
        if target == "_blank" and external and "noopener" not in rel:
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"External link opens in a new tab without rel=noopener: {label}",
                    severity=Severity.COSMETIC,
                    category=Category.USABILITY,
                    expected="target=\"_blank\" links should set rel=\"noopener\".",
                    actual=f"{selector} has target=\"{link.get('target')}\" rel=\"{rel}\".",
                    fix="Add rel=\"noopener noreferrer\" to the anchor.",
                    elements=[selector],
                    evidence={"url": resolved},
                )
            )

        resolved_attr = _resolve_attribute(page_url, link)
        if resolved_attr and normalize_url(resolved) != resolved_attr:
            findings.append(
                ctx.finding(
                    check="links",
                    title=f"Link opens somewhere other than its href: {label}",
                    severity=Severity.MAJOR,
                    category=Category.BUG,
                    expected="The browser destination should match the href attribute.",
                    actual=(
                        f"href=\"{attr}\" resolves to {resolved_attr}, but the element "
                        f"reports {resolved} (a script rewrites the destination)."
                    ),
                    fix="Remove the click handler or `onclick` redirect and keep one source of truth.",
                    elements=[selector],
                    annotations=ctx.boxes([link], 1),
                    evidence={"href_attr": attr, "resolved": resolved},
                )
            )

    if inspected == 0 and ctx.dom.get("links"):
        ctx.shared.setdefault("check_notes", []).append(
            f"{page_url}: anchors present but none were crawlable links"
        )
    return findings
