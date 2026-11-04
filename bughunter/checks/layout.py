"""Check 3 - visual and layout defects measured from the rendered page."""

from __future__ import annotations

from typing import Any

from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Category, Finding, Severity
from bughunter.models import Annotation

#: Ignore hairline differences caused by rounding or scrollbars.
OVERFLOW_TOLERANCE_PX = 3
MIN_INTERESTING_SIZE = 24
OVERLAP_RATIO = 0.55


def _viewport_width(dom: dict[str, Any]) -> float:
    counters = dom.get("counters") or {}
    return float(counters.get("viewport_w") or counters.get("inner_w") or 0)


def _horizontal_scroll_elements(dom: dict[str, Any], limit: int = 6) -> list[dict[str, Any]]:
    """Visible elements whose right edge sticks out past the viewport."""
    width = _viewport_width(dom)
    if not width:
        return []
    candidates: list[tuple[float, dict[str, Any]]] = []
    for group in ("text_blocks", "controls", "images"):
        for element in dom.get(group, []):
            box = element.get("box") or {}
            if not element.get("shown", True):
                continue
            right = float(box.get("x", 0)) + float(box.get("w", 0))
            overflow = right - width
            if overflow <= OVERFLOW_TOLERANCE_PX or float(box.get("w", 0)) < MIN_INTERESTING_SIZE:
                continue
            candidates.append((overflow, element))
    candidates.sort(key=lambda item: -item[0])
    return [element for _, element in candidates[:limit]]


def _rects(a: dict[str, Any]) -> tuple[float, float, float, float]:
    box = a.get("box") or {}
    x, y = float(box.get("x", 0)), float(box.get("y", 0))
    w, h = float(box.get("w", 0)), float(box.get("h", 0))
    return x, y, x + w, y + h


def _contains(outer: tuple[float, float, float, float], inner: tuple[float, float, float, float]) -> bool:
    return (
        inner[0] >= outer[0] - 1
        and inner[1] >= outer[1] - 1
        and inner[2] <= outer[2] + 1
        and inner[3] <= outer[3] + 1
    )


def _overlap(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return 0.0
    return width * height


def find_overlaps(elements: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any], float]]:
    """Return pairs of content boxes that sit on top of each other.

    Parent/child nesting is expected layout, so containment is skipped; only
    genuinely colliding siblings with real text area are reported.
    """
    boxes = [(_rects(e), e) for e in elements if (e.get("box") or {}).get("w", 0) > 8]
    boxes = [item for item in boxes if item[0][1] >= 0]
    boxes.sort(key=lambda item: item[0][1])
    collisions: list[tuple[dict[str, Any], dict[str, Any], float]] = []
    for index, (rect_a, element_a) in enumerate(boxes):
        for rect_b, element_b in boxes[index + 1 :]:
            if rect_b[1] > rect_a[3]:
                break
            area = _overlap(rect_a, rect_b)
            if area <= 0:
                continue
            area_a = (rect_a[2] - rect_a[0]) * (rect_a[3] - rect_a[1])
            area_b = (rect_b[2] - rect_b[0]) * (rect_b[3] - rect_b[1])
            smaller = min(area_a, area_b) or 1.0
            ratio = area / smaller
            if ratio < OVERLAP_RATIO:
                continue
            if _contains(rect_a, rect_b) or _contains(rect_b, rect_a):
                continue
            path_a, path_b = element_a.get("path", ""), element_b.get("path", "")
            if path_a.startswith(path_b) or path_b.startswith(path_a):
                continue
            collisions.append((element_a, element_b, ratio))
    return collisions


@register_check("layout")
def check_layout(ctx: CheckContext) -> list[Finding]:
    """Detect horizontal scrolling, clipped content, overlaps and broken sizing."""
    dom = ctx.dom
    counters = dom.get("counters") or {}
    findings: list[Finding] = []

    doc_w = float(counters.get("doc_scroll_w", 0))
    client_w = float(counters.get("doc_client_w", 0)) or _viewport_width(dom)
    if client_w and doc_w > client_w + OVERFLOW_TOLERANCE_PX:
        offenders = _horizontal_scroll_elements(dom)
        amount = doc_w - client_w
        findings.append(
            ctx.finding(
                check="layout",
                title=f"Horizontal scrolling on {ctx.device} ({amount:.0f}px overflow)",
                severity=Severity.MAJOR,
                category=Category.USABILITY,
                expected=f"The page should fit the {_viewport_width(dom):.0f}px viewport "
                "without sideways scrolling.",
                actual=f"Document width is {doc_w:.0f}px, content is cut off or requires "
                "horizontal panning.",
                fix="Find the element listed above, give it max-width:100% / overflow-wrap "
                "and stop fixed-width blocks from exceeding the viewport.",
                extra_steps=["Try to scroll the page sideways; content should not move past "
                "the right edge."],
                elements=[e.get("path", "") for e in offenders[:4]],
                annotations=ctx.boxes(offenders, 4, label="overflows viewport"),
                evidence={"doc_scroll_w": doc_w, "client_w": client_w},
            )
        )

    clipped = [
        block
        for block in dom.get("text_blocks", [])
        if block.get("shown")
        and block.get("scroll_w", 0) > block.get("client_w", 0) + OVERFLOW_TOLERANCE_PX
        and block.get("overflow_hidden")
        and (block.get("style") or {}).get("textOverflow") not in ("ellipsis", "clip")
        and block.get("client_w", 0) > 40
    ]
    for block in clipped[:6]:
        findings.append(
            ctx.finding(
                check="layout",
                title=f"Text cut off in {block.get('tag', 'element')}: "
                f"“{block.get('text', '')[:50]}…”",
                severity=Severity.MAJOR,
                category=Category.USABILITY,
                expected="All of the text should be readable, either fully visible or "
                "explicitly truncated with an ellipsis.",
                actual=f"Content is {block['scroll_w']}px wide inside a {block['client_w']}px "
                "container with overflow hidden.",
                fix="Allow wrapping (white-space:normal / overflow-wrap:anywhere) or size the "
                "container to the text.",
                elements=[block.get("path", "")],
                annotations=[ctx.box(block, label="text clipped")],
                evidence={"scroll_w": block["scroll_w"], "client_w": block["client_w"]},
            )
        )

    vertical_clipped = [
        block
        for block in dom.get("text_blocks", [])
        if block.get("shown")
        and int((block.get("clip") or {}).get("dy") or 0) > 8
        and block.get("client_h", 0) > 16
    ][:5]
    for block in vertical_clipped:
        clip = block.get("clip") or {}
        findings.append(
            ctx.finding(
                check="layout",
                title=f"Content hidden by its container: “{block.get('text', '')[:40]}…”",
                severity=Severity.MAJOR,
                category=Category.USABILITY,
                expected="All published text should be reachable without editing the page.",
                actual=f"{block.get('path', '')} overflows {clip.get('by', 'an ancestor')} by "
                f"{clip.get('dy')}px vertically ({clip.get('dx', 0)}px horizontally) while "
                f"overflow is {clip.get('overflow', 'hidden')}.",
                fix="Remove the fixed height, allow the container to grow, or make it "
                "scrollable so the hidden lines are reachable.",
                elements=[block.get("path", ""), str(clip.get("by", ""))],
                annotations=[ctx.box(block, label="hidden by container")],
                evidence=clip,
            )
        )

    overflowing_blocks = [
        block
        for block in dom.get("text_blocks", [])
        if block.get("shown")
        and block.get("scroll_h", 0) > block.get("client_h", 0) + 12
        and block.get("overflow_hidden")
        and block.get("client_h", 0) > 24
    ][:4]
    for block in overflowing_blocks:
        findings.append(
            ctx.finding(
                check="layout",
                title=f"Text overflowing vertically in {block.get('tag', 'element')}: "
                f"“{block.get('text', '')[:40]}…”",
                severity=Severity.MINOR,
                category=Category.USABILITY,
                expected="The block should grow to fit its content or scroll intentionally.",
                actual=f"Content height {block['scroll_h']}px vs visible {block['client_h']}px.",
                fix="Remove the fixed height or set overflow:auto so hidden lines are reachable.",
                elements=[block.get("path", "")],
                annotations=[ctx.box(block, label="hidden below")],
            )
        )

    candidates = [
        e
        for e in list(dom.get("text_blocks", []))
        + [c for c in dom.get("controls", []) if c.get("shown")]
        if e.get("shown")
    ]
    collisions = find_overlaps(candidates)
    reported_pairs: set[tuple[str, str]] = set()
    for element_a, element_b, ratio in collisions[:8]:
        key = tuple(sorted((element_a.get("path", ""), element_b.get("path", ""))))
        if key in reported_pairs:
            continue
        reported_pairs.add(key)
        findings.append(
            ctx.finding(
                check="layout",
                title=(
                    f"Overlapping elements: “{_label(element_a)}” sits under "
                    f"“{_label(element_b)}”"
                ),
                severity=Severity.MAJOR if ratio > 0.8 else Severity.MINOR,
                category=Category.USABILITY,
                expected="Content blocks should not overlap; every label stays readable.",
                actual=f"{element_a.get('path', '')} and {element_b.get('path', '')} share "
                f"{ratio * 100:.0f}% of the smaller element's area.",
                fix="Correct the margin/position or z-index of one of the two elements.",
                elements=[element_a.get("path", ""), element_b.get("path", "")],
                annotations=[
                    Annotation(*(lambda r: (r[0], r[1], r[2] - r[0], r[3] - r[1]))(_rects(element_a)),
                               label="overlap A"),
                    ctx.box(element_b, label="overlap B"),
                ],
                evidence={"ratio": round(ratio, 2)},
            )
        )

    offscreen = [
        control
        for control in dom.get("controls", [])
        if control.get("shown")
        and control.get("box", {}).get("w", 0) > 10
        and (
            float(control["box"].get("x", 0)) < -OVERFLOW_TOLERANCE_PX
            or float(control["box"].get("x", 0)) + float(control["box"].get("w", 0))
            > _viewport_width(dom) + OVERFLOW_TOLERANCE_PX
        )
    ][:5]
    for control in offscreen:
        findings.append(
            ctx.finding(
                check="layout",
                title=f"Interactive control partially off screen: {_label(control)}",
                severity=Severity.MAJOR,
                category=Category.BUG,
                expected="Buttons and fields should be fully inside the viewport.",
                actual=f"{control.get('path', '')} renders at x="
                f"{control['box'].get('x', 0):.0f} with width {control['box'].get('w', 0):.0f} "
                f"on a {_viewport_width(dom):.0f}px viewport.",
                fix="Reposition the control or make its container responsive.",
                elements=[control.get("path", "")],
                annotations=[ctx.box(control, label="off screen")],
            )
        )

    element_count = int(dom.get("element_count") or 0)
    if element_count > 3500:
        findings.append(
            ctx.finding(
                check="layout",
                title=f"Very large DOM: {element_count} elements",
                severity=Severity.COSMETIC,
                category=Category.PERFORMANCE,
                expected="A page should ship a DOM small enough to render smoothly.",
                actual=f"{element_count} elements detected.",
                fix="Virtualise long lists and remove template blocks that are rendered hidden.",
                evidence={"element_count": element_count},
            )
        )
    return findings


def _label(element: dict[str, Any]) -> str:
    text = (element.get("text") or element.get("aria") or "").strip()
    if text:
        return text[:40]
    return element.get("path", "element")
