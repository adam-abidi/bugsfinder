"""Check 4 - images: alt text, failed loads, zero-size rendering and oversized files."""

from __future__ import annotations

from typing import Any

from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Category, Finding, Severity
from bughunter.progress import fmt_bytes

#: An image wider than 2.5x its rendered box is being delivered too large.
DOWNSCALE_FACTOR_WARN = 2.5


def _sizes_by_url(dom: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        r["name"]: r
        for r in dom.get("resources", [])
        if r.get("name") and r.get("transfer", 0) + r.get("decoded", 0) > 0
    }


def _is_decorative(image: dict[str, Any]) -> bool:
    return image.get("role") == "presentation" or image.get("alt") == ""


@register_check("images")
def check_images(ctx: CheckContext) -> list[Finding]:
    """Report image problems, grouped per page so one report stays readable."""
    images = [img for img in ctx.dom.get("images", []) if img.get("shown")]
    if not images:
        return []
    sizes = _sizes_by_url(ctx.dom)
    findings: list[Finding] = []

    missing_alt = [
        img
        for img in images
        if not img.get("alt_present")
        and not (img.get("in_link") and (img.get("aria") or img.get("title")))
    ]
    if missing_alt:
        findings.append(
            ctx.finding(
                check="images",
                title=f"{len(missing_alt)} image{'s' if len(missing_alt) > 1 else ''} without "
                "alt text",
                severity=Severity.MAJOR,
                category=Category.ACCESSIBILITY,
                expected="Every meaningful image needs an alt attribute describing it.",
                actual="; ".join(
                    f"{img.get('path', 'img')} -> {img.get('current', '')[:60]}"
                    for img in missing_alt[:6]
                ),
                fix="Add descriptive alt text, or alt=\"\" plus role=\"presentation\" for "
                "purely decorative images.",
                elements=[img.get("path", "") for img in missing_alt[:8]],
                annotations=ctx.boxes(missing_alt, 8, label="no alt"),
                evidence={"count": len(missing_alt)},
            )
        )

    broken = [
        img
        for img in images
        if img.get("src_attr")
        and img.get("complete")
        and int(img.get("natural_w") or 0) == 0
    ]
    if broken:
        findings.append(
            ctx.finding(
                check="images",
                title=f"{len(broken)} image{'s' if len(broken) > 1 else ''} failed to load",
                severity=Severity.MAJOR,
                category=Category.BUG,
                expected="All images referenced by the page should render.",
                actual="; ".join(
                    f"{img.get('path', 'img')} -> {(img.get('current') or img.get('src_attr'))[:70]} "
                    "(0x0 natural size)"
                    for img in broken[:6]
                ),
                fix="Restore the missing file or correct the src/srcset path.",
                elements=[img.get("path", "") for img in broken[:8]],
                annotations=ctx.boxes(broken, 8, label="broken image"),
                evidence={"count": len(broken)},
            )
        )

    zero_box = [
        img
        for img in images
        if int(img.get("natural_w") or 0) > 0
        and float(img.get("box", {}).get("w", 0)) <= 1
        and float(img.get("box", {}).get("h", 0)) <= 1
    ]
    if zero_box:
        findings.append(
            ctx.finding(
                check="images",
                title=f"{len(zero_box)} image{'s' if len(zero_box) > 1 else ''} rendered at zero size",
                severity=Severity.MINOR,
                category=Category.BUG,
                expected="An image in the flow should occupy visible space.",
                actual="; ".join(
                    f"{img.get('path', 'img')} is {img['box'].get('w')}x{img['box'].get('h')}px "
                    f"though the file is {img.get('natural_w')}x{img.get('natural_h')}px"
                    for img in zero_box[:6]
                ),
                fix="Remove the collapsing width/height rule, or drop the unused image.",
                elements=[img.get("path", "") for img in zero_box[:6]],
                annotations=ctx.boxes(zero_box, 6, label="0x0 box"),
            )
        )

    oversized = []
    for img in images:
        resource = sizes.get(img.get("current", ""))
        weight = int((resource or {}).get("decoded") or (resource or {}).get("transfer") or 0)
        natural_w = int(img.get("natural_w") or 0)
        rendered_w = float(img.get("box", {}).get("w", 0))
        reason = ""
        if weight > ctx.config.image_max_bytes:
            reason = f"{fmt_bytes(weight)} file"
        elif (
            natural_w
            and rendered_w
            and natural_w / rendered_w >= DOWNSCALE_FACTOR_WARN
            and natural_w > 1200
        ):
            reason = f"delivered at {natural_w}px for a {rendered_w:.0f}px slot"
        if reason:
            oversized.append((img, reason, weight))

    for img, reason, weight in oversized[:6]:
        findings.append(
            ctx.finding(
                check="images",
                title=f"Oversized image: {_name(img)} ({reason})",
                severity=Severity.MAJOR if weight > 1_000_000 else Severity.MINOR,
                category=Category.PERFORMANCE,
                expected=f"Images should be no larger than {fmt_bytes(ctx.config.image_max_bytes)} "
                "and sized for where they are displayed.",
                actual=f"{img.get('current', '')[:90]} - {reason}",
                fix="Export a correctly sized variant (and srcset entries) or use a modern "
                "format such as WebP/AVIF.",
                # Keyed on the file, not the DOM node: the same heavy asset on several
                # pages is one defect the reviewer only has to fix once.
                elements=[_name(img)],
                annotations=[ctx.box(img, label=reason)],
                evidence={"bytes": weight, "natural_w": img.get("natural_w")},
            )
        )

    no_dimensions = [
        img
        for img in images
        if not img.get("natural_w")
        and int(img.get("box", {}).get("w", 0)) > 0
        and not img.get("style", {}).get("width")
    ]
    if len(no_dimensions) >= 3:
        findings.append(
            ctx.finding(
                check="images",
                title=f"{len(no_dimensions)} images without intrinsic width/height",
                severity=Severity.COSMETIC,
                category=Category.USABILITY,
                expected="Images should declare width/height (or aspect-ratio) to reserve space.",
                actual="The browser reflows the layout as each image decodes.",
                fix="Add width and height attributes so the layout stays stable while loading.",
                elements=[img.get("path", "") for img in no_dimensions[:6]],
            )
        )
    return findings


def _name(image: dict[str, Any]) -> str:
    src = image.get("current") or image.get("src_attr") or "image"
    tail = src.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return tail[:48] or "image"
