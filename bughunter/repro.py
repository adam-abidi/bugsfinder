"""Reproduction runs behind Testbirds fields 3 (Occurrence), 9 (Screenshots) and 10 (Screencast).

Three jobs need a live browser rather than the stored scan:

* re-open the page N times and replay the check that made the finding, to answer
  "Reproduced X out of N runs" instead of guessing Once/Sometimes/Always,
* capture the visible window at each profile so the form gets 1-10 usable images,
* record a screencast and convert it to a container Testbirds accepts.

Only the site under test is contacted, at the polite rate the scan config enforces. No
form is filled, no credentials used, and no element is activated that the polite-mode
guard rejects. Nothing here talks to Testbirds.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from playwright.sync_api import Error as PlaywrightError

from bughunter.browser import Session, TrackedPage, is_unsafe_interaction
from bughunter.checks import run_check
from bughunter.checks.base import CheckContext, PageSnapshot, build_snapshot_script, is_registered
from bughunter.checks.links import PROBE_KEY as LinkProbeKey
from bughunter.checks.links import LinkProbe
from bughunter.config import ScanConfig, browser_label
from bughunter.crawler import RobotsCache
from bughunter.models import Finding
from bughunter.progress import get_logger
from bughunter.testbirds import (
    MAX_SCREENSHOTS,
    BugDraft,
    looks_blank,
    occurrence_from_runs,
    screencast_requirement,
)

SNAPSHOT_SCRIPT = build_snapshot_script()

#: The Testbirds instruction: "Re-run the reproduction steps 5 times".
DEFAULT_RUNS = 5
#: A hand held on the finished page so the reviewer sees the state, not a blur.
HOLD_MS = 1_500
#: How many times the recording touches a control - enough to show the defect.
MAX_VIDEO_ACTIONS = 3
#: Containers the platform takes, minus the ones Playwright can produce.
ACCEPTED_VIDEO_FORMATS = ("flv", "mov", "ogv", "f4v", "mp4", "avi", "wmv")
#: .swf is dead and .webm is what Playwright records; neither may be handed over as final.
REJECTED_VIDEO_FORMATS = ("swf", "webm")

NO_WINDOW_NOTE = (
    "No live browser window could be photographed - headless, or the window would not "
    "paint - so this is the page viewport at the profile's own size and it has no address "
    "bar. Retake a full-screen capture by hand if the form has to show it."
)

log = get_logger()


# --- replay primitives ----------------------------------------------------------


def _module_of(check: str) -> str:
    """``"seo:scan"`` and ``"seo"`` both mean the ``seo`` module."""
    return (check or "").split(":", 1)[0]


def _levels_of(module: str) -> list[str]:
    """Scopes the module is registered at; page-level first, as the scan runs it."""
    return [level for level in ("page", "scan") if is_registered(module, level)]


def _matches(finding: Finding, candidate: Finding) -> bool:
    """Same defect, same profile - the identity the engine merges duplicates with."""
    return finding.fingerprint() == candidate.fingerprint() or (
        finding.defect_key() == candidate.defect_key()
        and candidate.check == finding.check
    )


@dataclass
class ReproRun:
    """One replay of the finding's own check on the recorded profile."""

    index: int
    reproduced: bool
    note: str = ""
    screenshot: str = ""


@dataclass
class OccurrenceMeasurement:
    """``Reproduced X out of N runs`` plus what happened on each run."""

    finding_id: str
    url: str
    attempts: list[ReproRun] = field(default_factory=list)
    occurrence: str = ""
    note: str = ""

    @property
    def reproduced(self) -> int:
        return sum(1 for attempt in self.attempts if attempt.reproduced)

    @property
    def total(self) -> int:
        return len(self.attempts)

    @property
    def measured(self) -> bool:
        return self.total > 0

    @property
    def text(self) -> str:
        if not self.measured:
            return self.note or "not re-run yet"
        return f"Reproduced {self.reproduced} out of {self.total} runs"


@contextmanager
def _profile(
    session: Session, config: ScanConfig, engine: str, device: str
) -> Iterator[TrackedPage]:
    """A fresh context per replay: new cache, new cookies, same profile."""
    context = session.new_context(engine, device)
    tracked = TrackedPage(context, engine, device, int(config.page_timeout_s * 1000))
    try:
        yield tracked
    finally:
        tracked.close()
        context.close()


def _snapshot(
    tracked: TrackedPage,
    session: Session,
    url: str,
    engine: str,
    device: str,
    config: ScanConfig,
) -> PageSnapshot:
    """Load one page and collect what a check needs from it."""
    telemetry = tracked.navigate(url, session.throttle)
    tracked.settle(config.navigation_wait_ms)
    dom = tracked.evaluate(SNAPSHOT_SCRIPT) or {}
    return PageSnapshot(
        url=dom.get("url") or tracked.page.url or url,
        device=device,
        browser=engine,
        dom=dom,
        status=telemetry.status,
        load_ms=telemetry.load_ms,
        lcp_ms=telemetry.lcp_ms,
        requests=telemetry.network.requests,
        transferred_bytes=telemetry.network.transferred_bytes,
        console_errors=list(telemetry.console_errors),
        page_errors=list(telemetry.page_errors),
        failed_requests=list(telemetry.failed_requests),
        mixed_content=list(telemetry.mixed_content),
        response_chain=list(telemetry.response_chain),
        evaluate_failures=list(telemetry.evaluate_failures),
    )


# --- field 3: occurrence --------------------------------------------------------


def measure_occurrence(
    config: ScanConfig,
    finding: Finding,
    *,
    runs: int = DEFAULT_RUNS,
    engine: Optional[str] = None,
    devices: Optional[Sequence[str]] = None,
    companion_urls: Sequence[str] = (),
    out_dir: Optional[Path] = None,
    capture_shots: bool = False,
    headless: bool = True,
) -> OccurrenceMeasurement:
    """Re-open the page ``runs`` times and replay the check that found it.

    A run counts as reproduced when the replayed check emits a finding with the same
    fingerprint. Scan-scope checks (the cross-page ones) need the neighbouring pages,
    so pass ``companion_urls`` from the original crawl; without them the level is
    skipped and the note says so instead of inventing a count.
    """
    if runs < 1:
        raise ValueError("runs must be at least 1")
    module = _module_of(finding.check)
    measurement = OccurrenceMeasurement(finding_id=finding.id, url=finding.page_url)
    if not module or not _levels_of(module):
        measurement.note = f"No check to replay for {finding.check!r} - set the occurrence by hand."
        return measurement

    engine = engine or finding.browser or config.browsers[0]
    profiles = list(devices) if devices else _default_profiles(config, module, finding)
    companions = [url for url in dict.fromkeys(companion_urls) if url != finding.page_url]
    levels = _levels_of(module)
    partial_note = ""
    if "scan" in levels and not companions and len(profiles) < 2:
        levels = [level for level in levels if level != "scan"]
        partial_note = (
            "The cross-page part of the check could not be replayed "
            f"({len(companions)} other page(s), {len(profiles)} profile(s))."
        )
        if not levels:
            measurement.note = (
                "Cross-page check: the replay needs the pages or profiles it compared, "
                "and this scan left none on disk. Set the occurrence by hand."
            )
            return measurement

    page_urls = [finding.page_url] + (companions if "scan" in levels else [])
    session_config = replace(config, headless=headless)
    robots = RobotsCache(config)
    log.info(
        "replaying %s on %s / %s x%d", finding.check, engine, "+".join(profiles), runs
    )
    with Session(session_config) as session:
        for index in range(1, runs + 1):
            try:
                attempt = _one_run(
                    session,
                    session_config,
                    finding,
                    module,
                    levels,
                    engine,
                    profiles,
                    page_urls,
                    index,
                    out_dir,
                    capture_shots,
                    robots,
                )
            except PlaywrightError as error:
                attempt = ReproRun(
                    index=index, reproduced=False,
                    note=f"browser error: {str(error).splitlines()[0]}"[:160],
                )
            except Exception as error:  # a check blowing up is a result, not a crash
                attempt = ReproRun(
                    index=index, reproduced=False,
                    note=f"{type(error).__name__}: {str(error).splitlines()[0]}"[:160],
                )
            measurement.attempts.append(attempt)
            log.debug("run %d: %s (%s)", index, attempt.reproduced, attempt.note)

    measurement.occurrence = occurrence_from_runs(measurement.reproduced, measurement.total)
    summary = (
        f"Replayed the {' + '.join(f'{module}:{level}' for level in levels)} check "
        f"{measurement.total} time(s) on {browser_label(engine)} / {' + '.join(profiles)}."
    )
    if measurement.reproduced == 0:
        # "Once" would claim a sighting the re-runs never produced
        measurement.occurrence = ""
        summary += (
            f" It did not come back in {measurement.total} re-run(s), so the occurrence "
            "stays the tester's call."
        )
    measurement.note = f"{partial_note} {summary}".strip() if partial_note else summary
    return measurement


def _default_profiles(config: ScanConfig, module: str, finding: Finding) -> list[str]:
    """The recorded profile - all of them when the check only exists at scan scope."""
    recorded = finding.device or config.devices[0]
    if is_registered(module, "scan") and not is_registered(module, "page"):
        return [device for device in config.devices if device] or [recorded]
    return [recorded]


def _one_run(
    session: Session,
    config: ScanConfig,
    finding: Finding,
    module: str,
    levels: Sequence[str],
    engine: str,
    profiles: Sequence[str],
    page_urls: Sequence[str],
    index: int,
    out_dir: Optional[Path],
    capture_shots: bool,
    robots: RobotsCache,
) -> ReproRun:
    """One replay: open every page the check needs, then run it at each scope."""
    snapshots: list[PageSnapshot] = []
    attempt = ReproRun(index=index, reproduced=False)
    for device in profiles:
        for position, url in enumerate(page_urls):
            with _profile(session, config, engine, device) as tracked:
                snapshot = _snapshot(tracked, session, url, engine, device, config)
                if position == 0 and device == profiles[0]:
                    if capture_shots and out_dir is not None:
                        captured = tracked.screenshot(Path(out_dir) / f"run-{index:02d}.png", full_page=False)
                        if captured is not None:
                            snapshot.screenshot = captured
                            attempt.screenshot = captured.name
                snapshots.append(snapshot)
    if not snapshots:
        attempt.note = "nothing could be loaded"
        return attempt

    target = next((s for s in snapshots if s.device == profiles[0]), snapshots[0])
    # one prober per run: a cached answer would report a flaky link as Always
    shared: dict[str, Any] = {"throttle": session.throttle, "scan_stats": {}}
    if module == "links":
        shared[LinkProbeKey] = LinkProbe(config, robots)
    ctx = CheckContext(
        config=config,
        snapshot=target,
        shots_dir=Path(out_dir) if out_dir is not None else Path("."),
        page=None,
        siblings=snapshots,
        visited_urls=[s.url for s in snapshots],
        shared=shared,
    )
    seen: list[str] = []
    for level in levels:
        name = f"{module}:scan" if level == "scan" else module
        try:
            produced = run_check(name, ctx)
        except KeyError as error:
            attempt.note = f"check not registered: {error}"
            _close_probe(shared)
            return attempt
        if any(_matches(finding, candidate) for candidate in produced):
            attempt.reproduced = True
            attempt.note = f"confirmed by the {name} check"
            _close_probe(shared)
            return attempt
        seen.append(f"{name} made {len(produced)} other finding(s)")
    _close_probe(shared)
    attempt.note = "not reproduced - " + "; ".join(seen)
    return attempt


def _close_probe(shared: dict[str, Any]) -> None:
    probe = shared.get(LinkProbeKey)
    if probe is not None:
        probe.close()


# --- field 9: whole-window captures --------------------------------------------


def capture_whole_window(
    config: ScanConfig,
    finding: Finding,
    out_dir: Path,
    *,
    devices: Optional[Sequence[str]] = None,
    engine: Optional[str] = None,
    first_index: int = 1,
    slots: int = MAX_SCREENSHOTS,
    headless: bool = False,
) -> tuple[list[str], list[str]]:
    """Capture the live window at each profile, scrolled to the defect.

    Deliberately not a stitched full-page shot: Testbirds rejects captures with large
    blank areas, and a page that overflows sideways produces exactly that. The browser's
    own window - tab strip, address bar and the page as it stands - is what the form
    asks for, so the window is photographed when it can be and the viewport is the
    fallback, never the other way round.
    """
    if slots <= 0:
        return [], ["No screenshot slot left - the form takes at most 10."]
    engine = engine or finding.browser or config.browsers[0]
    profiles = list(devices) if devices else [finding.device or config.devices[0]]
    out_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    warnings: list[str] = []
    viewport_only = 0
    top = _defect_top(finding)
    session_config = replace(config, headless=headless)
    with Session(session_config) as session:
        for device in profiles:
            if len(names) >= slots:
                warnings.append(f"Stopped at {slots} capture(s); the rest were dropped.")
                break
            profile = session.config.device_profile(device)
            with _profile(session, session_config, engine, device) as tracked:
                tracked.navigate(finding.page_url, session.throttle)
                tracked.settle(config.navigation_wait_ms)
                _scroll_to(tracked.page, top, profile["height"])
                index = first_index + len(names)
                path = out_dir / f"{index:02d}-{_file_label(device, engine)}.png"
                captured, live = _capture_profile(session, tracked, engine, path)
                if captured is None:
                    warnings.append(f"{path.name} could not be captured.")
                    continue
                if not live:
                    viewport_only += 1
                names.append(captured.name)
                ratio = looks_blank(captured)
                if ratio is not None:
                    warnings.append(
                        f"{captured.name} is {round(ratio * 100)}% one flat colour - "
                        "a large blank area the form rejects."
                    )
    if not names:
        warnings.append("The page could not be opened, so no capture was made.")
    elif viewport_only:
        warnings.append(NO_WINDOW_NOTE)
    return names, warnings


def _capture_profile(
    session: Session, tracked: TrackedPage, engine: str, path: Path
) -> tuple[Optional[Path], bool]:
    """The live window when the browser paints one, otherwise the page viewport.

    The second answer says which of the two it is, because the form only accepts the
    first as proof that the tester really saw that screen.
    """
    css_width, css_height = tracked.viewport()
    try:
        window = session.window_capture(engine, path, tracked.title(), css_width, css_height)
    except Exception as error:  # an OS grab that fails must not lose the capture itself
        log.debug("live window capture failed on %s: %s", path.name, error)
        window = None
    if window is not None:
        return path, True
    return tracked.screenshot(path, full_page=False), False


def _defect_top(finding: Finding) -> float:
    """Y of the highest annotation, so the capture shows the offending element."""
    boxes = [a.y for a in finding.annotations]
    return min(boxes) if boxes else 0.0


def _file_label(device: str, engine: str) -> str:
    """A filesystem-safe ``desktop-chromium`` name for a profile."""
    return re.sub(r"[^a-z0-9]+", "-", f"{device}-{browser_label(engine)}".lower()).strip("-")


def _scroll_to(page: Any, y: float, viewport_height: int) -> None:
    """Put ``y`` roughly a third of the way down the visible window."""
    if y <= 0:
        return
    try:
        height = int(page.evaluate("() => document.body ? document.body.scrollHeight : 0") or 0)
        top = max(0.0, min(y - viewport_height / 3, max(height - viewport_height, 0)))
        page.evaluate("value => window.scrollTo(0, value)", int(top))
        page.wait_for_timeout(300)
    except PlaywrightError:
        pass


# --- field 10: screencast -------------------------------------------------------


@dataclass
class VideoAction:
    """One move in the recording."""

    kind: str  # goto / scroll / hover / click / wait
    selector: str = ""
    label: str = ""

    def describe(self) -> str:
        return f"{self.kind} {self.label or self.selector}".strip()


@dataclass
class ScreencastResult:
    """What the recording produced, and whether the file is in an accepted container."""

    video: str = ""
    raw: str = ""
    converted: bool = False
    actions: list[str] = field(default_factory=list)
    warning: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.video) and self.converted


def ffmpeg_binary() -> Optional[str]:
    """Path to ffmpeg, or ``None`` when it is not installed on this machine."""
    return shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")


def convert_to_mp4(source: Path, target: Path, *, timeout_s: int = 600) -> tuple[bool, str]:
    """Re-wrap/re-encode the recording to MP4 - the container Testbirds accepts."""
    binary = ffmpeg_binary()
    if binary is None:
        return False, (
            f"ffmpeg is not installed, so {source.name} is still webm - a format the "
            f"platform rejects. Convert it with: ffmpeg -i \"{source}\" -c:v libx264 "
            f"-pix_fmt yuv420p -movflags +faststart \"{target}\""
        )
    command = [
        binary, "-y", "-loglevel", "error", "-i", str(source),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "23",
        "-movflags", "+faststart", str(target),
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"ffmpeg could not run: {error}"
    if done.returncode != 0 or not target.is_file():
        return False, f"ffmpeg failed: {(done.stderr or done.stdout).strip()[:300]}"
    source.unlink(missing_ok=True)
    return True, ""


def actions_for(finding: Finding, dom: dict[str, Any]) -> list[VideoAction]:
    """Derive the recording's moves from the elements the finding names.

    Only controls the polite-mode guard clears are touched, so the screencast can
    never submit a form, log in or buy something.
    """
    wanted = {_normalise_path(element) for element in finding.elements}
    actions = [VideoAction("goto", label=finding.page_url)]
    if not wanted:
        return actions
    for record in dom.get("controls") or []:
        if len(actions) >= MAX_VIDEO_ACTIONS + 1:
            break
        if _normalise_path(str(record.get("path", ""))) not in wanted:
            continue
        if is_unsafe_interaction(record):
            continue
        label = str(record.get("text") or record.get("aria") or record.get("path") or "")[:40]
        selector = str(record.get("path", ""))
        actions.append(VideoAction("scroll", selector, label))
        actions.append(VideoAction("hover", selector, label))
        actions.append(VideoAction("click", selector, label))
    return actions


def _normalise_path(value: str) -> str:
    """Findings quote elements with a trailing ``#BH-...``-style suffix now and then."""
    return value.strip().split(" [")[0].strip()


def record_screencast(
    config: ScanConfig,
    finding: Finding,
    out_dir: Path,
    *,
    engine: Optional[str] = None,
    device: Optional[str] = None,
    hold_ms: int = HOLD_MS,
    headless: Optional[bool] = None,
) -> ScreencastResult:
    """Record the defect being reproduced, then hand back an accepted container.

    Playwright can only record webm, which Testbirds does not take, so the recording is
    converted to MP4 with ffmpeg. Without ffmpeg the webm is kept on disk and the
    warning says exactly how to convert it - never as if it were ready to upload.
    """
    engine = engine or finding.browser or config.browsers[0]
    device = device or finding.device or config.devices[0]
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    session_config = replace(config, headless=True if headless is None else headless)
    result = ScreencastResult()

    with Session(session_config) as session:
        context = session.new_context(engine, device, record_video_dir=raw_dir)
        tracked = TrackedPage(context, engine, device, int(config.page_timeout_s * 1000))
        video = tracked.page.video
        actions = [VideoAction("goto", label=finding.page_url)]
        try:
            tracked.navigate(finding.page_url, session.throttle)
            tracked.settle(config.navigation_wait_ms)
            dom = tracked.evaluate(SNAPSHOT_SCRIPT) or {}
            actions = actions_for(finding, dom)
            _scroll_to(tracked.page, _defect_top(finding), config.device_profile(device)["height"])
            for action in actions[1:]:
                if _perform(tracked.page, action):
                    result.actions.append(action.describe())
                else:
                    result.actions.append(f"{action.describe()} (not reachable)")
            tracked.page.wait_for_timeout(hold_ms)
        except PlaywrightError as error:
            result.warning = f"recording failed: {str(error).splitlines()[0]}"[:200]
        finally:
            tracked.close()
            context.close()

    if not result.actions:
        result.actions = ["goto page"]
    webm = _video_file(video, raw_dir)
    if webm is None:
        result.warning = result.warning or "Playwright did not flush a video file."
        return result
    target = out_dir / f"{finding.id}-screencast.mp4"
    converted, note = convert_to_mp4(webm, target)
    result.converted = converted
    if converted:
        result.video = str(target)
    else:
        result.raw = str(webm)
        result.warning = note
    return result


def _video_file(video: Any, raw_dir: Path) -> Optional[Path]:
    """Where Playwright put the recording.

    A click that opens a new tab gives the context a second page and a second video,
    and the one that shows the defect is not necessarily the one ``page.video`` names.
    The biggest file wins: a few kilobytes is an empty frame, not a screencast.
    """
    try:
        named = Path(video.path()) if video is not None else None
    except (PlaywrightError, AttributeError, OSError):
        named = None
    if named is not None and named.is_file() and named.stat().st_size > 8_192:
        return named
    candidates = [path for path in raw_dir.glob("*.webm") if path.is_file()]
    if candidates:
        return max(candidates, key=lambda path: path.stat().st_size)
    return named if named is not None and named.is_file() else None


def _perform(page: Any, action: VideoAction) -> bool:
    """Best-effort move; a control that vanished mid-recording is not an error."""
    try:
        locator = page.locator(action.selector).first
        if action.kind == "scroll":
            locator.scroll_into_view_if_needed(timeout=3_000)
            page.wait_for_timeout(500)
        elif action.kind == "hover":
            locator.hover(timeout=3_000)
            page.wait_for_timeout(700)
        elif action.kind == "click":
            locator.click(timeout=3_000)
            page.wait_for_timeout(900)
        else:
            return False
        return True
    except PlaywrightError:
        return False


# --- putting it on the draft ----------------------------------------------------


def apply_measurement(draft: BugDraft, measurement: OccurrenceMeasurement) -> BugDraft:
    """Field 3, with the run count the form asks to be quoted."""
    if not measurement.measured:
        draft.occurrence_note = measurement.note
        return draft
    draft.reproduced = measurement.reproduced
    draft.runs = measurement.total
    draft.occurrence = measurement.occurrence
    draft.occurrence_note = f"{measurement.text}. {measurement.note}"
    return draft


def apply_captures(
    draft: BugDraft, names: Sequence[str], warnings: Sequence[str]
) -> BugDraft:
    """Field 9: the whole-window shots are added, never past the tenth slot."""
    room = MAX_SCREENSHOTS - len(draft.screenshots)
    added = [name for name in names if name not in draft.screenshots][: max(room, 0)]
    draft.screenshots = [*draft.screenshots, *added]
    draft.screenshot_warnings = [*draft.screenshot_warnings, *warnings]
    return draft


def apply_screencast(draft: BugDraft, result: ScreencastResult) -> BugDraft:
    """Field 10: only a converted, accepted container counts as recorded."""
    if result.video:
        draft.screencast = result.video
    if result.warning:
        draft.screencast_warning = result.warning
    return draft


@dataclass
class ReproOutcome:
    """Everything the live reproduction produced, for the CLI to print."""

    measurement: Optional[OccurrenceMeasurement] = None
    screencast: Optional[ScreencastResult] = None
    captures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def reproduce(
    config: ScanConfig,
    finding: Finding,
    draft: BugDraft,
    out_dir: Path,
    *,
    companions: Sequence[str] = (),
    runs: int = DEFAULT_RUNS,
    with_captures: bool = True,
    with_screencast: bool = True,
    headless: bool = True,
) -> ReproOutcome:
    """Fill fields 3, 9 and 10 on the draft by actually re-doing the bug.

    A finding whose Testbirds category does not need a screencast is recorded anyway
    only when the draft already asked for one, so nothing extra is loaded twice.
    """
    outcome = ReproOutcome()
    if runs:
        outcome.measurement = measure_occurrence(
            config,
            finding,
            runs=runs,
            companion_urls=companions,
            out_dir=out_dir,
            headless=headless,
        )
        apply_measurement(draft, outcome.measurement)
        outcome.notes.append(f"occurrence: {draft.occurrence_text}")

    if with_captures:
        names, warnings = capture_whole_window(
            config,
            finding,
            out_dir / "captures",
            first_index=len(draft.screenshots) + 1,
            slots=MAX_SCREENSHOTS - len(draft.screenshots),
            headless=False,
        )
        apply_captures(draft, [f"captures/{name}" for name in names], warnings)
        outcome.captures = [f"captures/{name}" for name in names]
        outcome.warnings.extend(warnings)

    needed, reason = screencast_requirement(finding, draft.category)
    draft.screencast_needed = needed or draft.screencast_needed
    if needed and not draft.screencast_reason:
        draft.screencast_reason = reason
    if with_screencast and draft.screencast_needed and not draft.screencast:
        outcome.screencast = record_screencast(config, finding, out_dir / "video", headless=headless)
        apply_screencast(draft, outcome.screencast)
        outcome.notes.append(
            f"screencast: {draft.screencast or 'not converted'}"
        )
    draft.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return outcome


__all__ = [
    "DEFAULT_RUNS",
    "OccurrenceMeasurement",
    "ReproOutcome",
    "ReproRun",
    "ScreencastResult",
    "VideoAction",
    "actions_for",
    "apply_captures",
    "apply_measurement",
    "apply_screencast",
    "capture_whole_window",
    "convert_to_mp4",
    "ffmpeg_binary",
    "measure_occurrence",
    "record_screencast",
    "reproduce",
]
