"""Testbirds bug-report drafts: every field of the Testbirds "Bug Report" form, in order.

A finding becomes a draft the tester copies into the form by hand. This module never
talks to Testbirds - no submission, no login, no request to the platform. Each field
carries both a suggestion and the reason for it, because the tester has to be able to
overrule the tool and know what was lost by doing so.
"""

from __future__ import annotations

import csv
import json
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from bughunter import DISPLAY_NAME
from bughunter.config import browser_label
from bughunter.models import Finding, ScanResult, Severity

#: The seven values the Testbirds Bug Category dropdown accepts, in form order.
TESTBIRDS_CATEGORIES: tuple[str, ...] = (
    "Crash",
    "Malfunction",
    "Content issue",
    "Display Error",
    "Loading issues",
    "Spelling/Grammar",
    "Other",
)

OCCURRENCES: tuple[str, ...] = ("Once", "Sometimes", "Always")
SEVERITIES: tuple[str, ...] = ("Low", "Medium", "High", "Critical")

#: "Area - Description", exactly as the form asks for it.
TITLE_PATTERN = re.compile(r"^.{3,60} - .{5,120}$")

#: Required before a draft counts as Ready. None of them start ticked.
CONFIRMATIONS: tuple[tuple[str, str], ...] = (
    ("not_usability", "I checked this is a Bug and not a Usability issue"),
    ("not_duplicate", "I checked this is not a duplicate Bug"),
    ("title_format", "I checked my title is in the correct format"),
    ("fields_correct", "I checked I attributed the correct category, severity and occurrence level to my Bug"),
    ("screencast_checked", "I have checked whether this issue requires a screencast"),
)

#: Testbirds' U/S/R guidance as the tester quoted it. "App Crash" folds into Crash;
#: Security is left out because the category list has no such entry.
SEVERITY_MATRIX: dict[str, dict[str, str]] = {
    "Malfunction": {"Low": "R", "Medium": "S", "High": "U", "Critical": "U"},
    "Crash": {"Low": "R", "Medium": "R", "High": "S", "Critical": "U"},
    "Spelling/Grammar": {"Low": "U", "Medium": "S", "High": "R", "Critical": "R"},
    "Display Error": {"Low": "U", "Medium": "S", "High": "R", "Critical": "R"},
    "Other": {"Low": "U", "Medium": "U", "High": "U", "Critical": "S"},
}

#: The quoted matrix has no row for these two, so they borrow the nearest one and the
#: reasoning says so instead of claiming Testbirds recommended it.
MATRIX_FALLBACK: dict[str, str] = {
    "Content issue": "Other",
    "Loading issues": "Malfunction",
}

#: Categories where a still image cannot prove the defect.
SCREENCAST_CATEGORIES: frozenset[str] = frozenset({"Crash", "Malfunction", "Loading issues"})

#: Checks whose result is a property of the served page: re-running cannot change it.
DETERMINISTIC_CHECKS: frozenset[str] = frozenset(
    {"links", "content", "seo", "images", "accessibility", "responsive"}
)

#: Steps must start with an action word; these are the ones the scanner and testers use.
ACTION_WORDS: tuple[str, ...] = (
    "opened", "open", "clicked", "click", "scrolled to", "scroll to", "selected", "select",
    "typed", "type", "hovered over", "hover over", "wait for", "note", "inspect", "compare",
    "choose", "reload", "press", "try", "submitted", "tried",
)

#: What a Testbirds screenshot has to satisfy, shown next to the captures.
SCREENSHOT_RULES: tuple[str, ...] = (
    "Show the problem step by step",
    "Whole window visible",
    "No large blank areas",
    "No secondary screens",
    "Site not translated",
)

SCREENSHOT_FORMATS = (".jpeg", ".jpg", ".png", ".gif")
VIDEO_FORMATS = ("flv", "mov", "ogv", "f4v", "mp4", "avi", "wmv")
REJECTED_VIDEO_FORMATS = ("swf", "webm")

#: Wording that points at the visitor's main task.
MAIN_TASK_TOKENS = (
    "buy", "cart", "checkout", "basket", "pay", "order", "login", "sign in",
    "contact", "submit", "search", "book", "subscribe",
)

MAX_SCREENSHOTS = 10
#: A capture is only called blank when one colour covers this much of it *and* the image
#: holds no more than this many distinct colours, i.e. nothing was painted at all.
BLANK_SHARE = 0.6
BLANK_COLOURS = 12
DUPLICATE_THRESHOLD = 0.70
#: The Entry Test allows three bugs.
MAX_BUGS_PER_REPORT = 3


@dataclass
class KnownBug:
    """One row of the "Bugs submitted by other testers" export."""

    title: str
    page: str = ""
    category: str = ""
    severity: str = ""


@dataclass
class DuplicateMatch:
    """A near-duplicate against an imported bug, with the score that triggered it."""

    known: KnownBug
    score: float
    title_score: float
    page_score: float

    @property
    def percent(self) -> int:
        return round(self.score * 100)


@dataclass
class BugDraft:
    """A finding dressed as the Testbirds form, field by field, in form order."""

    finding_id: str
    scan_id: str
    page_url: str
    # 1. Bug Title
    area: str = ""
    description: str = ""
    title: str = ""
    title_valid: bool = False
    title_warning: str = ""
    step_warnings: list[str] = field(default_factory=list)
    # 2. Bug Category
    category: str = ""
    category_suggested: str = ""
    category_reason: str = ""
    # 3. Occurrence
    occurrence: str = ""
    reproduced: Optional[int] = None
    runs: Optional[int] = None
    occurrence_note: str = ""
    # 4. Severity
    severity: str = ""
    severity_reason: str = ""
    workaround_exists: bool = False
    blocks_main_task: bool = False
    # 5. Quick check
    kind: str = "needs-review"
    duplicates: list[DuplicateMatch] = field(default_factory=list)
    duplicate_acknowledged: bool = False
    # 6. Confirmation checkboxes
    confirmations: dict[str, bool] = field(
        default_factory=lambda: {key: False for key, _ in CONFIRMATIONS}
    )
    # 7-8. Steps and results
    steps: list[str] = field(default_factory=list)
    expected: str = ""
    actual: str = ""
    # 9. Screenshots
    screenshots: list[str] = field(default_factory=list)
    screenshot_warnings: list[str] = field(default_factory=list)
    # 10. Screencast
    screencast_needed: bool = False
    screencast_reason: str = ""
    screencast: str = ""
    #: Why there is no uploadable file yet, in one line.
    screencast_warning: str = ""
    # ranking and provenance
    certainty: float = 0.0
    certainty_reason: str = ""
    recommended: bool = False
    suggested_fix: str = ""
    device: str = ""
    browser: str = ""
    updated_at: str = ""

    @property
    def occurrence_text(self) -> str:
        if self.reproduced is None or not self.runs:
            return "not re-run yet"
        return f"Reproduced {self.reproduced} out of {self.runs} runs"

    @property
    def duplicate_warning(self) -> bool:
        return bool(self.duplicates)

    @property
    def worst_duplicate_percent(self) -> int:
        return max((match.percent for match in self.duplicates), default=0)

    @property
    def blockers(self) -> list[str]:
        """What still stops this draft from being called Ready."""
        missing: list[str] = []
        if self.kind == "usability":
            missing.append("Usability problem - goes in the usability notes, not the bug form")
        elif self.kind == "not-a-problem":
            missing.append("Marked as not a problem - excluded from the bug form")
        elif self.kind != "bug":
            missing.append("Quick check unanswered: is this a bug or a usability problem?")
        if not self.title_valid:
            missing.append(self.title_warning or "Title is not in the 'Area - Description' format")
        if self.category not in TESTBIRDS_CATEGORIES:
            missing.append("Pick one of the seven Testbirds categories")
        if self.occurrence not in OCCURRENCES:
            missing.append("Pick an occurrence level")
        if self.severity not in SEVERITIES:
            missing.append("Pick a severity")
        if self.duplicate_warning and not self.duplicate_acknowledged:
            missing.append(
                f"Possible duplicate ({self.worst_duplicate_percent}% similar) - confirm before submitting"
            )
        for key, label in CONFIRMATIONS:
            if not self.confirmations.get(key):
                missing.append(f"Unchecked: {label}")
        if not self.steps:
            missing.append("No steps to reproduce")
        if not self.expected or not self.actual:
            missing.append("Expected and Actual results are both required")
        if not 1 <= len(self.screenshots) <= MAX_SCREENSHOTS:
            missing.append("Between 1 and 10 screenshots are required")
        if self.screencast_needed and not self.screencast:
            missing.append(f"Screencast required: {self.screencast_reason}")
        return missing

    @property
    def ready(self) -> bool:
        return not self.blockers

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BugDraft":
        names = {f.name for f in cls.__dataclass_fields__.values()} - {"duplicates"}
        draft = cls(**{key: value for key, value in data.items() if key in names})
        draft.duplicates = [_duplicate_from(item) for item in data.get("duplicates", [])]
        flags = {key: False for key, _ in CONFIRMATIONS}
        flags.update(data.get("confirmations") or {})
        draft.confirmations = flags
        return draft


def _duplicate_from(payload: Any) -> DuplicateMatch:
    known = payload.get("known") or {}
    return DuplicateMatch(
        known=KnownBug(
            title=str(known.get("title", "")),
            page=str(known.get("page", "")),
            category=str(known.get("category", "")),
            severity=str(known.get("severity", "")),
        ),
        score=float(payload.get("score", 0.0)),
        title_score=float(payload.get("title_score", 0.0)),
        page_score=float(payload.get("page_score", 0.0)),
    )


# --- field 1: Bug Title ---------------------------------------------------------


def page_area(url: str) -> str:
    """Name the page from its path: ``/contact-us`` becomes "Contact Us page"."""
    segments = [part for part in urlsplit(url).path.split("/") if part]
    if not segments:
        return "Home page"
    stem = re.sub(r"\.(html?|php|aspx?)$", "", segments[-1], flags=re.I)
    words = [word for word in re.split(r"[-_]+", stem) if word]
    if not words or words[0].isdigit():
        return f"{segments[-1]} page"
    titled = " ".join(word.upper() if len(word) <= 2 else word.capitalize() for word in words)
    return f"{titled} page"


def suggest_area(finding: Finding) -> str:
    """Where the bug happened, in the words a tester would type."""
    haystack = " ".join([finding.title, finding.actual, *finding.elements, *finding.steps]).lower()
    evidence = finding.evidence or {}
    if finding.check == "interactive":
        label = str(evidence.get("label") or evidence.get("control") or "").strip()
        if label:
            kind = "filter" if "filter" in haystack or evidence.get("kind") == "select" else "tab"
            return f"{label} {kind}"
    if "nav" in haystack or "menu" in haystack:
        return "Navigation Menu"
    return page_area(finding.page_url)


def suggest_description(finding: Finding) -> str:
    """The actual result, shortened to the single fact being reported."""
    text = re.sub(r"\s+", " ", (finding.actual or finding.title).strip())
    first = re.split(r"(?<=[.;]) +", text)[0].strip(" .;")
    if len(first) < 5:
        first = finding.title.strip(" .")
    return first[:120]


def build_title(area: str, description: str) -> str:
    return f"{area.strip(' -')} - {description.strip(' -')}"


def validate_title(title: str) -> tuple[bool, str]:
    """``(ok, warning)`` against the "Area - Description" rule."""
    if TITLE_PATTERN.match(title):
        return True, ""
    if " - " not in title:
        return False, "Title must be 'Area - Description' - that separator is missing"
    area, _, description = title.partition(" - ")
    if not 3 <= len(area) <= 60:
        return False, f"Area must be 3-60 characters, this one is {len(area)}"
    if not 5 <= len(description) <= 120:
        return False, f"Description must be 5-120 characters, this one is {len(description)}"
    return False, "Title does not match ^.{3,60} - .{5,120}$"


def validate_steps(steps: list[str]) -> list[str]:
    """Warn about any step that does not start with an action word."""
    warnings: list[str] = []
    for number, step in enumerate(steps, start=1):
        text = step.strip()
        if not text:
            warnings.append(f"Step {number} is empty")
            continue
        lowered = text.lower()
        if not any(lowered.startswith(word) for word in ACTION_WORDS):
            warnings.append(f"Step {number} does not start with an action word: {text[:48]}")
    return warnings


# --- field 2: Bug Category ------------------------------------------------------


def suggest_category(finding: Finding) -> tuple[str, str]:
    """Guess the Testbirds category from the check that produced the finding."""
    evidence = finding.evidence or {}
    haystack = " ".join([finding.title, finding.actual]).lower()
    status = evidence.get("status")

    if finding.check == "links":
        if isinstance(status, int) and status >= 500:
            return "Crash", f"The link answers HTTP {status}, so the target page fails outright."
        if isinstance(status, int) and status >= 400:
            return "Malfunction", f"The link answers HTTP {status} instead of opening its target."
        if "redirect" in haystack or "chain" in evidence or "final_url" in evidence:
            return "Malfunction", "The link lands somewhere other than where its label says."
        return "Malfunction", "A hyperlink does not reach its target."
    if finding.check == "console":
        if finding.severity is Severity.CRITICAL or "crash" in haystack:
            return "Crash", "An uncaught error takes part of the page down."
        return "Malfunction", "A script error stops part of the page from working."
    if finding.check == "performance":
        load_ms = evidence.get("load_ms") or 0
        if isinstance(load_ms, (int, float)) and load_ms > 15_000:
            return "Loading issues", f"The page took {load_ms / 1000:.1f} s to load, over the 15 s limit."
        return "Loading issues", "Content takes longer than it should to appear."
    if finding.check == "content":
        if evidence.get("found") or "spelling" in haystack or "grammar" in haystack:
            return "Spelling/Grammar", "The copy contains a word or sentence that is wrong."
        return "Content issue", "Copy is missing, placeholder or unreadable."
    if finding.check == "images":
        return "Content issue", "An image is missing or fails to load."
    if finding.check in ("layout", "responsive"):
        return "Display Error", "Content overlaps, is mis-aligned or is cut off at this size."
    if finding.check == "accessibility":
        return "Other", "An accessibility rule fails; the category list has no row for it."
    if finding.check == "seo":
        return "Content issue", "Page metadata is missing or duplicated across pages."
    if finding.check == "interactive":
        return "Malfunction", "A control does nothing, or does the wrong thing when used."
    return "Other", "None of the six specific categories describes this."


# --- field 3: Occurrence --------------------------------------------------------


def occurrence_from_runs(reproduced: int, runs: int) -> str:
    """1 of 5 = Once, 2-4 of 5 = Sometimes, 5 of 5 = Always."""
    if reproduced <= 1:
        return "Once"
    if reproduced >= runs:
        return "Always"
    return "Sometimes"


def suggest_occurrence(finding: Finding) -> tuple[str, str]:
    """What to pre-fill before anyone has re-run anything."""
    if finding.check in DETERMINISTIC_CHECKS:
        return "Always", "Static defect in the served page, so the 5-run check is optional here."
    return "", "Timing or interaction dependent - run the 5 re-checks to set this."


# --- field 4: Severity ----------------------------------------------------------


def severity_suggestion(
    category: str, finding: Finding, workaround_exists: bool = False, blocks_main_task: bool = False
) -> tuple[str, str]:
    """``(severity, reasoning)`` - the matrix cell plus the impact adjustment."""
    borrowed = ""
    matrix_category = category if category in SEVERITY_MATRIX else MATRIX_FALLBACK.get(category, "Other")
    if matrix_category != category:
        borrowed = (
            f" {category} has no row in the matrix you quoted, so the {matrix_category} row was used."
        )
    matrix = SEVERITY_MATRIX[matrix_category]

    if finding.severity in (Severity.CRITICAL, Severity.MAJOR):
        choice = "Critical" if finding.severity is Severity.CRITICAL else "High"
        if matrix[choice] == "R":
            choice = next(name for name in ("High", "Medium", "Low") if matrix[name] != "R")
    else:
        choice = next((name for name in ("Low", "Medium") if matrix[name] == "U"), "Low")

    notes: list[str] = []
    if blocks_main_task and choice != "Critical":
        choice = SEVERITIES[min(SEVERITIES.index(choice) + 1, len(SEVERITIES) - 1)]
        notes.append("it blocks the visitor's main task")
    if workaround_exists and choice in ("High", "Critical"):
        choice = SEVERITIES[max(SEVERITIES.index(choice) - 1, 0)]
        notes.append("the same information is reachable another way")

    usage = {"U": "usually", "S": "sometimes", "R": "rarely"}[matrix[choice]]
    reason = (
        f"{category} with a {finding.severity.value} finding lands in the '{matrix[choice]}' cell: "
        f"{choice} is {usage} used there"
    )
    if notes:
        reason += ", adjusted because " + " and ".join(notes)
    return choice, reason.rstrip(".") + "." + borrowed


#: Shown in the report where an occurrence has not been measured by re-running.
OCCURRENCE_UNMEASURED = "not measured"


def fields_for(finding: Finding) -> dict[str, str]:
    """The three Testbirds choice-lists this finding maps to, each with its reason.

    The scanner's own scale (Critical/Major/Minor/Cosmetic, and the check name) stays
    what it is: these are the labels of the form a tester fills in, suggested from the
    same evidence so the report and a draft can never disagree.
    """
    category, category_reason = suggest_category(finding)
    occurrence, occurrence_note = suggest_occurrence(finding)
    # the same inputs draft_for uses, or the report and a draft would suggest two numbers
    severity, severity_reason = severity_suggestion(category, finding, False, blocks_task(finding))
    return {
        "category": category,
        "category_reason": category_reason,
        "occurrence": occurrence or OCCURRENCE_UNMEASURED,
        "occurrence_reason": occurrence_note,
        "severity": severity,
        "severity_reason": severity_reason,
    }


def blocks_task(finding: Finding) -> bool:
    """Does the wording point at buying, logging in, contacting or searching?"""
    haystack = " ".join([finding.title, finding.actual, finding.page_url, *finding.elements]).lower()
    return any(token in haystack for token in MAIN_TASK_TOKENS)


# --- field 5: quick check -------------------------------------------------------


def load_known_bugs(path: Path | str) -> list[KnownBug]:
    """Read the CSV copied out of the "Bugs submitted by other testers" tab."""
    rows: list[KnownBug] = []
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            cells = {
                (key or "").strip().lower(): (value or "").strip()
                for key, value in row.items()
            }
            title = (
                cells.get("title") or cells.get("bug title") or cells.get("summary")
                or cells.get("name") or ""
            )
            if not title:
                continue
            rows.append(
                KnownBug(
                    title=title,
                    page=cells.get("page") or cells.get("url") or cells.get("page url") or "",
                    category=cells.get("category", ""),
                    severity=cells.get("severity", ""),
                )
            )
    return rows


def _normalize(value: str) -> str:
    lowered = (value or "").strip().lower()
    stripped = re.sub(r"\bhttps?://[a-z0-9.-]+", "", lowered)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", stripped))


def _similarity(left: str, right: str) -> float:
    return SequenceMatcher(None, _normalize(left), _normalize(right)).ratio()


def _page_similarity(left: str, right: str) -> float:
    """Compare paths, not hosts: the same page in two scans is the same page."""
    if not left or not right:
        return 0.0
    first = urlsplit(left).path.strip("/")
    second = urlsplit(right).path.strip("/")
    if first == second:
        return 1.0
    return _similarity(first.replace("/", " "), second.replace("/", " "))


def find_duplicates(
    title: str,
    page_url: str,
    known: Iterable[KnownBug],
    threshold: float = DUPLICATE_THRESHOLD,
) -> list[DuplicateMatch]:
    """Fuzzy-match a draft against the imported bugs, closest match first."""
    matches: list[DuplicateMatch] = []
    for item in known:
        title_score = _similarity(title, item.title)
        page_score = _page_similarity(page_url, item.page) if item.page else 0.0
        score = title_score if not item.page else 0.7 * title_score + 0.3 * page_score
        if score >= threshold:
            matches.append(
                DuplicateMatch(
                    known=item,
                    score=round(score, 3),
                    title_score=round(title_score, 3),
                    page_score=round(page_score, 3),
                )
            )
    return sorted(matches, key=lambda match: match.score, reverse=True)


# --- field 9: screenshots -------------------------------------------------------


def collect_screenshots(
    finding: Finding, result: ScanResult, out_dir: Path, limit: int = MAX_SCREENSHOTS
) -> tuple[list[str], list[str]]:
    """Copy the annotated capture plus one page capture per affected profile.

    Returns the file names relative to ``out_dir`` and warnings about what was copied.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    candidates: list[tuple[str, Path]] = []
    if finding.screenshot and Path(finding.screenshot).is_file():
        candidates.append(("annotated", Path(finding.screenshot)))
    affected = set(finding.occurrences)
    for page in result.pages:
        if page.url in affected and page.screenshot and Path(page.screenshot).is_file():
            candidates.append((f"{page.device}-{browser_label(page.browser)}", Path(page.screenshot)))

    names: list[str] = []
    warnings: list[str] = []
    seen: set[Path] = set()
    for label, source in candidates:
        if source in seen or len(names) >= limit:
            continue
        seen.add(source)
        suffix = source.suffix.lower() if source.suffix.lower() in SCREENSHOT_FORMATS else ".png"
        name = f"{len(names) + 1:02d}-{_slug_label(label)}{suffix}"
        shutil.copyfile(source, out_dir / name)
        names.append(name)
        ratio = looks_blank(out_dir / name)
        if ratio is not None:
            warnings.append(f"{name} is {round(ratio * 100)}% one flat colour - a large blank area")
    if not names:
        warnings.append("No screenshot was captured for this finding")
    return names, warnings


def _slug_label(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:28] or "capture"


def looks_blank(path: Path) -> Optional[float]:
    """The dominant colour's share, when a capture holds nothing but that colour.

    ``None`` means there is something to see: a page that happens to be white still
    covers most of its capture with one colour, but it carries text, links and images,
    so it is not the unpainted window this warns about. Also ``None`` when the file
    could not be read.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - pillow is a declared dependency
        return None
    try:
        with Image.open(path) as image:
            thumb = image.convert("RGB").copy()
            thumb.thumbnail((160, 160))
            counts = thumb.getcolors(maxcolors=160 * 160 + 1)
    except Exception:
        return None
    if not counts or len(counts) > BLANK_COLOURS:
        return None
    share = max(counts)[0] / float(thumb.width * thumb.height)
    return share if share > BLANK_SHARE else None


# --- field 10: screencast -------------------------------------------------------


def screencast_requirement(finding: Finding, category: str) -> tuple[bool, str]:
    """Testbirds wants a moving picture for these cases."""
    haystack = " ".join([finding.title, finding.actual]).lower()
    if category in SCREENCAST_CATEGORIES:
        return True, f"{category} cannot be proven with a still image."
    if any(word in haystack for word in ("video", "audio", "sound")):
        return True, "Playing media has to be seen and heard, not screenshotted."
    if finding.check == "interactive":
        return True, "The control's behaviour only shows while it is being used."
    if finding.check == "responsive":
        return False, "Two screenshots at two widths show the whole defect."
    return False, "A screenshot of the page shows everything a reviewer needs."


# --- ranking --------------------------------------------------------------------


def certainty_of(finding: Finding) -> tuple[float, str]:
    """How sure the tool is that this is a real defect - it drives the top-3 ranking."""
    evidence = finding.evidence or {}
    status = evidence.get("status")
    if isinstance(status, int) and status >= 400:
        return 0.95, f"Hard evidence: the server answered HTTP {status}."
    if finding.check == "console" and evidence.get("error"):
        return 0.85, "A script error was printed with its message."
    if finding.check == "accessibility":
        return 0.8, "axe-core reported the rule violation directly."
    if finding.check in DETERMINISTIC_CHECKS:
        return 0.75, "Read straight from the served page."
    if finding.check == "performance":
        return 0.55, "Timing measured once; it can move between runs."
    if finding.check in ("layout", "responsive"):
        return 0.6, "Measured from element boxes, but rendering differs between machines."
    if finding.check == "interactive":
        return 0.5, "The tool activated the control once; a human should confirm."
    return 0.45, "Text-based guess; needs a human reading."


def _scanner_rank(severity: str) -> int:
    return {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}.get(severity, 4)


def rank(drafts: list[BugDraft], max_bugs: int = MAX_BUGS_PER_REPORT) -> list[BugDraft]:
    """Order by certainty then severity and mark at most ``max_bugs`` to submit.

    A draft the tester has not labelled yet still counts as a candidate - the Entry
    Test allows three bugs, so the three best-evidenced defects are named up front.
    Known usability problems and non-issues never are.
    """
    ordered = sorted(
        drafts, key=lambda draft: (-draft.certainty, _scanner_rank(draft.severity), draft.finding_id)
    )
    picked = 0
    for draft in ordered:
        draft.recommended = bool(draft.kind in ("bug", "needs-review") and picked < max_bugs)
        picked += 1 if draft.recommended else 0
    return ordered


def split_kinds(drafts: Iterable[BugDraft]) -> dict[str, list[BugDraft]]:
    """Bugs for the form, usability problems for the notes, the rest parked."""
    buckets: dict[str, list[BugDraft]] = {
        "bug": [], "usability": [], "not-a-problem": [], "needs-review": []
    }
    for draft in drafts:
        buckets.setdefault(draft.kind, []).append(draft)
    return buckets


# --- building and writing -------------------------------------------------------


def draft_for(
    finding: Finding, result: ScanResult, known_bugs: Iterable[KnownBug] = ()
) -> BugDraft:
    """Build the form-shaped draft for one finding, suggestions included."""
    area = suggest_area(finding)
    description = suggest_description(finding)
    title = build_title(area, description)
    ok, warning = validate_title(title)
    category, category_reason = suggest_category(finding)
    blocked = blocks_task(finding)
    severity, severity_reason = severity_suggestion(category, finding, False, blocked)
    occurrence, occurrence_note = suggest_occurrence(finding)
    needed, reason = screencast_requirement(finding, category)
    certainty, certainty_reason = certainty_of(finding)
    known = list(known_bugs)
    return BugDraft(
        finding_id=finding.id,
        scan_id=result.scan_id,
        page_url=finding.page_url,
        area=area,
        description=description,
        title=title,
        title_valid=ok,
        title_warning=warning,
        step_warnings=validate_steps(list(finding.steps)),
        category=category,
        category_suggested=category,
        category_reason=category_reason,
        occurrence=occurrence,
        occurrence_note=occurrence_note,
        severity=severity,
        severity_reason=severity_reason,
        blocks_main_task=blocked,
        kind=finding.review_label,
        duplicates=find_duplicates(title, finding.page_url, known) if known else [],
        steps=list(finding.steps),
        expected=finding.expected,
        actual=finding.actual,
        screencast_needed=needed,
        screencast_reason=reason,
        certainty=certainty,
        certainty_reason=certainty_reason,
        suggested_fix=finding.suggested_fix,
        device=finding.device,
        browser=finding.browser,
        updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def drafts_for(
    result: ScanResult, known_bugs: Iterable[KnownBug] = (), max_bugs: int = MAX_BUGS_PER_REPORT
) -> list[BugDraft]:
    """One draft per finding, ranked, with the top picks marked."""
    known = list(known_bugs)
    return rank([draft_for(finding, result, known) for finding in result.findings], max_bugs)


def refresh_title(draft: BugDraft) -> BugDraft:
    """Re-derive the title and its validation after an edit."""
    draft.title = build_title(draft.area, draft.description)
    draft.title_valid, draft.title_warning = validate_title(draft.title)
    draft.step_warnings = validate_steps(draft.steps)
    return draft


def render_markdown(draft: BugDraft, result: ScanResult) -> str:
    """The field-by-field sheet the tester copies from."""
    lines = [
        f"# Bug Title",
        "",
        draft.title,
        "",
        f"- Format check: {'ok' if draft.title_valid else 'WRONG - ' + draft.title_warning}",
        f"- Area: {draft.area}",
        f"- Description: {draft.description}",
        "",
        "## Bug Category",
        "",
        draft.category or "(not set)",
        f"- Suggested by the scanner: {draft.category_suggested}",
        f"- Why: {draft.category_reason}",
        "",
        "## Occurrence",
        "",
        draft.occurrence or "(not set)",
        f"- {draft.occurrence_text}",
    ]
    if draft.occurrence_note:
        lines.append(f"- Why: {draft.occurrence_note}")
    lines += [
        "",
        "## Severity",
        "",
        draft.severity or "(not set)",
        f"- Why: {draft.severity_reason}",
        "- Note: check the Testbirds guide 'What severity should I give my Bug?'.",
        f"- Workaround exists: {'yes' if draft.workaround_exists else 'no'}"
        f" | Blocks the main task: {'yes' if draft.blocks_main_task else 'no'}",
        "",
        "## Quick check",
        "",
        f"- Bug or usability problem? **{draft.kind}**",
        "- Duplicate check: "
        + (
            "no match above 70%"
            if not draft.duplicates
            else "; ".join(
                f"{match.percent}% similar to '{match.known.title}'" for match in draft.duplicates
            )
        ),
        f"- Confirmed not a duplicate: {'yes' if draft.duplicate_acknowledged else 'no'}",
        "",
        "## Confirmation checkboxes",
        "",
    ]
    for key, label in CONFIRMATIONS:
        lines.append(f"- [{'x' if draft.confirmations.get(key) else ' '}] {label}")
    lines += ["", "## Steps that led to the Bug", ""]
    for number, step in enumerate(draft.steps, start=1):
        lines.append(f"{number}. {step}")
    for warning in draft.step_warnings:
        lines.append(f"- warning: {warning}")
    lines += [
        "",
        "## Expected Result",
        "",
        draft.expected or "(empty)",
        "",
        "## Actual Result",
        "",
        draft.actual or "(empty)",
        "",
        "## Screenshots",
        "",
    ]
    for rule in SCREENSHOT_RULES:
        lines.append(f"- rule: {rule}")
    lines.append("")
    if draft.screenshots:
        lines += [f"- {name}" for name in draft.screenshots]
    else:
        lines.append("- none attached yet")
    lines += [f"- warning: {warning}" for warning in draft.screenshot_warnings]
    lines += [
        "",
        "## Screencast",
        "",
        f"- Screencast needed: {'yes' if draft.screencast_needed else 'no'} - {draft.screencast_reason}",
        f"- File: {draft.screencast or 'not recorded'}",
    ]
    if draft.screencast_warning:
        lines.append(f"- Not uploadable yet: {draft.screencast_warning}")
    lines += [
        f"- Accepted formats: {', '.join(VIDEO_FORMATS)} (not {', '.join(REJECTED_VIDEO_FORMATS)})",
        "",
        "## Ready to submit?",
        "",
        "Yes." if draft.ready else "\n".join(f"- {blocker}" for blocker in draft.blockers),
        f"- Recommended to submit: {'yes' if draft.recommended else 'no'}"
        f" (certainty {draft.certainty:.2f} - {draft.certainty_reason})",
        "",
        "---",
        "",
        f"Source finding `{draft.finding_id}` in scan `{draft.scan_id}` ({result.target_url}),"
        f" page {draft.page_url}, seen on {draft.device}/{browser_label(draft.browser)}.",
        f"Prepared by {DISPLAY_NAME}. Copy each field into the Testbirds form by hand -"
        " this tool never submits anything to Testbirds.",
    ]
    return "\n".join(lines) + "\n"


def render_usability_notes(drafts: Iterable[BugDraft], result: ScanResult) -> str:
    """Usability problems are not bugs; they get their own list to hand over separately."""
    lines = [
        f"# Usability notes - scan {result.scan_id}",
        "",
        "These are **not** Testbirds bug reports. The bug form is for defects; a usability",
        "problem is something that works but is awkward for visitors, so it is listed here.",
        "",
    ]
    notes = [draft for draft in drafts if draft.kind == "usability"]
    if not notes:
        lines.append("Nothing marked as a usability problem.")
    for draft in notes:
        lines += [
            f"## {draft.title}",
            "",
            f"- Page: {draft.page_url}",
            f"- What a visitor has to do: {draft.actual}",
            f"- Would be better: {draft.expected}",
            f"- Suggested improvement: {draft.suggested_fix or '-'}",
            "",
        ]
    return "\n".join(lines) + "\n"


def write_draft(draft: BugDraft, result: ScanResult, folder: Path) -> list[Path]:
    """Write one draft's ``bug_<id>.md`` and ``bug_<id>.json``; its captures stay put.

    Split out of :func:`write_draft_files` so a live re-run can rewrite the two text
    files without re-collecting - and clobbering - the screenshots already there.
    """
    folder.mkdir(parents=True, exist_ok=True)
    markdown = folder / f"bug_{draft.finding_id}.md"
    markdown.write_text(render_markdown(draft, result), encoding="utf-8")
    payload = folder / f"bug_{draft.finding_id}.json"
    payload.write_text(json.dumps(draft.as_dict(), indent=2, default=str), encoding="utf-8")
    return [markdown, payload]


def draft_folder(result: ScanResult, finding_id: str, out_dir: Optional[Path] = None) -> Path:
    """``<report folder>/testbirds/bug_<id>`` - where one bug's files live."""
    root = Path(out_dir) if out_dir else (result.output_dir or Path("reports") / result.scan_id)
    return root / "testbirds" / f"bug_{finding_id}"


def attach_scan_screenshots(
    draft: BugDraft, finding: Finding, result: ScanResult, folder: Path
) -> BugDraft:
    """Field 9 from what the scan already took - but only when the draft has nothing.

    A capture from ``bughunter testbirds captures``, or one the tester typed by hand,
    is never overwritten by re-collecting.
    """
    if draft.screenshots:
        return draft
    names, warnings = collect_screenshots(finding, result, folder / "screenshots")
    draft.screenshots = [f"screenshots/{name}" for name in names]
    draft.screenshot_warnings = warnings
    return draft


def write_draft_files(
    drafts: Iterable[BugDraft], result: ScanResult, out_dir: Optional[Path] = None
) -> dict[str, list[Path]]:
    """Write ``bug_<id>.md`` and ``bug_<id>.json`` per bug, plus its screenshots folder.

    A usability problem or a finding the tester cleared is not a bug, so it gets no bug
    folder at all; it is only ever listed in ``usability_notes.md``.
    """
    items = list(drafts)
    written: dict[str, list[Path]] = {"md": [], "json": [], "screenshot": [], "notes": []}
    for draft in items:
        if draft.kind in ("usability", "not-a-problem"):
            continue
        folder = draft_folder(result, draft.finding_id, out_dir)
        finding = _finding_of(result, draft.finding_id)
        if finding is not None:
            attach_scan_screenshots(draft, finding, result, folder)
        paths = write_draft(draft, result, folder)
        written["md"].append(paths[0])
        written["json"].append(paths[1])
        if (folder / "screenshots").is_dir():
            written["screenshot"].extend(sorted((folder / "screenshots").iterdir()))
    notes = draft_folder(result, "_", out_dir).parent / "usability_notes.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text(render_usability_notes(items, result), encoding="utf-8")
    written["notes"].append(notes)
    return written


def _finding_of(result: ScanResult, finding_id: str) -> Optional[Finding]:
    for finding in result.findings:
        if finding.id == finding_id:
            return finding
    return None
