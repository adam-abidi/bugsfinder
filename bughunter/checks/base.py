"""Shared check infrastructure: DOM snapshot, check context and finding factory.

The snapshot is extracted in a single ``page.evaluate`` so that the ten check
modules can work from one consistent, JSON-serialisable view of the page instead
of issuing hundreds of individual Playwright round-trips.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from bughunter.browser import TrackedPage
from bughunter.config import ScanConfig
from bughunter.models import Annotation, Category, Finding, Severity

DOM_LIMITS = {
    "links": 400,
    "images": 300,
    "controls": 250,
    "text_blocks": 300,
    "lists": 120,
    "tables": 40,
    "body_text": 60_000,
}

SNAPSHOT_JS = r"""
() => {
  const MAX = %LIMITS%;
  const sx = window.scrollX || 0, sy = window.scrollY || 0;

  const abs = (el) => {
    const r = el.getBoundingClientRect();
    return {x: r.x + sx, y: r.y + sy, w: r.width, h: r.height};
  };
  const style = (el) => {
    let s;
    try { s = getComputedStyle(el); } catch (e) { return {}; }
    return {
      display: s.display, visibility: s.visibility, opacity: s.opacity,
      position: s.position, overflow: s.overflow, overflowX: s.overflowX,
      textOverflow: s.textOverflow, whiteSpace: s.whiteSpace,
      fontSize: s.fontSize, color: s.color, background: s.backgroundColor,
      cursor: s.cursor, pointerEvents: s.pointerEvents, zIndex: s.zIndex,
      float: s.cssFloat, clear: s.clear, contentVisibility: s.contentVisibility
    };
  };
  const shown = (el) => {
    const s = style(el), b = abs(el);
    if (b.w <= 0 || b.h <= 0) return false;
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    if (Number(s.opacity) < 0.05) return false;
    return true;
  };
  const path = (el) => {
    if (!el || el === document.documentElement) return 'html';
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 6) {
      let name = node.tagName.toLowerCase();
      if (node.id) { parts.unshift(name + '#' + node.id); break; }
      const parent = node.parentElement;
      if (parent) {
        const same = Array.from(parent.children).filter((c) => c.tagName === node.tagName);
        if (same.length > 1) name += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
      }
      parts.unshift(name);
      node = node.parentElement;
    }
    return parts.join(' > ');
  };
  const text = (el, max) => {
    if (!el) return '';
    const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    return t.slice(0, max || 160);
  };
  const attrs = (el) => ({
    id: el.id || '', cls: (typeof el.className === 'string' ? el.className : '').slice(0, 200),
    role: el.getAttribute('role') || '', aria: el.getAttribute('aria-label') || '',
    aria_labelledby: el.getAttribute('aria-labelledby') || '', name: el.getAttribute('name') || '',
    tabindex: el.getAttribute('tabindex') || '', title: el.getAttribute('title') || '',
    data: (el.dataset ? JSON.stringify(el.dataset).slice(0, 300) : '')
  });

  const out = {
    url: location.href,
    title: document.title || '',
    html_lang: document.documentElement.lang || '',
    html_dir: document.documentElement.dir || '',
    charset: (document.characterSet || ''),
    metas: {},
    headings: [], links: [], images: [], controls: [], selects: [],
    forms: [], lists: [], tables: [], text_blocks: [], focusables: [],
    resources: [], counters: {}, iframes: [], body_text: '', element_count: 0,
    scripts: [], has_skipped_nav: false, fixed_sticky: []
  };

  const meta = (name) => {
    const el = document.querySelector(
      `meta[name="${name}"], meta[property="${name}"]`);
    return el ? (el.getAttribute('content') || '') : '';
  };
  out.metas = {
    description: meta('description'),
    keywords: meta('keywords'),
    viewport: meta('viewport'),
    og_title: meta('og:title'),
    og_image: meta('og:image'),
    twitter_card: meta('twitter:card'),
    robots: meta('robots'),
    canonical: (() => {
      const el = document.querySelector('link[rel="canonical"]');
      return el ? (el.getAttribute('href') || '') : '';
    })(),
    refresh: (() => {
      const el = document.querySelector('meta[http-equiv="refresh"]');
      return el ? (el.getAttribute('content') || '') : '';
    })()
  };

  document.querySelectorAll('h1,h2,h3,h4,h5,h6').forEach((h) => {
    if (out.headings.length >= 250) return;
    out.headings.push({level: Number(h.tagName[1]), text: text(h, 200), box: abs(h),
                       shown: shown(h), path: path(h)});
  });

  document.querySelectorAll('a').forEach((a) => {
    if (out.links.length >= MAX.links) return;
    const base = {
      href_prop: a.href || '', href_attr: a.getAttribute('href'),
      text: text(a, 140), box: abs(a), path: path(a), shown: shown(a),
      target: a.target || '', rel: a.rel || '', onclick: a.getAttribute('onclick') || '',
      download: a.hasAttribute('download'), aria: a.getAttribute('aria-label') || ''
    };
    Object.assign(base, attrs(a));
    out.links.push(base);
  });

  document.querySelectorAll('img').forEach((img) => {
    if (out.images.length >= MAX.images) return;
    out.images.push({
      src_attr: img.getAttribute('src') || '', srcset: img.getAttribute('srcset') || '',
      current: img.currentSrc || img.src || '',
      alt: img.getAttribute('alt'), alt_present: img.hasAttribute('alt'),
      role: img.getAttribute('role') || '', loading: img.getAttribute('loading') || '',
      decoding: img.getAttribute('decoding') || '',
      natural_w: img.naturalWidth, natural_h: img.naturalHeight,
      complete: !!img.complete, box: abs(img), path: path(img), shown: shown(img),
      in_link: !!img.closest('a'), style: style(img)
    });
  });

  const controlSel = 'button, input, select, textarea, summary, [role="button"], ' +
    '[role="link"], [role="checkbox"], [role="radio"], [role="tab"], [role="combobox"], ' +
    '[role="menuitem"], [role="switch"], [onclick], [tabindex]';
  document.querySelectorAll(controlSel).forEach((el) => {
    if (out.controls.length >= MAX.controls) return;
    const tag = el.tagName.toLowerCase();
    const rec = {
      tag: tag, type: el.getAttribute('type') || '', value: (el.value || '').slice(0, 60),
      text: text(el, 120) || (el.getAttribute('value') || '').slice(0, 120),
      box: abs(el), path: path(el), shown: shown(el), disabled: !!el.disabled,
      checked: !!el.checked, cursor: style(el).cursor,
      in_form: !!el.closest('form'),
      aria_controls: el.getAttribute('aria-controls') || '',
      has_onclick: !!(el.onclick || el.getAttribute('onclick')),
      interactive: el.matches('[onclick],[role="button"],[role="tab"],button,a,select,input,textarea,summary')
    };
    Object.assign(rec, attrs(el));
    out.controls.push(rec);
  });

  document.querySelectorAll('select').forEach((sel) => {
    if (out.selects.length >= 60) return;
    out.selects.push({
      id: sel.id || '', name: sel.getAttribute('name') || '', path: path(sel), box: abs(sel),
      tag: 'select', type: 'select', in_form: !!sel.closest('form'),
      aria: sel.getAttribute('aria-label') || '', controls: sel.getAttribute('aria-controls') || '',
      text: (sel.options && sel.options[sel.selectedIndex]) ? sel.options[sel.selectedIndex].text : '',
      multiple: !!sel.multiple, disabled: !!sel.disabled,
      data: sel.dataset ? JSON.stringify(sel.dataset).slice(0, 200) : '',
      cls: (typeof sel.className === 'string' ? sel.className : '').slice(0, 120),
      options: Array.from(sel.options).slice(0, 40).map((o) => ({
        value: o.value, label: (o.textContent || '').trim().slice(0, 60), disabled: !!o.disabled
      })),
      value: sel.value, shown: shown(sel)
    });
  });

  document.querySelectorAll('form').forEach((f) => {
    if (out.forms.length >= 60) return;
    out.forms.push({
      id: f.id || '', action: f.getAttribute('action') || '', method: (f.method || 'get'),
      path: path(f), box: abs(f), role: f.getAttribute('role') || '',
      aria: f.getAttribute('aria-label') || '',
      has_submit: !!f.querySelector('button[type="submit"], input[type="submit"]'),
      fields: f.querySelectorAll('input,select,textarea').length
    });
  });

  document.querySelectorAll('ul,ol,dl').forEach((list) => {
    if (out.lists.length >= MAX.lists) return;
    const items = Array.from(list.children).filter((c) => /^(li|dd|dt)$/i.test(c.tagName));
    out.lists.push({
      tag: list.tagName.toLowerCase(), path: path(list), box: abs(list), shown: shown(list),
      items: items.slice(0, 40).map((li) => ({
        text: text(li, 120), html: (li.innerHTML || '').replace(/\s+/g, ' ').trim().slice(0, 160),
        box: abs(li), path: path(li), shown: shown(li),
        marker_display: style(li).display
      })),
      role: list.getAttribute('role') || ''
    });
  });

  document.querySelectorAll('table').forEach((t) => {
    if (out.tables.length >= MAX.tables) return;
    out.tables.push({
      path: path(t), box: abs(t), caption: !!t.querySelector('caption'),
      headers: t.querySelectorAll('th').length, rows: t.querySelectorAll('tr').length,
      role: t.getAttribute('role') || '', shown: shown(t)
    });
  });

  const clipInfo = (el) => {
    const r = el.getBoundingClientRect();
    let node = el.parentElement, depth = 0;
    while (node && depth < 6) {
      const s = getComputedStyle(node);
      const clips = ['hidden', 'clip', 'auto', 'scroll'];
      if (clips.includes(s.overflowX) || clips.includes(s.overflowY)) {
        const pr = node.getBoundingClientRect();
        const dx = Math.max(0, r.right - pr.right, pr.left - r.left);
        const dy = Math.max(0, r.bottom - pr.bottom, pr.top - r.top);
        if (dx > 4 || dy > 4) {
          return {clipped: true, by: path(node), dx: Math.round(dx), dy: Math.round(dy),
                  overflow: s.overflowX + '/' + s.overflowY};
        }
      }
      node = node.parentElement; depth++;
    }
    return {clipped: false, by: '', dx: 0, dy: 0, overflow: ''};
  };

  const textSel = 'p,li,td,th,span,a,h1,h2,h3,h4,h5,h6,figcaption,label,button,dd,dt,blockquote';
  document.querySelectorAll(textSel).forEach((el) => {
    if (out.text_blocks.length >= MAX.text_blocks) return;
    const content = (el.innerText || '').replace(/\s+/g, ' ').trim();
    if (!content) return;
    out.text_blocks.push({
      tag: el.tagName.toLowerCase(), text: content.slice(0, 400), path: path(el), box: abs(el),
      scroll_w: el.scrollWidth, client_w: el.clientWidth,
      scroll_h: el.scrollHeight, client_h: el.clientHeight,
      style: style(el), shown: shown(el), overflow_hidden: ['hidden','clip','auto','scroll']
        .includes(style(el).overflowX),
      clip: clipInfo(el)
    });
  });

  document.querySelectorAll('a[href],area[href],input,select,textarea,button,[tabindex],iframe,[contenteditable="true"]')
    .forEach((el) => {
      if (out.focusables.length >= 400) return;
      const s = style(el);
      const disabled = el.disabled || el.getAttribute('aria-hidden') === 'true' ||
        (el.tabIndex < 0 && el.tagName !== 'A');
      out.focusables.push({
        tag: el.tagName.toLowerCase(), path: path(el), box: abs(el), text: text(el, 80),
        tabindex: el.tabIndex, disabled: disabled, shown: shown(el),
        outline: s ? String(s.outlineStyle) + ' ' + String(s.outlineWidth) : '',
        aria: el.getAttribute('aria-label') || ''
      });
    });

  try {
    performance.getEntriesByType('resource').forEach((r) => {
      if (out.resources.length >= 900) return;
      out.resources.push({
        name: r.name, type: r.initiatorType || '',
        transfer: Math.round(r.transferSize || 0), decoded: Math.round(r.decodedBodySize || 0),
        duration: Math.round(r.duration || 0)
      });
    });
  } catch (e) { /* resource timing unavailable */ }

  const de = document.documentElement, body = document.body;
  out.counters = {
    doc_scroll_w: de.scrollWidth, doc_scroll_h: de.scrollHeight,
    doc_client_w: de.clientWidth, doc_client_h: de.clientHeight,
    body_scroll_w: body ? body.scrollWidth : 0, body_scroll_h: body ? body.scrollHeight : 0,
    inner_w: window.innerWidth, inner_h: window.innerHeight,
    dpr: window.devicePixelRatio || 1,
    viewport_w: Math.max(de.clientWidth, window.innerWidth)
  };

  document.querySelectorAll('iframe').forEach((f) => {
    if (out.iframes.length >= 40) return;
    out.iframes.push({src: f.getAttribute('src') || '', title: f.getAttribute('title') || '',
                      box: abs(f), path: path(f), shown: shown(f)});
  });

  document.querySelectorAll('[style*="position"], .fixed, .sticky').forEach((el) => {
    const s = style(el);
    if ((s.position === 'fixed' || s.position === 'sticky') && out.fixed_sticky.length < 25) {
      out.fixed_sticky.push({path: path(el), box: abs(el), position: s.position,
                              z: s.zIndex, text: text(el, 80)});
    }
  });

  out.body_text = (body ? (body.innerText || body.textContent || '') : '').slice(0, MAX.body_text);
  out.element_count = document.querySelectorAll('*').length;
  document.querySelectorAll('script[src]').forEach((s) => {
    if (out.scripts.length < 80) out.scripts.push(s.src);
  });
  out.has_skipped_nav = !!document.querySelector(
    '[id*="skip" i][href^="#"], a[href="#main"], a[href="#content"]');
  return out;
}
"""


def build_snapshot_script() -> str:
    """Inject the per-category DOM caps into the snapshot function."""
    import json

    return SNAPSHOT_JS.replace("%LIMITS%", json.dumps(DOM_LIMITS))


@dataclass
class PageSnapshot:
    """Raw browser observations for one page load."""

    url: str
    device: str
    browser: str
    dom: dict[str, Any] = field(default_factory=dict)
    status: Optional[int] = None
    load_ms: float = 0.0
    lcp_ms: Optional[float] = None
    requests: int = 0
    transferred_bytes: int = 0
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    mixed_content: list[str] = field(default_factory=list)
    response_chain: list[tuple[int, str]] = field(default_factory=list)
    evaluate_failures: list[str] = field(default_factory=list)
    screenshot: Optional[Path] = None
    window_screenshot: Optional[Path] = None
    html: str = ""


@dataclass
class CheckContext:
    """Everything a check needs: the snapshot, the config and the output helpers."""

    config: ScanConfig
    snapshot: PageSnapshot
    shots_dir: Path
    page: Optional[TrackedPage] = None
    siblings: list[PageSnapshot] = field(default_factory=list)
    visited_urls: list[str] = field(default_factory=list)
    #: Cross-page scratch space shared by all checks in one scan (caches, probes).
    shared: dict[str, Any] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return self.snapshot.url

    @property
    def raw_page(self) -> Any:
        """The underlying Playwright ``Page`` (keyboard, script tags) or ``None``."""
        return self.page.page if self.page is not None else None

    @property
    def dom(self) -> dict[str, Any]:
        return self.snapshot.dom or {}

    @property
    def device(self) -> str:
        return self.snapshot.device

    @property
    def browser(self) -> str:
        return self.snapshot.browser

    def finding(
        self,
        check: str,
        title: str,
        severity: Severity,
        category: Category,
        expected: str,
        actual: str,
        fix: str = "",
        elements: Optional[list[str]] = None,
        annotations: Optional[list[Annotation]] = None,
        extra_steps: Optional[list[str]] = None,
        evidence: Optional[dict[str, Any]] = None,
        screenshot: Optional[Path] = None,
    ) -> Finding:
        """Build a finding with repro steps generated from the scan context."""
        steps = [
            f"Open {self.url} in {self.browser} using the {self.device} profile "
            f"({self.viewport_label}).",
            "Wait for the page to finish loading.",
        ]
        if extra_steps:
            steps.extend(extra_steps)
        if elements:
            steps.append(f"Inspect the element(s): {', '.join(elements[:4])}.")
        return Finding(
            title=title,
            severity=severity,
            category=category,
            page_url=self.url,
            device=self.device,
            browser=self.browser,
            steps=steps,
            expected=expected,
            actual=actual,
            suggested_fix=fix,
            check=check,
            elements=list(elements or []),
            annotations=list(annotations or []),
            screenshot=screenshot if screenshot is not None else self.snapshot.screenshot,
            evidence=evidence or {},
        )

    @property
    def viewport_label(self) -> str:
        profile = self.config.device_profile(self.device)
        return f"{profile['width']}x{profile['height']}"

    def finding_for_page(
        self,
        page_url: str,
        check: str,
        title: str,
        severity: Severity,
        category: Category,
        expected: str,
        actual: str,
        fix: str = "",
        elements: Optional[list[str]] = None,
        annotations: Optional[list[Annotation]] = None,
        occurrences: Optional[list[str]] = None,
        evidence: Optional[dict[str, Any]] = None,
        device: Optional[str] = None,
        browser: Optional[str] = None,
    ) -> Finding:
        """Scan-scope finding attached to the page where the issue was first seen.

        ``device``/``browser`` choose which capture the finding (and its screenshot)
        is attached to - a responsive defect belongs to the narrow screen, not to
        whichever profile happened to crawl the page first.
        """
        target = self._snapshot_for(page_url, device=device, browser=browser)
        device = target.device if target else (device or self.device)
        browser = target.browser if target else (browser or self.browser)
        steps = [
            f"Open {page_url} in {browser} using the {device} profile.",
            "Compare the reported value against the other pages of the site.",
        ]
        return Finding(
            title=title,
            severity=severity,
            category=category,
            page_url=page_url,
            device=device,
            browser=browser,
            steps=steps,
            expected=expected,
            actual=actual,
            suggested_fix=fix,
            check=check,
            elements=list(elements or []),
            annotations=list(annotations or []),
            screenshot=target.screenshot if target else None,
            evidence=evidence or {},
            occurrences=list(occurrences or [page_url]),
        )

    def _snapshot_for(
        self, page_url: str, device: Optional[str] = None, browser: Optional[str] = None
    ) -> Optional[PageSnapshot]:
        for candidate in [self.snapshot, *self.siblings]:
            if candidate.url != page_url:
                continue
            if device is not None and candidate.device != device:
                continue
            if browser is not None and candidate.browser != browser:
                continue
            return candidate
        return None

    def box(self, element: dict[str, Any], pad: float = 2.0, label: str = "") -> Annotation:
        """Convert a snapshot bounding box into a screenshot annotation."""
        b = element.get("box") or {}
        return Annotation(
            x=max(0.0, float(b.get("x", 0)) - pad),
            y=max(0.0, float(b.get("y", 0)) - pad),
            width=float(b.get("w", 0)) + pad * 2,
            height=float(b.get("h", 0)) + pad * 2,
            label=label or element.get("path", ""),
        )

    def boxes(self, elements: list[dict[str, Any]], limit: int = 8, label: str = "") -> list[Annotation]:
        return [self.box(e, label=label) for e in elements[:limit] if e.get("box")]


CheckFn = Callable[[CheckContext], list[Finding]]


@dataclass(frozen=True)
class CheckEntry:
    """A registered check: which module it belongs to and at what scope it runs."""

    module: str
    level: str
    fn: CheckFn

    @property
    def name(self) -> str:
        return self.module if self.level == "page" else f"{self.module}:scan"


_REGISTRY: dict[str, CheckEntry] = {}


def register_check(module: str, level: str = "page") -> Callable[[CheckFn], CheckFn]:
    """Decorator registering a check under ``module`` at page or scan scope."""
    if level not in ("page", "scan"):
        raise ValueError(f"unknown check level {level!r}")

    def wrap(fn: CheckFn) -> CheckFn:
        key = f"{module}@{level}"
        if key in _REGISTRY:
            raise ValueError(f"duplicate registration for {key}")
        _REGISTRY[key] = CheckEntry(module=module, level=level, fn=fn)
        return fn

    return wrap


def registry() -> dict[str, CheckEntry]:
    return dict(_REGISTRY)


def entries_for(config: ScanConfig, level: str) -> list[CheckEntry]:
    """Enabled checks at a scope, in ``config.check`` order."""
    ordered = [
        _REGISTRY[f"{module}@{level}"]
        for module in config.check
        if f"{module}@{level}" in _REGISTRY
    ]
    return ordered


def is_registered(module: str, level: str) -> bool:
    return f"{module}@{level}" in _REGISTRY


def run_check(name: str, ctx: CheckContext) -> list[Finding]:
    """Execute one registered check by report name (``links`` or ``seo:scan``)."""
    if ":" in name:
        module, level = name.split(":", 1)
    else:
        module, level = name, "page"
        if f"{module}@page" not in _REGISTRY and f"{module}@scan" in _REGISTRY:
            level = "scan"
    entry = _REGISTRY.get(f"{module}@{level}")
    if entry is None:
        raise KeyError(f"check {name!r} is not registered")
    return entry.fn(ctx)
