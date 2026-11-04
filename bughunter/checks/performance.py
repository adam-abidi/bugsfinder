"""Check 8 - load time, Largest Contentful Paint, page weight and request count."""

from __future__ import annotations

import re
from typing import Any

from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Category, Finding, Severity
from bughunter.progress import fmt_bytes

HEAVY_RESOURCE_BYTES = 1_000_000
SLOW_RESOURCE_MS = 3_000
REQUEST_COUNT_WARN = 90


IMAGE_EXT = re.compile(r"\.(png|jpe?g|webp|gif|avif|svg)(\?|$)", re.I)


def _basename(url: str) -> str:
    tail = re.split(r"[?#]", url)[0].rstrip("/")
    return tail.rsplit("/", 1)[-1] or url[:60]


def _resource_map(dom: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["name"]: r for r in dom.get("resources", []) if r.get("name")}


@register_check("performance")
def check_performance(ctx: CheckContext) -> list[Finding]:
    """Compare measured timings and weight against the configured budgets."""
    snap = ctx.snapshot
    findings: list[Finding] = []
    seconds = snap.load_ms / 1000.0
    budget_s = ctx.config.load_time_warn_s

    if seconds > budget_s:
        findings.append(
            ctx.finding(
                check="performance",
                title=f"Slow page load: {seconds:.2f}s (budget {budget_s:.1f}s)",
                severity=Severity.MAJOR if seconds > budget_s * 2 else Severity.MINOR,
                category=Category.PERFORMANCE,
                expected=f"The page should become usable within {budget_s:.1f} seconds.",
                actual=f"Load event completed after {seconds:.2f}s on {ctx.device}/{ctx.browser}.",
                fix="Enable compression, cache static assets, defer non-critical scripts and "
                "trim the render-blocking chain.",
                extra_steps=["Reload with the network panel throttled to confirm the timing."],
                evidence={"load_ms": round(snap.load_ms, 1), "budget_ms": budget_s * 1000},
            )
        )

    if snap.lcp_ms and snap.lcp_ms > ctx.config.lcp_warn_ms:
        findings.append(
            ctx.finding(
                check="performance",
                title=f"Largest Contentful Paint {snap.lcp_ms / 1000:.1f}s",
                severity=Severity.MAJOR if snap.lcp_ms > ctx.config.lcp_warn_ms * 2 else Severity.MINOR,
                category=Category.PERFORMANCE,
                expected=f"LCP should stay under {ctx.config.lcp_warn_ms / 1000:.1f}s.",
                actual=f"Measured LCP was {snap.lcp_ms:.0f}ms.",
                fix="Preload the hero image or main text block and serve it from a fast, "
                "cached origin.",
                evidence={"lcp_ms": snap.lcp_ms},
            )
        )

    weight_budget = ctx.config.page_weight_warn_mb * 1_000_000
    if snap.transferred_bytes > weight_budget:
        findings.append(
            ctx.finding(
                check="performance",
                title=f"Heavy page: {fmt_bytes(snap.transferred_bytes)} transferred",
                severity=Severity.MAJOR if snap.transferred_bytes > weight_budget * 2 else Severity.MINOR,
                category=Category.PERFORMANCE,
                expected=f"The page should weigh less than {ctx.config.page_weight_warn_mb:.1f} MB.",
                actual=fmt_bytes(snap.transferred_bytes),
                fix="Compress and resize media, split large bundles and lazy-load offscreen content.",
                evidence={"bytes": snap.transferred_bytes},
            )
        )

    if snap.requests > REQUEST_COUNT_WARN:
        findings.append(
            ctx.finding(
                check="performance",
                title=f"{snap.requests} requests to render the page",
                severity=Severity.MINOR,
                category=Category.PERFORMANCE,
                expected=f"A page should stay under roughly {REQUEST_COUNT_WARN} requests.",
                actual=f"{snap.requests} requests, {fmt_bytes(snap.transferred_bytes)} transferred.",
                fix="Bundle scripts and styles, sprite small icons and remove third-party tags "
                "that are no longer used.",
                evidence={"requests": snap.requests},
            )
        )

    resources = _resource_map(ctx.dom)
    slow = [
        r
        for r in resources.values()
        if r.get("duration", 0) > SLOW_RESOURCE_MS and r.get("transfer", 0) > 0
    ]
    for resource in sorted(slow, key=lambda r: -r["duration"])[:5]:
        findings.append(
            ctx.finding(
                check="performance",
                title=f"Slow resource: {resource['duration']}ms for {_basename(resource['name'])}",
                severity=Severity.MINOR,
                category=Category.PERFORMANCE,
                expected="Individual assets should respond in well under 3 seconds.",
                actual=f"{resource['name']} took {resource['duration']}ms "
                f"({fmt_bytes(resource['transfer'])}).",
                fix="Cache or move this asset closer to the user; check the origin for "
                "cold-start latency.",
                evidence={"resource": resource},
            )
        )

    heavy = [
        r
        for r in resources.values()
        if r.get("transfer", 0) > HEAVY_RESOURCE_BYTES
        # Image weight is owned by the images check, which also knows the rendered slot.
        and not IMAGE_EXT.search(r["name"])
    ]
    for resource in sorted(heavy, key=lambda r: -r["transfer"])[:5]:
        findings.append(
            ctx.finding(
                check="performance",
                title=f"Very large file: {_basename(resource['name'])} "
                f"({fmt_bytes(resource['transfer'])})",
                severity=Severity.MAJOR,
                category=Category.PERFORMANCE,
                expected="No single file should exceed 1 MB on a normal page.",
                actual=f"{resource['name']} is {fmt_bytes(resource['transfer'])}.",
                fix="Compress, split or serve a smaller variant of this file.",
                evidence={"resource": resource},
            )
        )
    return findings
