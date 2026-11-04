"""Check 7 - interactive elements: dead controls, tabs that do not switch, dropdowns
that do not update their dependent field.

Every interaction passes through the polite-mode guard in :mod:`bughunter.browser`,
so with polite mode on (the default) buy/checkout/delete/submit/login controls are
never activated. ``--impolite`` lifts that guard deliberately.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from bughunter.browser import is_unsafe_interaction
from bughunter.checks.base import CheckContext, register_check
from bughunter.models import Category, Finding, Severity

MAX_INTERACTIONS = 12
DEAD_HREFS = {"", "#", "javascript:void(0)", "javascript:;", "javascript:void(0);", "javascript:;"}

#: Playwright names the element that swallowed the click when the target is covered.
INTERCEPT_RE = re.compile(r"<(.{1,120}?)>(?:.*?)(?:subtree )?intercepts pointer events")

MUTATION_OBSERVER_JS = """
() => {
  window.__bhMut = 0;
  try {
    new MutationObserver((records) => {
      let delta = 0;
      for (const r of records) delta += r.addedNodes.length + r.removedNodes.length;
      window.__bhMut += delta;
    }).observe(document.body, {childList: true, subtree: true, attributes: true, characterData: true});
  } catch (e) { window.__bhMut = -1; }
  return window.__bhMut;
}
"""

READ_MUTATION_JS = "() => window.__bhMut || 0"

#: The counter accumulates for the whole page, so it must be zeroed per interaction.
RESET_MUTATION_JS = "() => { window.__bhMut = 0; return 0; }"

DEPENDENT_TEXT_JS = """
(selector) => {
  const el = document.querySelector(selector);
  if (!el) return '';
  const id = el.getAttribute('aria-controls');
  const panel = id ? document.querySelector('#' + id.split(/\\s+/)[0]) : null;
  if (panel) return (panel.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 200);
  const form = el.closest('form');
  if (form) return (form.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 200);
  const sibling = el.parentElement ? el.parentElement.nextElementSibling : null;
  return sibling ? (sibling.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 200) : '';
}
"""

ELEMENT_TEXT_JS = """
(selector) => {
  try {
    const el = document.querySelector(selector);
    if (!el) return null;
    const control = el.getAttribute('aria-controls');
    let panel = '';
    if (control) {
      const target = document.querySelector('#' + control.split(/\\s+/)[0]);
      if (target) panel = (target.innerText || '').trim().slice(0, 300);
    }
    return {
      text: (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300),
      panel: panel,
      selected: el.getAttribute('aria-selected'),
      expanded: el.getAttribute('aria-expanded'),
      value: el.value !== undefined ? String(el.value).slice(0, 60) : null,
      checked: el.checked === true,
      open: el.tagName.toLowerCase() === 'details' ? el.open : null
    };
  } catch (e) { return null; }
}
"""


def _is_testable(control: dict[str, Any]) -> bool:
    if not control.get("shown") or control.get("disabled"):
        return False
    tag = (control.get("tag") or "").lower()
    if tag in ("input", "textarea"):
        return False
    if tag == "a" and not (control.get("href_attr") or "").strip():
        return True
    return bool(control.get("has_onclick")) or tag in ("button", "summary", "select") or (
        control.get("role") in ("button", "tab", "link", "menuitem", "switch", "checkbox")
    )


def _safe(control: dict[str, Any], polite: bool = True) -> bool:
    """In polite mode only inert-looking controls may be activated."""
    return is_unsafe_interaction(control) is None if polite else True


@register_check("interactive")
def check_interactive(ctx: CheckContext) -> list[Finding]:
    """Click or change safe controls and verify that something observable happens."""
    findings: list[Finding] = []

    dead_links = [
        link
        for link in ctx.dom.get("links", [])
        if link.get("shown")
        and (link.get("href_attr") or "").strip().lower() in DEAD_HREFS
        and not (link.get("onclick") or "").strip()
        and (link.get("text") or link.get("aria"))
    ]
    for link in dead_links[:6]:
        label = (link.get("text") or link.get("aria") or "link")[:60]
        findings.append(
            ctx.finding(
                check="interactive",
                title=f"Link does nothing: “{label}”",
                severity=Severity.MAJOR,
                category=Category.BUG,
                expected="An item styled as a link should navigate or trigger an action.",
                actual=f"{link.get('path', 'a')} has href=\"{link.get('href_attr')}\" and no "
                "click handler, so pressing it has no effect.",
                fix="Give the link a real href or a click handler; if it is a heading, stop "
                "styling it as a link.",
                elements=[link.get("path", "")],
                annotations=[ctx.box(link, label="dead link")],
            )
        )

    if ctx.page is None:
        return findings

    buttons = [c for c in ctx.dom.get("controls", []) if _is_testable(c) and _safe(c, ctx.config.polite)]
    tabs = [c for c in buttons if (c.get("role") or "").lower() == "tab"]
    selects = [
        select
        for select in ctx.dom.get("selects", [])
        if select.get("shown") and _safe(select, ctx.config.polite) and select.get("options")
    ]
    plain_buttons = [
        c
        for c in buttons
        if (c.get("tag") or "").lower() in ("button", "a")
        and (c.get("role") or "").lower() != "tab"
    ]

    ctx.page.evaluate(MUTATION_OBSERVER_JS)
    tested = 0

    for control in plain_buttons[: MAX_INTERACTIONS // 2]:
        result = _interact(ctx, control)
        tested += 1
        if result is None:
            continue
        label = (control.get("text") or control.get("aria") or control.get("id") or "button")[:60]
        if result.get("blocked_by"):
            findings.append(_blocked_finding(ctx, control, label, result))
            continue
        if not result["changed"]:
            findings.append(
                ctx.finding(
                    check="interactive",
                    title=f"Button does nothing: “{label}”",
                    severity=Severity.MAJOR,
                    category=Category.BUG,
                    expected="Activating the control should change the page, navigate, or "
                    "open something.",
                    actual=f"Clicking {control.get('path', '')} produced no DOM change, no "
                    "navigation and no network request.",
                    fix="Attach the missing handler, or hide the button until its action exists.",
                    elements=[control.get("path", "")],
                    annotations=[ctx.box(control, label="no effect")],
                    extra_steps=[f"Click the “{label}” control."],
                    evidence=result,
                )
            )

    for tab in tabs[: MAX_INTERACTIONS // 3]:
        result = _interact(ctx, tab)
        tested += 1
        if result is None:
            continue
        if result.get("blocked_by"):
            findings.append(
                _blocked_finding(ctx, tab, (tab.get("text") or "tab")[:60], result)
            )
            continue
        if not result["panel_changed"] and not result["selected_changed"]:
            findings.append(
                ctx.finding(
                    check="interactive",
                    title=f"Tab does not switch content: “{(tab.get('text') or 'tab')[:50]}”",
                    severity=Severity.MAJOR,
                    category=Category.BUG,
                    expected="Selecting a tab should change aria-selected and swap the panel.",
                    actual=f"Clicking {tab.get('path', '')} left the panel text and selection "
                    "state unchanged.",
                    fix="Wire the tab's click handler to the panel it controls and update "
                    "aria-selected/aria-controls.",
                    elements=[tab.get("path", "")],
                    annotations=[ctx.box(tab, label="tab not switching")],
                    extra_steps=["Note which panel should change, click the tab, compare again."],
                    evidence=result,
                )
            )

    for select in selects[: MAX_INTERACTIONS // 3]:
        if not _has_dependent_behaviour(select):
            continue
        result = _change_select(ctx, select)
        tested += 1
        if result is None:
            continue
        if not result["changed"]:
            findings.append(
                ctx.finding(
                    check="interactive",
                    title=f"Dropdown does not update dependent field: "
                    f"{_select_label(select)}",
                    severity=Severity.MAJOR,
                    category=Category.BUG,
                    expected="Changing this dropdown should refresh the field it controls.",
                    actual=f"Selecting another option in {select.get('path', 'select')} left "
                    "the dependent content identical.",
                    fix="Bind the change event to the dependent field, or remove the "
                    "dropdown if nothing depends on it.",
                    elements=[select.get("path", "")],
                    annotations=[ctx.box(select, label="dropdown")],
                    extra_steps=["Note the dependent field's value", "Choose a different option",
                                 "Compare the dependent field again"],
                    evidence=result,
                )
            )

    ctx.shared.setdefault("scan_stats", {})["interactions_tested"] = tested
    return findings


def _blocked_finding(
    ctx: CheckContext, control: dict[str, Any], label: str, result: dict[str, Any]
) -> Finding:
    """A real mouse click never reaches the control because something is on top of it."""
    cover = result["blocked_by"]
    return ctx.finding(
        check="interactive",
        title=f"Control cannot be clicked: “{label}”",
        severity=Severity.MAJOR,
        category=Category.BUG,
        expected="A visible, enabled control should respond to a click on its own box.",
        actual=f"{cover} sits on top of {control.get('path', '')}, so the click lands on it "
        "instead of the control.",
        fix="Fix the overlapping layout or stacking order (position/z-index) so the control's "
        "box is the topmost element at its own centre point.",
        elements=[control.get("path", "")],
        annotations=[ctx.box(control, label="unclickable")],
        extra_steps=[f"Click the “{label}” control."],
        evidence=result,
    )


def _interact(ctx: CheckContext, control: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Click one element and diff the observable page state before and after."""
    raw = ctx.raw_page
    selector = control.get("path", "")
    if not selector or raw is None:
        return None
    before = ctx.page.evaluate(ELEMENT_TEXT_JS, selector)
    requests_before = ctx.page.request_count()
    url_before = ctx.page.page.url
    ctx.page.evaluate(RESET_MUTATION_JS)
    try:
        raw.click(f"css={selector}", timeout=4000, trial=False)
    except Exception as error:
        detail = str(error)
        reason = detail.splitlines()[0][:160]
        blocked = INTERCEPT_RE.search(detail)
        if blocked:
            return {
                "changed": True,
                "blocked_by": f"<{blocked.group(1)}>",
                "panel_changed": True,
                "selected_changed": True,
            }
        ctx.shared.setdefault("check_notes", []).append(
            f"interactive: could not activate {selector} on {ctx.url} ({reason})"
        )
        return {"changed": True, "skipped": reason, "panel_changed": True, "selected_changed": True}
    ctx.page.page.wait_for_timeout(700)
    after = ctx.page.evaluate(ELEMENT_TEXT_JS, selector)
    mutations = ctx.page.evaluate(READ_MUTATION_JS) or 0
    url_after = ctx.page.page.url
    requests_after = ctx.page.request_count()

    changed = bool(
        (url_after != url_before)
        or (requests_after > requests_before)
        or (isinstance(mutations, int) and mutations > 0)
        or (before and after and before != after)
    )
    if url_after != url_before:
        _restore(ctx)
    return {
        "changed": changed,
        "url_changed": url_after != url_before,
        "network": requests_after - requests_before,
        "mutations": mutations,
        "panel_changed": bool(before and after and before.get("panel") != after.get("panel")),
        "selected_changed": bool(
            before and after and before.get("selected") != after.get("selected")
        ),
    }


def _has_dependent_behaviour(select: dict[str, Any]) -> bool:
    """Only test dropdowns that claim to drive something else on the page."""
    if select.get("controls"):
        return True
    dataset = str(select.get("data", ""))
    return any(token in dataset.lower() for token in ("depend", "target", "child", "parent", "link"))


def _change_select(ctx: CheckContext, select: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Switch a dropdown to another option and see whether anything downstream reacts."""
    selector = select.get("path", "")
    raw = ctx.raw_page
    if not selector or raw is None:
        return None
    options = [o.get("value") for o in select.get("options", []) if o.get("value")]
    target = next((value for value in options if value != select.get("value")), None)
    if target is None:
        return None
    dependent_before = ctx.page.evaluate(DEPENDENT_TEXT_JS, selector)
    mutations_before = ctx.page.evaluate(READ_MUTATION_JS) or 0
    try:
        raw.select_option(f"css={selector}", value=target, timeout=3000)
    except Exception:
        return None
    ctx.page.page.wait_for_timeout(700)
    dependent_after = ctx.page.evaluate(DEPENDENT_TEXT_JS, selector)
    mutations_after = ctx.page.evaluate(READ_MUTATION_JS) or 0
    state_after = ctx.page.evaluate(ELEMENT_TEXT_JS, selector) or {}
    changed = bool(
        str(state_after.get("value", "")) == str(target)
        and (
            (dependent_before or "") != (dependent_after or "")
            or (mutations_after - mutations_before) > 0
        )
    )
    return {
        "changed": changed,
        "from": select.get("value"),
        "to": target,
        "dependent_before": (dependent_before or "")[:160],
        "dependent_after": (dependent_after or "")[:160],
        "mutations": mutations_after - mutations_before,
    }


def _restore(ctx: CheckContext) -> None:
    """Put the page back for the remaining checks after a navigation."""
    throttle = ctx.shared.get("throttle")
    if throttle is None:
        return
    try:
        ctx.page.navigate(ctx.url, throttle)
    except Exception:
        return


def _select_label(select: dict[str, Any]) -> str:
    return (select.get("aria") or select.get("name") or select.get("id") or "select")[:50]
