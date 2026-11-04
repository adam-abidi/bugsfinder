"""Check 5 - accessibility: axe-core violations plus keyboard focus specifics.

``image-alt`` is deliberately not taken from axe because the image check already
reports missing alt text per page with its own fingerprint; running both would
double-count the same defect.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Annotation, Category, Finding, Severity
from bughunter.progress import get_logger

#: axe impact -> BugsFinder severity
IMPACT_SEVERITY = {
    "critical": Severity.CRITICAL,
    "serious": Severity.MAJOR,
    "moderate": Severity.MINOR,
    "minor": Severity.COSMETIC,
    None: Severity.MINOR,
}

EXCLUDED_RULES = ("image-alt",)
MIN_TAP_TARGET_PX = 44

AXE_RUN_JS = """
async (options) => {
  if (!window.axe) return {error: 'axe-core did not load'};
  try {
    const results = await window.axe.run(document, options);
    return {
      violations: (results.violations || []).map((v) => ({
        id: v.id,
        impact: v.impact || null,
        help: v.help || v.id,
        helpUrl: v.helpUrl || '',
        nodes: (v.nodes || []).map((n) => ({
          target: (n.target || []).join(' '),
          html: String(n.html || '').slice(0, 180),
          message: n.failureSummary || ''
        }))
      })),
      incomplete: (results.incomplete || []).length,
      passes: (results.passes || []).length
    };
  } catch (e) {
    return {error: String(e).slice(0, 200)};
  }
}
"""

BOXES_FOR_SELECTORS_JS = """
(selectors) => {
  const sx = window.scrollX || 0, sy = window.scrollY || 0;
  const out = [];
  for (const sel of selectors) {
    try {
      const el = document.querySelector(sel);
      if (!el) continue;
      const r = el.getBoundingClientRect();
      out.push({selector: sel, box: {x: r.x + sx, y: r.y + sy, w: r.width, h: r.height}});
    } catch (e) { /* invalid selector from axe - skip */ }
  }
  return out;
}
"""

FOCUS_INDICATOR_JS = """
() => {
  const candidates = Array.from(document.querySelectorAll(
    'a[href], button, input:not([type="hidden"]), select, textarea, [tabindex]:not([tabindex="-1"])'
  ));
  const offenders = [];
  for (const el of candidates.slice(0, 60)) {
    let r;
    try { r = el.getBoundingClientRect(); } catch (e) { continue; }
    if (r.width <= 0 || r.height <= 0) continue;
    const before = getComputedStyle(el);
    el.focus();
    const after = getComputedStyle(el);
    const outlineGone = after.outlineStyle === 'none' || parseFloat(after.outlineWidth) === 0;
    const unchanged =
      after.boxShadow === before.boxShadow &&
      after.backgroundColor === before.backgroundColor &&
      after.borderColor === before.borderColor &&
      after.textDecoration === before.textDecoration;
    if (outlineGone && unchanged) {
      const sx = window.scrollX || 0, sy = window.scrollY || 0;
      offenders.push({
        selector: el.tagName.toLowerCase() + (el.id ? '#' + el.id : ''),
        text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 50),
        box: {x: r.x + sx, y: r.y + sy, w: r.width, h: r.height}
      });
    }
  }
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  return offenders;
}
"""

TAB_TRAVERSAL_COUNT_JS = (
    "() => document.querySelectorAll("
    "'a[href], button:not([disabled]), input:not([type=\"hidden\"]):not([disabled]), "
    "select:not([disabled]), textarea:not([disabled]), "
    "[tabindex]:not([tabindex=\"-1\"]):not([disabled])').length"
)

FOCUS_SNAPSHOT_JS = """
() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  const r = el.getBoundingClientRect();
  const host = el.closest('main, nav, header, footer, [role="dialog"], [aria-modal="true"], form');
  const fresh = !el.hasAttribute('data-bh-focus');
  if (fresh) el.setAttribute('data-bh-focus', '1');
  return {
    fresh,
    tag: el.tagName.toLowerCase(),
    id: el.id || '',
    cls: (typeof el.className === 'string' ? el.className : '').slice(0, 40),
    text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 40),
    container: host ? host.tagName.toLowerCase() + (host.id ? '#' + host.id : '') : 'body',
    box: {x: r.x + (window.scrollX || 0), y: r.y + (window.scrollY || 0), w: r.width, h: r.height}
  };
}
"""

CLEAR_FOCUS_MARKS_JS = (
    "() => { document.querySelectorAll('[data-bh-focus]').forEach"
    "((el) => el.removeAttribute('data-bh-focus')); return true; }"
)

COUNT_FOCUS_MARKS_JS = "() => document.querySelectorAll('[data-bh-focus]').length"


def _tab_traversal(ctx: CheckContext) -> Optional[dict[str, Any]]:
    """Press Tab through the page and record how far keyboard focus actually gets.

    Reached elements are counted by marking each newly focused node in the DOM, so
    several identical links without ids cannot collapse into one and look like a trap.
    """
    if ctx.page is None:
        return None
    raw = ctx.raw_page
    try:
        tabbable = int(ctx.page.evaluate(TAB_TRAVERSAL_COUNT_JS) or 0)
        if tabbable < 4:
            return None
        ctx.page.evaluate(CLEAR_FOCUS_MARKS_JS)
        ctx.page.evaluate(
            "() => { const el = document.querySelector("
            "'a[href], button, input, select, textarea, [tabindex]'); if (el) el.focus(); }"
        )
        presses = min(tabbable * 2, 30)
        reached: dict[tuple[str, str, str], dict[str, Any]] = {}
        for _ in range(presses):
            raw.keyboard.press("Tab")
            info = ctx.page.evaluate(FOCUS_SNAPSHOT_JS)
            if info is None:
                # Focus left the document (browser chrome); the page is not trapping it.
                if ctx.page.evaluate("() => document.activeElement === document.body"):
                    continue
                break
            if info.get("fresh"):
                reached[(info["tag"], info["id"], info["text"])] = info
            if len(reached) >= min(tabbable, 40):
                break
        distinct = int(ctx.page.evaluate(COUNT_FOCUS_MARKS_JS) or 0)
        ctx.page.evaluate(CLEAR_FOCUS_MARKS_JS)
        return {
            "tabbable": tabbable,
            "reached": distinct,
            "presses": presses,
            "samples": [
                {"tag": key[0], "id": key[1], "text": value.get("text", "")}
                for key, value in list(reached.items())[:6]
            ],
            "boxes": [value["box"] for value in list(reached.values())[:4]],
            # A real trap cycles between the same couple of controls many times over.
            "trapped": 0 < distinct <= 3 and presses >= 6 and distinct < tabbable,
            "inconclusive": distinct == 0,
        }
    except Exception:  # pragma: no cover - browser specific
        return None



def axe_script_path(config: Any) -> Optional[Path]:
    """Locate the vendored axe-core copy."""
    if getattr(config, "axe_path", None):
        candidate = Path(config.axe_path)
        if candidate.is_file():
            return candidate
    bundled = Path(__file__).resolve().parent.parent / "assets" / "axe.min.js"
    return bundled if bundled.is_file() else None


def _load_axe(ctx: CheckContext) -> bool:
    """Inject axe-core into the current document.

    The script tag lives on one page of one browser context, so the cache must be
    keyed per capture - a scan-level flag would skip every page after the first.
    """
    key = f"axe_loaded:{ctx.browser}:{ctx.device}:{ctx.url}"
    if ctx.shared.get(key):
        return True
    script = axe_script_path(ctx.config)
    raw = ctx.raw_page
    if script is None or raw is None:
        return False
    try:
        raw.add_script_tag(path=str(script))
        raw.wait_for_function("() => !!window.axe", timeout=5000)
        loaded = bool(ctx.page and ctx.page.evaluate("() => !!window.axe"))
    except Exception as error:  # pragma: no cover - browser specific
        get_logger().debug("axe injection failed on %s: %s", ctx.url, error)
        return False
    if loaded:
        ctx.shared[key] = True
    else:
        get_logger().warning("axe-core unavailable on %s (%s/%s)", ctx.url, ctx.browser, ctx.device)
    return loaded


@register_check("accessibility")
def check_accessibility(ctx: CheckContext) -> list[Finding]:
    """Run axe-core and the keyboard-only heuristics that axe cannot see."""
    findings: list[Finding] = []
    log = get_logger()

    if _load_axe(ctx):
        options = {
            "resultTypes": ["violations"],
            "reporter": "v1",
            "preload": False,
            "rules": {rule: {"enabled": False} for rule in EXCLUDED_RULES},
        }
        try:
            outcome = ctx.page.evaluate(AXE_RUN_JS, options) if ctx.page else None
        except Exception as error:  # pragma: no cover - browser specific
            outcome = {"error": str(error)[:200]}
        if outcome and outcome.get("error"):
            log.debug("axe run failed on %s: %s", ctx.url, outcome["error"])
            findings.append(
                ctx.finding(
                    check="accessibility",
                    title="Accessibility audit could not run",
                    severity=Severity.COSMETIC,
                    category=Category.ACCESSIBILITY,
                    expected="axe-core should complete on every page.",
                    actual=str(outcome["error"]),
                    fix="Check for scripts that block the audit, then re-run this page.",
                )
            )
        for violation in (outcome or {}).get("violations", []):
            findings.append(_axe_finding(ctx, violation))
    else:
        ctx.shared.setdefault("check_notes", []).append(
            "accessibility: axe-core unavailable, only manual heuristics ran"
        )

    findings.extend(_manual_a11y(ctx))
    return findings


def _axe_finding(ctx: CheckContext, violation: dict[str, Any]) -> Finding:
    nodes = violation.get("nodes", [])
    selectors = [node.get("target", "") for node in nodes if node.get("target")]
    boxes: list[dict[str, Any]] = []
    if ctx.page and selectors:
        try:
            boxes = ctx.page.evaluate(BOXES_FOR_SELECTORS_JS, selectors[:8]) or []
        except Exception:  # pragma: no cover - browser specific
            boxes = []
    severity = IMPACT_SEVERITY.get(violation.get("impact"), Severity.MINOR)
    sample = nodes[0] if nodes else {}
    annotations = [
        Annotation(float(b["box"]["x"]), float(b["box"]["y"]), float(b["box"]["w"]), float(b["box"]["h"]),
                   b.get("selector", ""))
        for b in boxes
        if b.get("box")
    ]
    return ctx.finding(
        check="accessibility",
        title=f"axe [{violation.get('id')}]: {violation.get('help', '')}"
        + (f" ({len(nodes)} element{'s' if len(nodes) > 1 else ''})" if len(nodes) > 1 else ""),
        severity=severity,
        category=Category.ACCESSIBILITY,
        expected=str(violation.get("help") or "The axe-core rule should pass."),
        actual="; ".join(
            f"{node.get('target', '')[:60]} — {node.get('message', '')[:120]}" for node in nodes[:4]
        )
        or str(sample.get("message", "")),
        fix=_axe_fix(violation.get("id", "")),
        elements=selectors[:8],
        annotations=annotations,
        evidence={
            "rule": violation.get("id"),
            "impact": violation.get("impact"),
            "url": violation.get("helpUrl"),
            "count": len(nodes),
        },
    )


def _axe_fix(rule_id: str) -> str:
    catalogue = {
        "color-contrast": "Increase the text/background contrast to at least 4.5:1 "
        "(3:1 for large text).",
        "label": "Add a <label for=\"…\"> or aria-label to the control.",
        "label-form": "Wrap the control in a <label> or reference it with aria-labelledby.",
        "button-name": "Give the button visible text or an aria-label.",
        "html-has-lang": 'Set lang="en" (or the page language) on the <html> element.',
        "html-lang-valid": "Use a valid BCP 47 language tag such as en-GB or fr-FR.",
        "heading-order": "Increase heading levels by one at a time; do not skip from h1 to h4.",
        "link-name": "Provide text or an aria-label inside the link.",
        "image-redundant-alt": "Remove 'image/photo' wording already conveyed by the context.",
        "list": "Use <ul>/<ol> only for genuine lists; remove list semantics from navs.",
        "listitem": "Keep <li> elements inside a <ul> or <ol>.",
        "region": "Wrap content in landmark elements so screen reader users can skip to it.",
        "tabindex": "Avoid positive tabindex; keep the natural DOM order.",
        "focus-order-semantics": "Correct the DOM order or remove artificial tabindex values.",
        "frame-title": "Add a title describing each iframe's content.",
        "meta-viewport": "Remove user-scalable=no so visitors can zoom text.",
        "aria-hidden-focus": "Do not hide focusable content from assistive technology.",
    }
    return catalogue.get(rule_id, "Follow the axe-core rule description linked in the evidence.")


def _manual_a11y(ctx: CheckContext) -> list[Finding]:
    """Checks that need interaction: visible focus and keyboard reachability."""
    findings: list[Finding] = []
    dom = ctx.dom

    lang = (dom.get("html_lang") or "").strip()
    if not lang:
        findings.append(
            ctx.finding(
                check="accessibility",
                title="Page is missing a lang attribute",
                severity=Severity.MAJOR,
                category=Category.ACCESSIBILITY,
                expected='<html lang="…"> declares the page language.',
                actual="<html> has no lang attribute, so screen readers guess the pronunciation.",
                fix='Add lang="en" (or the correct language) to the <html> element.',
            )
        )

    levels = [h.get("level") for h in dom.get("headings", []) if h.get("shown") and h.get("level")]
    for index in range(1, len(levels)):
        if levels[index] - levels[index - 1] > 1:
            heading = dom["headings"][index]
            findings.append(
                ctx.finding(
                    check="accessibility",
                    title=f"Heading order skips from H{levels[index - 1]} to H{levels[index]}",
                    severity=Severity.MINOR,
                    category=Category.ACCESSIBILITY,
                    expected="Heading levels should descend by one step.",
                    actual=f"“{heading.get('text', '')[:60]}” jumps to H{heading.get('level')}.",
                    fix="Use the next level down, or restyle an existing heading with CSS.",
                    elements=[heading.get("path", "")],
                    annotations=[ctx.box(heading, label="skipped level")],
                )
            )
            break

    if ctx.page is None:
        return findings

    try:
        offenders = ctx.page.evaluate(FOCUS_INDICATOR_JS) or []
    except Exception:  # pragma: no cover - browser specific
        offenders = []
    if offenders:
        first = offenders[0]
        box = first.get("box") or {}
        findings.append(
            ctx.finding(
                check="accessibility",
                title=f"{len(offenders)} control(s) show no visible keyboard focus",
                severity=Severity.MAJOR,
                category=Category.ACCESSIBILITY,
                expected="A focused element must be visibly marked (outline, ring or colour change).",
                actual="; ".join(
                    f"{o.get('selector', '')} “{o.get('text', '')[:30]}”" for o in offenders[:5]
                ),
                fix="Add a :focus-visible style with a 2px outline or box-shadow ring.",
                elements=[o.get("selector", "") for o in offenders[:5]],
                annotations=[
                    Annotation(float(box.get("x", 0)), float(box.get("y", 0)),
                               float(box.get("w", 0)), float(box.get("h", 0)), "no focus ring")
                ]
                if box
                else [],
                evidence={"count": len(offenders)},
            )
        )

    traversal = _tab_traversal(ctx)
    if traversal and traversal.get("inconclusive"):
        ctx.shared.setdefault("check_notes", []).append(
            f"keyboard traversal inconclusive on {ctx.url} ({traversal['tabbable']} tabbable "
            "controls, focus did not move)"
        )
    if traversal and traversal.get("trapped"):
        boxes = [b for b in traversal.get("boxes", []) if b]
        findings.append(
            ctx.finding(
                check="accessibility",
                title="Keyboard focus appears trapped",
                severity=Severity.CRITICAL,
                category=Category.ACCESSIBILITY,
                expected="Tab should move through every interactive control on the page.",
                actual=(
                    f"After {traversal['presses']} Tab presses only {traversal['reached']} of "
                    f"{traversal['tabbable']} tabbable controls received focus: "
                    + "; ".join(s.get("text") or s.get("id") or s.get("tag", "")
                                for s in traversal.get("samples", [])[:3])
                ),
                fix="Remove the focus trap, or provide an escape (Esc key or visible close "
                "button) that returns focus to the page.",
                annotations=[
                    Annotation(float(b["x"]), float(b["y"]), float(b["w"]), float(b["h"]),
                               "focus stays here")
                    for b in boxes[:3]
                ],
                evidence=traversal,
            )
        )

    small_targets = [
        control
        for control in dom.get("controls", [])
        if control.get("shown")
        and ctx.device in ("mobile", "tablet")
        and 0 < float(control.get("box", {}).get("w", 0)) < MIN_TAP_TARGET_PX
        and 0 < float(control.get("box", {}).get("h", 0)) < MIN_TAP_TARGET_PX
    ]
    if small_targets:
        findings.append(
            ctx.finding(
                check="accessibility",
                title=f"{len(small_targets)} tap target(s) smaller than {MIN_TAP_TARGET_PX}px",
                severity=Severity.MINOR,
                category=Category.ACCESSIBILITY,
                expected=f"Touch targets should be at least {MIN_TAP_TARGET_PX}x{MIN_TAP_TARGET_PX}px.",
                actual="; ".join(
                    f"{c.get('path', '')[:40]} is {c['box'].get('w'):.0f}x{c['box'].get('h'):.0f}px"
                    for c in small_targets[:4]
                ),
                fix="Increase padding or hit area for these controls on touch layouts.",
                elements=[c.get("path", "") for c in small_targets[:6]],
                annotations=ctx.boxes(small_targets, 6, label="small tap target"),
            )
        )
    return findings
