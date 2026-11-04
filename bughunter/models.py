"""Core data models for BugsFinder scans and findings."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Optional


class Severity(str, Enum):
    """Issue severity, ordered from most to least damaging."""

    CRITICAL = "Critical"
    MAJOR = "Major"
    MINOR = "Minor"
    COSMETIC = "Cosmetic"

    @property
    def rank(self) -> int:
        return {"Critical": 0, "Major": 1, "Minor": 2, "Cosmetic": 3}[self.value]

    @property
    def weight(self) -> float:
        """Score penalty applied once per distinct finding."""
        return {"Critical": 12.0, "Major": 5.0, "Minor": 2.0, "Cosmetic": 0.5}[self.value]

    @classmethod
    def from_str(cls, value: str) -> "Severity":
        normalized = value.strip().lower()
        for item in cls:
            if item.value.lower() == normalized:
                return item
        raise ValueError(f"unknown severity: {value!r}")


class Category(str, Enum):
    """Report category. Every check maps itself onto exactly one of these."""

    BUG = "Bug"
    USABILITY = "Usability"
    ACCESSIBILITY = "Accessibility"
    CONTENT = "Content"
    PERFORMANCE = "Performance"

    @classmethod
    def from_str(cls, value: str) -> "Category":
        normalized = value.strip().lower()
        for item in cls:
            if item.value.lower() == normalized:
                return item
        raise ValueError(f"unknown category: {value!r}")


SEVERITY_ORDER: tuple[Severity, ...] = (
    Severity.CRITICAL,
    Severity.MAJOR,
    Severity.MINOR,
    Severity.COSMETIC,
)

#: Checks whose result genuinely depends on the screen or the browser, so the same
#: problem on two profiles is two separate findings. Everything else - a broken link
#: or a missing meta tag is the same defect whatever the viewport - merges into one
#: finding listing the profiles it was seen on.
DEVICE_SCOPED_CHECKS = frozenset({"layout", "responsive", "interactive", "accessibility"})


def _slug(value: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned[:max_len] or "check"


@dataclass
class Annotation:
    """A rectangle to highlight on a screenshot, in full-page CSS pixel offsets."""

    x: float
    y: float
    width: float
    height: float
    label: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "x": round(self.x, 1),
            "y": round(self.y, 1),
            "width": round(self.width, 1),
            "height": round(self.height, 1),
            "label": self.label,
        }


@dataclass
class Finding:
    """A single actionable problem reported to the human reviewer."""

    title: str
    severity: Severity
    category: Category
    page_url: str
    device: str
    browser: str
    steps: list[str]
    expected: str
    actual: str
    suggested_fix: str = ""
    check: str = ""
    elements: list[str] = field(default_factory=list)
    annotations: list[Annotation] = field(default_factory=list)
    screenshot: Optional[Path] = None
    evidence: dict[str, Any] = field(default_factory=dict)
    occurrences: list[str] = field(default_factory=list)
    review_label: str = "needs-review"
    id: str = ""

    def __post_init__(self) -> None:
        if not self.occurrences:
            self.occurrences = [self.page_url]
        if not self.id:
            self.id = self.make_id()

    def make_id(self) -> str:
        digest = hashlib.sha1(self.fingerprint().encode("utf-8")).hexdigest()[:10]
        return f"BH-{_slug(self.check or self.title, 24)}-{digest}"

    def fingerprint(self) -> str:
        """Identity used to merge duplicates across pages, devices and scans.

        The page URL is excluded so the same defect on several pages collapses into
        one finding (``occurrences`` keeps the page list). Device and browser are only
        part of the identity for :data:`DEVICE_SCOPED_CHECKS`.
        """
        parts = [
            self.check or _slug(self.title),
            self.category.value,
        ]
        if self.check in DEVICE_SCOPED_CHECKS:
            parts.extend([self.browser, self.device])
        parts.extend(
            [
                _normalize_target(self.title),
                "|".join(sorted(_normalize_target(e) for e in self.elements)),
            ]
        )
        return "::".join(parts)

    @property
    def url_count(self) -> int:
        return len(set(self.occurrences))

    def defect_key(self) -> str:
        """Fingerprint without device/browser: one defect seen on two screens is one defect."""
        parts = [
            self.check or _slug(self.title),
            self.category.value,
            _normalize_target(self.title),
            "|".join(sorted(_normalize_target(e) for e in self.elements)),
        ]
        return "::".join(parts)

    @property
    def scope(self) -> dict[str, list[str]]:
        """Profiles this finding was observed on, kept in step with merges."""
        seen = self.evidence.setdefault("seen_on", {"devices": [self.device], "browsers": [self.browser]})
        return {"devices": seen["devices"], "browsers": seen["browsers"]}

    def absorb(self, other: "Finding") -> None:
        """Fold a duplicate into this finding: worst severity, widest coverage."""
        if other.severity.rank < self.severity.rank:
            self.severity = other.severity
        if len(other.actual) > len(self.actual):
            self.actual = other.actual
        if not self.expected and other.expected:
            self.expected = other.expected
        if not self.suggested_fix:
            self.suggested_fix = other.suggested_fix
        if not self.screenshot:
            self.screenshot = other.screenshot
        for page in other.occurrences:
            if page not in self.occurrences:
                self.occurrences.append(page)
        for element in other.elements:
            if element not in self.elements:
                self.elements.append(element)
        for key, values in other.scope.items():
            for value in values:
                if value and value not in self.scope[key]:
                    self.scope[key].append(value)
        self.evidence.setdefault("merged_from", []).append(other.page_url)

    def restate_scope(self) -> None:
        """Reword step 1 when the finding covers more than the capture that found it."""
        devices = [d for d in self.scope["devices"] if d]
        browsers = [b for b in self.scope["browsers"] if b]
        if len(devices) < 2 or not self.steps:
            return
        joined = " and ".join(sorted(devices, key=devices.index))
        browser = browsers[0] if browsers else "the tested browser"
        self.steps[0] = f"Open {self.page_url} in {browser} using the {joined} profiles."

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "severity": self.severity.value,
            "category": self.category.value,
            "page_url": self.page_url,
            "device": self.device,
            "browser": self.browser,
            "steps": list(self.steps),
            "expected": self.expected,
            "actual": self.actual,
            "suggested_fix": self.suggested_fix,
            "check": self.check,
            "elements": list(self.elements),
            "annotations": [a.as_dict() for a in self.annotations],
            "screenshot": str(self.screenshot) if self.screenshot else None,
            "evidence": self.evidence,
            "occurrences": list(self.occurrences),
            "review_label": self.review_label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Finding":
        return cls(
            title=data["title"],
            severity=Severity.from_str(data["severity"]),
            category=Category.from_str(data["category"]),
            page_url=data["page_url"],
            device=data.get("device", ""),
            browser=data.get("browser", ""),
            steps=list(data.get("steps", [])),
            expected=data.get("expected", ""),
            actual=data.get("actual", ""),
            suggested_fix=data.get("suggested_fix", ""),
            check=data.get("check", ""),
            elements=list(data.get("elements", [])),
            annotations=[
                Annotation(a["x"], a["y"], a["width"], a["height"], a.get("label", ""))
                for a in data.get("annotations", [])
            ],
            screenshot=Path(data["screenshot"]) if data.get("screenshot") else None,
            evidence=dict(data.get("evidence", {})),
            occurrences=list(data.get("occurrences", [])),
            review_label=data.get("review_label", "needs-review"),
            id=data.get("id", ""),
        )


def _normalize_target(value: str) -> str:
    """Collapse volatile parts of a title/selector so near-duplicates merge."""
    lowered = value.strip().lower()
    stripped = re.sub(r"\bhttps?://\S+", "<url>", lowered)
    return re.sub(r"\d+", "#", stripped)


@dataclass
class PageResult:
    """Per-page telemetry collected once per (page, device, browser) tuple."""

    url: str
    device: str
    browser: str
    status: Optional[int] = None
    load_ms: float = 0.0
    lcp_ms: Optional[float] = None
    requests: int = 0
    transferred_bytes: int = 0
    console_errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    mixed_content: list[str] = field(default_factory=list)
    screenshot: Optional[Path] = None
    window_screenshot: Optional[Path] = None
    dom: dict[str, Any] = field(default_factory=dict)
    visited_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "device": self.device,
            "browser": self.browser,
            "status": self.status,
            "load_ms": round(self.load_ms, 1),
            "lcp_ms": self.lcp_ms,
            "requests": self.requests,
            "transferred_bytes": self.transferred_bytes,
            "console_errors": list(self.console_errors),
            "failed_requests": list(self.failed_requests),
            "mixed_content": list(self.mixed_content),
            "screenshot": str(self.screenshot) if self.screenshot else None,
            "window_screenshot": str(self.window_screenshot) if self.window_screenshot else None,
        }


@dataclass
class ScanResult:
    """Everything produced by one ``engine.scan()`` run."""

    scan_id: str
    target_url: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    findings: list[Finding] = field(default_factory=list)
    pages: list[PageResult] = field(default_factory=list)
    crawled_urls: list[str] = field(default_factory=list)
    skipped_urls: list[str] = field(default_factory=list)
    devices: list[str] = field(default_factory=list)
    browsers: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    output_dir: Optional[Path] = None
    score: float = 0.0

    @property
    def duration_seconds(self) -> float:
        if not self.finished_at:
            return 0.0
        return (self.finished_at - self.started_at).total_seconds()

    def counts_by(self, attribute: str) -> dict[str, int]:
        totals: dict[str, int] = {}
        for finding in self.findings:
            key = getattr(finding, attribute)
            key = key.value if isinstance(key, Enum) else str(key)
            totals[key] = totals.get(key, 0) + 1
        return totals

    def sorted_findings(self) -> list[Finding]:
        return sorted(
            self.findings,
            key=lambda f: (f.severity.rank, f.category.value, f.page_url, f.title),
        )

    def group_by_page(self) -> dict[str, list[Finding]]:
        grouped: dict[str, list[Finding]] = {}
        for finding in self.sorted_findings():
            grouped.setdefault(finding.page_url, []).append(finding)
        return grouped

    def as_dict(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "target_url": self.target_url,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "duration_seconds": round(self.duration_seconds, 2),
            "score": round(self.score, 1),
            "counts_by_severity": self.counts_by("severity"),
            "counts_by_category": self.counts_by("category"),
            "devices": self.devices,
            "browsers": self.browsers,
            "pages_crawled": len(self.crawled_urls),
            "crawled_urls": list(self.crawled_urls),
            "skipped_urls": list(self.skipped_urls),
            "config": self.config,
            "errors": self.errors,
            "findings": [f.as_dict() for f in self.sorted_findings()],
            "pages": [p.as_dict() for p in self.pages],
        }


def merge_duplicates(findings: Iterable[Finding]) -> list[Finding]:
    """Collapse findings sharing a fingerprint into the worst-severity instance."""
    buckets: dict[str, Finding] = {}
    for finding in findings:
        key = finding.fingerprint()
        existing = buckets.get(key)
        if existing is None:
            buckets[key] = finding
            continue
        existing.absorb(finding)
    merged = list(buckets.values())
    for finding in merged:
        finding.restate_scope()
    return sorted(merged, key=lambda f: (f.severity.rank, f.title))
