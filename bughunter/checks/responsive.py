"""Check 10 - responsive behaviour across the selected device profiles.

This runs once per scan and compares the snapshots captured for the same URL on
different devices, so it can single out layouts that only break at a breakpoint.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from bughunter.checks.base import CheckContext, register_check
from bughunter.crawler import normalize_url
from bughunter.models import Annotation, Category, Finding, Severity

TOLERANCE_PX = 3
DEVICE_ORDER = ("desktop", "laptop", "tablet", "mobile")
NAV_TEXTS = ("home", "about", "services", "pricing", "contact", "blog", "product")


def by_url_device(snapshots: list[Any]) -> dict[str, dict[str, Any]]:
    """Index snapshots as ``{url: {device: snapshot}}``, first capture wins."""
    index: dict[str, dict[str, Any]] = defaultdict(dict)
    for snap in snapshots:
        key = normalize_url(snap.url)
        devices = index[key]
        if snap.browser != snapshots[0].browser:
            continue
        if snap.device not in devices:
            devices[snap.device] = snap
    return index


def _overflows(snap: Any) -> tuple[bool, float]:
    counters = (snap.dom.get("counters") or {}) if snap else {}
    doc_w = float(counters.get("doc_scroll_w", 0))
    client_w = float(counters.get("doc_client_w", 0))
    if not doc_w or not client_w:
        return False, 0.0
    return doc_w > client_w + TOLERANCE_PX, doc_w - client_w


def _clipped_blocks(snap: Any) -> list[dict[str, Any]]:
    return [
        block
        for block in (snap.dom.get("text_blocks", []) if snap else [])
        if block.get("shown")
        and block.get("scroll_w", 0) > block.get("client_w", 0) + TOLERANCE_PX
        and block.get("overflow_hidden")
    ]


def _hidden_links(snap: Any) -> list[dict[str, Any]]:
    return [
        link
        for link in (snap.dom.get("links", []) if snap else [])
        if not link.get("shown", True)
        and (link.get("text") or "")
        and (link.get("href_attr") or "").strip() not in ("", "#")
    ]


def _annotations(elements: list[dict[str, Any]], limit: int = 5, label: str = "") -> list[Annotation]:
    boxes: list[Annotation] = []
    for element in elements[:limit]:
        box = element.get("box") or {}
        if not box:
            continue
        boxes.append(
            Annotation(
                float(box.get("x", 0)),
                float(box.get("y", 0)),
                float(box.get("w", 0)),
                float(box.get("h", 0)),
                label or element.get("path", ""),
            )
        )
    return boxes


@register_check("responsive", level="scan")
def check_responsive(ctx: CheckContext) -> list[Finding]:
    """Flag breakpoints where the layout stops working on the smaller profiles."""
    findings: list[Finding] = []
    index = by_url_device(ctx.siblings)

    for url, devices in sorted(index.items()):
        if len(devices) < 2:
            continue
        widest = max(devices, key=lambda d: ctx.config.device_profile(d)["width"])
        reference = devices[widest]
        reference_overflows, _ = _overflows(reference)

        for device, snap in sorted(devices.items(), key=lambda item: DEVICE_ORDER.index(item[0])):
            if device == widest:
                continue
            width = ctx.config.device_profile(device)["width"]
            counters = (snap.dom.get("counters") or {})
            client_w = float(counters.get("doc_client_w", 0) or 0)
            if client_w > width * 1.5:
                findings.append(
                    ctx.finding_for_page(
                        page_url=url,
                        check="responsive",
                        title=f"Page fakes a {client_w:.0f}px viewport on {device}",
                        severity=Severity.MAJOR,
                        category=Category.USABILITY,
                        expected=f"The layout should use the real {width}px screen width.",
                        actual=f"The browser renders the page {client_w:.0f}px wide and scales it "
                        "down, so text is tiny and media queries never fire.",
                        fix="Add <meta name=\"viewport\" content=\"width=device-width, "
                        "initial-scale=1\"> to the page head.",
                        evidence={"device": device, "client_w": client_w, "profile_width": width},
                        device=device,
                    )
                )
                continue
            overflows, amount = _overflows(snap)
            if overflows and reference_overflows:
                # broken on every screen is a page-wide defect, not a breakpoint bug;
                # the layout check already files it per device.
                continue
            if overflows:
                offenders = [
                    element
                    for group in ("text_blocks", "controls", "images")
                    for element in (snap.dom.get(group, []) or [])
                    if element.get("shown")
                    and float((element.get("box") or {}).get("w", 0)) > 24
                    and float((element.get("box") or {}).get("x", 0))
                    + float((element.get("box") or {}).get("w", 0))
                    > width + TOLERANCE_PX
                ]
                findings.append(
                    ctx.finding_for_page(
                        page_url=url,
                        check="responsive",
                        title=f"Layout breaks at {width}px on {url.rsplit('/', 1)[-1] or 'page'}",
                        severity=Severity.MAJOR,
                        category=Category.USABILITY,
                        expected=f"The page that fits {widest} should also fit {width}px "
                        "without sideways scrolling.",
                        actual=f"{device} overflows by {amount:.0f}px while {widest} does not.",
                        fix="Add a media query for this range: let the wide block shrink "
                        "(max-width:100%, flex-wrap) or stack the columns.",
                        elements=[e.get("path", "") for e in offenders[:5]],
                        annotations=_annotations(offenders, 5, label="breaks here"),
                        evidence={
                            "device": device,
                            "widest": widest,
                            "overflow_px": round(amount, 1),
                            "counters": snap.dom.get("counters"),
                        },
                        device=device,
                    )
                )

            clipped_small = _clipped_blocks(snap)
            clipped_big = _clipped_blocks(reference)
            if len(clipped_small) > len(clipped_big):
                extra = clipped_small[:4]
                findings.append(
                    ctx.finding_for_page(
                        page_url=url,
                        check="responsive",
                        title=f"Content truncated only on {device}",
                        severity=Severity.MINOR,
                        category=Category.USABILITY,
                        expected="Text fully readable on desktop should stay readable on smaller screens.",
                        actual=f"{len(clipped_small)} clipped text block(s) on {device} vs "
                        f"{len(clipped_big)} on {widest}.",
                        fix="Let the block wrap or grow at this breakpoint instead of clipping.",
                        elements=[b.get("path", "") for b in extra],
                        annotations=_annotations(extra, 4, label="clipped on mobile"),
                        device=device,
                    )
                )

        hidden_small = {
            device: _hidden_links(snap)
            for device, snap in devices.items()
            if device in ("mobile", "tablet")
        }
        for device, hidden in hidden_small.items():
            if not hidden:
                continue
            nav_hidden = [link for link in hidden if _is_nav(link)]
            if len(nav_hidden) < 2:
                continue
            toggle = _has_menu_toggle(devices[device])
            if toggle:
                continue
            findings.append(
                ctx.finding_for_page(
                    page_url=url,
                    check="responsive",
                    title=f"{len(nav_hidden)} navigation links unreachable on {device}",
                    severity=Severity.CRITICAL,
                    category=Category.USABILITY,
                    expected="Mobile visitors need a menu control to reach the main sections.",
                    actual="These links exist in the DOM but are not rendered and there is no "
                    f"menu button: {', '.join(l.get('text', '')[:20] for l in nav_hidden[:6])}",
                    fix="Expose a hamburger/menu button, or render the navigation as a "
                    "stacked list on small screens.",
                    elements=[l.get("path", "") for l in nav_hidden[:5]],
                    evidence={"device": device, "links": [l.get("text") for l in nav_hidden[:8]]},
                    device=device,
                )
            )
    return findings


def _is_nav(link: dict[str, Any]) -> bool:
    haystack = f"{link.get('text', '')} {link.get('cls', '')} {link.get('path', '')}".lower()
    return any(word in haystack for word in NAV_TEXTS) or "nav" in haystack


def _has_menu_toggle(snap: Any) -> bool:
    for control in snap.dom.get("controls", []) or []:
        if not control.get("shown"):
            continue
        haystack = (
            f"{control.get('cls', '')} {control.get('aria', '')} {control.get('text', '')} "
            f"{control.get('id', '')}"
        ).lower()
        if any(token in haystack for token in ("menu", "burger", "hamburger", "navigation")):
            return True
        if control.get("aria") and "menu" in str(control.get("aria")).lower():
            return True
    return False
