"""Reproduction runs: the 5-run occurrence count, whole-window captures and the screencast.

Nothing here opens a browser - the Playwright plumbing is replaced by the same fakes the
engine tests use - but every decision the module reports to the Testbirds form is pinned:
what counts as a reproduction, when the count is refused instead of guessed, and what is
said out loud when a recording cannot be handed over.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest
from PIL import Image

from bughunter import repro
from bughunter.browser import NetworkSummary, PageTelemetry
from bughunter.checks.base import PageSnapshot
from bughunter.config import ScanConfig
from bughunter.models import Category, Finding, Severity
from bughunter.windowcapture import WindowShot
from conftest import make_result

URL = "https://shop.example/index.html"


def png(path: Path, colour: tuple[int, int, int] = (200, 30, 30), size: tuple[int, int] = (60, 60)) -> Path:
    """A one-flat-colour capture, which is exactly what the blank-area warning looks for."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, colour).save(path, "PNG")
    return path


class FakePage:
    def __init__(self, url: str = URL) -> None:
        self.url = url
        self.video: Any = None
        self.scripts: list[str] = []

    def evaluate(self, script: str, arg: Any = None) -> Any:
        self.scripts.append(script[:32])
        return 2_000 if "scrollHeight" in script else None

    def wait_for_timeout(self, ms: int) -> None:
        pass


class FakeTracked:
    """The slice of :class:`~bughunter.browser.TrackedPage` that the replay uses."""

    def __init__(self, dom: dict[str, Any], shots: Optional[list[Path]] = None) -> None:
        self.page = FakePage()
        self.dom = dom
        self.shots = shots if shots is not None else []
        self.navigations: list[str] = []
        self.full_page_flags: list[bool] = []

    def navigate(self, url: str, throttle: Any) -> PageTelemetry:
        self.navigations.append(url)
        return self.telemetry(load_ms=100.0)

    def settle(self, wait_ms: int) -> None:
        pass

    def telemetry(self, load_ms: float = 0.0) -> PageTelemetry:
        return PageTelemetry(
            url=URL, final_url=URL, status=200, load_ms=load_ms,
            dom_content_loaded_ms=load_ms, lcp_ms=None, console_errors=[], page_errors=[],
            failed_requests=[], mixed_content=[], network=NetworkSummary(requests=3),
        )

    def evaluate(self, script: str, arg: Any = None) -> Any:
        return dict(self.dom)

    def screenshot(self, path: Path, full_page: bool = True) -> Path:
        self.full_page_flags.append(full_page)
        target = png(path)
        self.shots.append(target)
        return target

    def viewport(self) -> tuple[float, float]:
        return 1280.0, 900.0

    def title(self) -> str:
        return "Fake page"

    def close(self) -> None:
        pass


class FakeSession:
    """Counts launches so a test can prove a replay never reached for a browser."""

    launched: list[Any] = []
    tracked: list[FakeTracked] = []
    windows: list[Path] = []

    def __init__(self, config: ScanConfig) -> None:
        self.config = config
        self.throttle = object()
        FakeSession.launched.append(config)

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def new_context(self, engine: str, device: str, record_video_dir: Any = None) -> object:
        return object()

    def window_capture(
        self,
        engine: str,
        path: Path,
        title_hint: str = "",
        css_width: float = 0.0,
        css_height: float = 0.0,
    ) -> Optional[WindowShot]:
        """Only the paths a test listed are treated as photographable windows."""
        if path not in FakeSession.windows:
            return None
        return WindowShot(png(path), (8, 80, 1280, 900), css_width or 1280.0, css_height or 900.0)


@pytest.fixture(autouse=True)
def no_browser(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    FakeSession.launched = []
    FakeSession.tracked = []
    FakeSession.windows = []

    @contextlib.contextmanager
    def fake_profile(session: Any, config: Any, engine: str, device: str) -> Iterator[FakeTracked]:
        tracked = FakeTracked(DOM)
        FakeSession.tracked.append(tracked)
        yield tracked

    monkeypatch.setattr(repro, "Session", FakeSession)
    monkeypatch.setattr(repro, "_profile", fake_profile)
    yield


DOM: dict[str, Any] = {"url": URL, "counters": {"doc_scroll_w": 1280}, "controls": [], "links": []}


def make_finding(check: str = "links", **overrides: Any) -> Finding:
    payload: dict[str, Any] = {
        "title": "Broken link on the home page",
        "severity": Severity.MAJOR,
        "category": Category.BUG,
        "page_url": URL,
        "device": "desktop",
        "browser": "chromium",
        "steps": [f"Open {URL}.", "Click the cart link."],
        "expected": "The cart opens.",
        "actual": "HTTP 404 is returned.",
        "check": check,
    }
    payload.update(overrides)
    return Finding(**payload)


def stub_runs(monkeypatch: pytest.MonkeyPatch, results: list[list[Finding]]) -> list[str]:
    """Make ``run_check`` replay the given findings, one entry per run."""
    calls: list[str] = []

    def fake_run_check(name: str, ctx: Any) -> list[Finding]:
        calls.append(name)
        index = sum(1 for call in calls if call == name) - 1
        return results[min(index, len(results) - 1)]

    monkeypatch.setattr(repro, "run_check", fake_run_check)
    return calls


# --- field 3: occurrence --------------------------------------------------------


def test_every_run_reproducing_is_always(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    stub_runs(monkeypatch, [[finding]] * 5)
    measurement = repro.measure_occurrence(
        ScanConfig(url=URL, devices=["desktop"]), finding, runs=5
    )
    assert measurement.text == "Reproduced 5 out of 5 runs"
    assert measurement.occurrence == "Always"
    assert [attempt.reproduced for attempt in measurement.attempts] == [True] * 5


def test_three_of_five_is_sometimes(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    stub_runs(monkeypatch, [[finding], [], [finding], [finding], []])
    measurement = repro.measure_occurrence(
        ScanConfig(url=URL, devices=["desktop"]), finding, runs=5
    )
    assert measurement.reproduced == 3 and measurement.total == 5
    assert measurement.occurrence == "Sometimes"
    assert measurement.attempts[1].note.startswith("not reproduced")


def test_one_of_five_is_once(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    stub_runs(monkeypatch, [[], [], [finding], [], []])
    measurement = repro.measure_occurrence(
        ScanConfig(url=URL, devices=["desktop"]), finding, runs=5
    )
    assert measurement.occurrence == "Once"


def test_a_defect_that_never_comes_back_is_not_reported_as_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0 of 5 is not a sighting: the tester sets the occurrence, the tool does not guess."""
    finding = make_finding(check="performance")
    stub_runs(monkeypatch, [[]])
    measurement = repro.measure_occurrence(
        ScanConfig(url=URL, devices=["desktop"]), finding, runs=5
    )
    assert measurement.reproduced == 0
    assert measurement.occurrence == ""
    assert "did not come back in 5 re-run(s)" in measurement.note


def test_a_different_defect_is_not_a_reproduction(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    stub_runs(monkeypatch, [[make_finding(title="Something else entirely")]])
    measurement = repro.measure_occurrence(ScanConfig(url=URL), finding, runs=2)
    assert measurement.reproduced == 0
    assert "made 1 other finding(s)" in measurement.attempts[0].note


def test_each_run_gets_its_own_context_and_its_own_shot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    stub_runs(monkeypatch, [[finding]])
    measurement = repro.measure_occurrence(
        ScanConfig(url=URL, devices=["desktop"]), finding, runs=3,
        out_dir=tmp_path, capture_shots=True,
    )
    assert len(FakeSession.tracked) == 3
    assert [attempt.screenshot for attempt in measurement.attempts] == [
        "run-01.png", "run-02.png", "run-03.png"
    ]
    # the run shots are viewport-sized: a stitched page is not what the form wants
    assert all(tracked.full_page_flags == [False] for tracked in FakeSession.tracked)


def test_scan_only_check_without_pages_to_compare_refuses_to_count() -> None:
    """A responsive defect was measured against profiles the replay does not have."""
    finding = make_finding(check="responsive", device="mobile")
    measurement = repro.measure_occurrence(
        ScanConfig(url=URL, devices=["mobile"]), finding, runs=5
    )
    assert measurement.attempts == [] and not measurement.measured
    assert "Set the occurrence by hand" in measurement.note
    assert FakeSession.launched == []


def test_a_dual_scope_check_falls_back_to_the_page_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding = make_finding(check="content")
    calls = stub_runs(monkeypatch, [[finding]])
    measurement = repro.measure_occurrence(ScanConfig(url=URL, devices=["desktop"]), finding, runs=5)
    assert calls == ["content"] * 5
    assert "could not be replayed" in measurement.note
    assert measurement.occurrence == "Always"


def test_an_unknown_check_launches_nothing() -> None:
    finding = make_finding(check="handwritten")
    measurement = repro.measure_occurrence(ScanConfig(url=URL), finding, runs=5)
    assert not measurement.measured
    assert "No check to replay" in measurement.note
    assert FakeSession.launched == []


def test_runs_below_one_are_rejected() -> None:
    with pytest.raises(ValueError):
        repro.measure_occurrence(ScanConfig(url=URL), make_finding(), runs=0)


def test_page_urls_are_revisited_and_the_prober_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    stub_runs(monkeypatch, [[finding]])
    closed: list[bool] = []

    class FakeProbe:
        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(repro, "LinkProbe", lambda config, robots: FakeProbe())
    repro.measure_occurrence(ScanConfig(url=URL), finding, runs=2)
    assert closed == [True, True]
    assert FakeSession.tracked[0].navigations == [URL]


def test_snapshot_from_the_replay_feeds_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = make_finding()
    seen: list[list[PageSnapshot]] = []

    def fake_run_check(name: str, ctx: Any) -> list[Finding]:
        seen.append(list(ctx.siblings))
        return [finding]

    monkeypatch.setattr(repro, "run_check", fake_run_check)
    repro.measure_occurrence(
        ScanConfig(url=URL, devices=["desktop"]), finding, runs=1, companion_urls=[URL, "x"]
    )
    assert seen[0][0].url == URL and seen[0][0].browser == "chromium"


# --- field 9: whole-window captures --------------------------------------------


def test_captures_are_numbered_and_flag_a_blank_window(tmp_path: Path) -> None:
    finding = make_finding(check="layout")
    names, warnings = repro.capture_whole_window(
        ScanConfig(url=URL, devices=["desktop"]), finding, tmp_path, devices=["desktop", "mobile"], slots=2
    )
    assert names == ["01-desktop-chromium.png", "02-mobile-chromium.png"]
    assert any("one flat colour" in warning for warning in warnings)
    assert any("address bar" in warning for warning in warnings)
    assert all(tracked.full_page_flags == [False] for tracked in FakeSession.tracked)


def test_a_photographable_window_is_not_called_a_viewport(tmp_path: Path) -> None:
    """When the browser window can be grabbed, that is the capture and nothing is said."""
    FakeSession.windows = [tmp_path / "01-desktop-chromium.png"]
    names, warnings = repro.capture_whole_window(
        ScanConfig(url=URL, devices=["desktop"]), make_finding(check="layout"), tmp_path
    )
    assert names == ["01-desktop-chromium.png"]
    assert not [warning for warning in warnings if "address bar" in warning], warnings
    assert FakeSession.tracked[0].full_page_flags == [], "the viewport shot was taken anyway"


def test_captures_with_no_slot_left_say_so(tmp_path: Path) -> None:
    names, warnings = repro.capture_whole_window(
        ScanConfig(url=URL), make_finding(), tmp_path, slots=0
    )
    assert names == [] and "at most 10" in warnings[0]


def test_capture_label_is_filesystem_safe() -> None:
    assert repro._file_label("desktop", "operagx") == "desktop-opera-gx"


# --- field 10: screencast -------------------------------------------------------


def test_actions_only_touch_controls_the_polite_guard_clears() -> None:
    finding = make_finding(elements=["nav > button:nth-of-type(2)"])
    dom = {
        "controls": [
            {"path": "nav > button:nth-of-type(2)", "text": "Toggle navigation", "tag": "button"},
            {"path": "footer > button", "text": "Buy now", "tag": "button"},
        ]
    }
    actions = repro.actions_for(finding, dom)
    assert [action.kind for action in actions] == ["goto", "scroll", "hover", "click"]
    assert all("Buy now" not in action.label for action in actions)


def test_a_finding_without_elements_records_the_page_only() -> None:
    actions = repro.actions_for(make_finding(), {"controls": []})
    assert [action.kind for action in actions] == ["goto"]


def test_without_ffmpeg_the_webm_is_kept_and_the_command_is_given(tmp_path: Path) -> None:
    source = tmp_path / "page.webm"
    source.write_bytes(b"webm")
    ok, note = repro.convert_to_mp4(source, tmp_path / "clip.mp4")
    assert ok is False
    assert "ffmpeg is not installed" in note and "-movflags +faststart" in note
    assert source.exists()


def test_conversion_reports_ffmpeg_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Done:
        returncode = 1
        stderr = "no such filter"
        stdout = ""

    monkeypatch.setattr(repro, "ffmpeg_binary", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(repro.subprocess, "run", lambda *a, **k: Done())
    ok, note = repro.convert_to_mp4(tmp_path / "a.webm", tmp_path / "a.mp4")
    assert ok is False and "ffmpeg failed" in note


def test_conversion_rewraps_and_removes_the_webm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "a.webm"
    source.write_bytes(b"webm")
    target = tmp_path / "a.mp4"

    def fake_run(command: list[str], **_kwargs: Any) -> Any:
        target.write_bytes(b"mp4")
        return type("Done", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(repro, "ffmpeg_binary", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(repro.subprocess, "run", fake_run)
    ok, note = repro.convert_to_mp4(source, target)
    assert ok is True and note == "" and not source.exists()


def test_the_largest_recording_wins_when_a_click_opened_a_second_tab(tmp_path: Path) -> None:
    small = tmp_path / "page@a.webm"
    small.write_bytes(b"x" * 512)
    big = tmp_path / "page@b.webm"
    big.write_bytes(b"x" * 200_000)

    class Video:
        def path(self) -> str:
            return str(small)

    assert repro._video_file(Video(), tmp_path) == big


def test_video_path_is_used_when_it_is_the_real_recording(tmp_path: Path) -> None:
    good = tmp_path / "page@a.webm"
    good.write_bytes(b"x" * 50_000)

    class Video:
        def path(self) -> str:
            return str(good)

    assert repro._video_file(Video(), tmp_path) == good


# --- putting it on the draft ----------------------------------------------------


def test_measurement_lands_on_the_draft() -> None:
    from bughunter.testbirds import BugDraft

    draft = BugDraft(finding_id="BH-x", scan_id="s", page_url=URL)
    measurement = repro.OccurrenceMeasurement(
        finding_id="BH-x", url=URL,
        attempts=[repro.ReproRun(index=i, reproduced=i <= 4) for i in range(1, 6)],
        occurrence="Sometimes",
        note="Replayed the console check 5 time(s).",
    )
    repro.apply_measurement(draft, measurement)
    assert draft.reproduced == 4 and draft.runs == 5
    assert draft.occurrence == "Sometimes"
    assert draft.occurrence_text == "Reproduced 4 out of 5 runs"


def test_captures_stop_at_the_tenth_slot() -> None:
    from bughunter.testbirds import BugDraft

    draft = BugDraft(
        finding_id="BH-x", scan_id="s", page_url=URL,
        screenshots=[f"{i:02d}.png" for i in range(1, 10)],
    )
    repro.apply_captures(draft, ["09.png", "10.png", "11.png"], ["note"])
    assert len(draft.screenshots) == 10
    assert draft.screenshots[-1] == "10.png"
    assert draft.screenshot_warnings == ["note"]


def test_screencast_only_counts_when_converted() -> None:
    from bughunter.testbirds import BugDraft

    draft = BugDraft(finding_id="BH-x", scan_id="s", page_url=URL, screencast_needed=True)
    repro.apply_screencast(draft, repro.ScreencastResult(warning="no ffmpeg"))
    assert draft.screencast == ""
    repro.apply_screencast(draft, repro.ScreencastResult(video="/tmp/x.mp4", converted=True))
    assert draft.screencast == "/tmp/x.mp4"


def test_reproduce_fills_fields_3_9_and_10(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one call the CLI and the UI make: re-run, capture, record, then write it on the draft."""
    from bughunter.testbirds import draft_for

    finding = make_finding(check="console", actual="TypeError: x is undefined in the cart script.")
    result = make_result("scan-1", [finding])
    draft = draft_for(finding, result)

    monkeypatch.setattr(
        repro,
        "measure_occurrence",
        lambda config, f, **kwargs: repro.OccurrenceMeasurement(
            finding_id=f.id, url=f.page_url,
            attempts=[repro.ReproRun(index=i, reproduced=True) for i in range(1, 6)],
            occurrence="Always", note="Replayed the console check 5 time(s).",
        ),
    )
    monkeypatch.setattr(
        repro, "capture_whole_window",
        lambda config, f, out_dir, **kwargs: (["01-desktop-chromium.png"], ["address bar note"]),
    )
    recorded: list[str] = []

    def fake_record(config, f, out_dir, **kwargs) -> repro.ScreencastResult:
        recorded.append(f.id)
        return repro.ScreencastResult(video=str(out_dir / "clip.mp4"), converted=True)

    monkeypatch.setattr(repro, "record_screencast", fake_record)

    outcome = repro.reproduce(ScanConfig(url=URL), finding, draft, tmp_path, runs=5)
    assert draft.occurrence == "Always" and draft.reproduced == 5
    assert draft.screenshots and draft.screenshots[-1] == "captures/01-desktop-chromium.png"
    assert draft.screencast.endswith("clip.mp4") and recorded == [finding.id]
    assert draft.screenshot_warnings.count("address bar note") == 1
    assert outcome.measurement is not None and outcome.screencast is not None
