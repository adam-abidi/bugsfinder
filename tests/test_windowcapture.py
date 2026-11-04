"""Photographing a live browser window: the geometry, the paint check and the fallbacks.

Every Win32 call is replaced by a fake here. What is pinned is the arithmetic the report
depends on - where the page band sits inside the grabbed image, including the desktop
profile that is too tall for the screen - and the promise that a window which cannot be
photographed costs the scan nothing but a plain viewport capture.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from bughunter import windowcapture as wc
from bughunter.windowcapture import WindowShot

#: A window with an 8px frame, a browser strip of 80px and a 1280x900 page inside it.
LAPTOP = {"outer": (0, 0, 1296, 988), "client": (1280, 980), "origin": (8, 0)}
#: The same browser maximised for a 1920x1080 profile on a 1080p screen: the page alone
#: is nearly as tall as the display, so the window is clamped and the page is cropped.
CLAMPED_DESKTOP = {"outer": (0, 0, 1936, 1100), "client": (1920, 1092), "origin": (8, 0)}
#: A phone profile: Chromium keeps the window wider than the emulated page, so part of
#: the client area is letterboxing rather than site.
PHONE = {"outer": (10, 10, 516, 932), "client": (500, 924), "origin": (18, 10)}


def painted(size: tuple[int, int]) -> Image.Image:
    """Noise, which is what a page that really rendered looks like to the flat check."""
    return Image.effect_noise(size, 100).convert("RGB")


def flat(size: tuple[int, int]) -> Image.Image:
    return Image.new("RGB", size, (255, 255, 255))


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wc.time, "sleep", lambda _seconds: None)


def _geometry(
    monkeypatch: pytest.MonkeyPatch, outer, client, origin, scale: float = 1.0
) -> None:
    monkeypatch.setattr(wc, "window_rect", lambda _hwnd: outer)
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: client)
    monkeypatch.setattr(wc, "client_origin", lambda _hwnd: origin)
    monkeypatch.setattr(wc, "dpi_scale", lambda _hwnd: scale)


def _capture(monkeypatch: pytest.MonkeyPatch, images: list[Image.Image], tmp_path: Path, **kwargs):
    """Run ``capture()`` against a window that answers with ``images``, one per attempt."""
    calls: list[int] = []

    def paint(_hwnd: int) -> Image.Image:
        calls.append(1)
        return images[min(len(images) - 1, len(calls) - 1)]

    monkeypatch.setattr(wc, "_use_physical_pixels", lambda: None)
    monkeypatch.setattr(wc, "window_for", lambda _pids, _hint="", _cw=0.0: 4242)
    monkeypatch.setattr(wc, "raise_window", lambda _hwnd: True)
    monkeypatch.setattr(wc, "_paint", paint)
    return wc.capture([4242], tmp_path / "window.png", "Home", **kwargs)


# ------------------------------------------------------------------ the platform gate


def test_nothing_is_claimed_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wc, "IS_WINDOWS", False)
    assert not wc.supported()
    assert wc.content_band(1, 1280, 900) is None
    assert wc.measure_strip(1, 600) is None
    assert wc.capture([1], Path("nowhere.png"), css_width=1280, css_height=900) is None
    assert wc.child_pids(1) == set()


def test_a_missing_parent_process_has_no_children() -> None:
    assert wc.child_pids(None) == set()


def test_a_playwright_without_a_transport_has_no_pid() -> None:
    class NoDriver:
        @property
        def _impl_obj(self):  # noqa: D102 - deliberately the wrong shape
            raise AttributeError("_impl_obj")

    assert wc.driver_pid(NoDriver()) is None


# ------------------------------------------------------------------------ the page band


def test_the_page_band_sits_below_the_browser_strip(monkeypatch: pytest.MonkeyPatch) -> None:
    _geometry(monkeypatch, **LAPTOP)
    assert wc.content_band(1, 1280, 900) == (8, 80, 1280, 900)


def test_a_profile_taller_than_the_screen_is_reported_cropped(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    _geometry(monkeypatch, **CLAMPED_DESKTOP)
    band = wc.content_band(1, 1920, 1080, strip_px=80)
    assert band == (8, 80, 1920, 1012), "the band stops at the client edge, it is not guessed"
    assert band[3] < 1080, "the page does not fit and the shot must say so"


def test_a_clamped_window_cannot_read_its_own_strip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the measured strip the arithmetic answers ~12px, which is not a toolbar."""
    _geometry(monkeypatch, **CLAMPED_DESKTOP)
    assert wc.content_band(1, 1920, 1080) is None


def test_a_strip_that_is_not_a_strip_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _geometry(monkeypatch, **LAPTOP)
    assert wc.content_band(1, 1280, 900, strip_px=4) is None, "4px is a border, not a toolbar"
    assert wc.content_band(1, 1280, 900, strip_px=600) is None, "most of the window is not a page"


def test_a_window_too_short_to_show_a_page_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _geometry(monkeypatch, outer=(0, 0, 1296, 348), client=(1280, 260), origin=(8, 0))
    assert wc.content_band(1, 1280, 900, strip_px=80) is None


@pytest.mark.parametrize("css_size", [(0, 900), (1280, 0), (-1, 900)])
def test_an_unknown_viewport_is_not_a_geometry(monkeypatch: pytest.MonkeyPatch, css_size) -> None:
    _geometry(monkeypatch, **LAPTOP)
    assert wc.content_band(1, css_size[0], css_size[1]) is None


def test_the_strip_is_measured_on_a_window_that_shows_its_whole_viewport(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: (800, 680))
    monkeypatch.setattr(wc, "dpi_scale", lambda _hwnd: 1.0)
    assert wc.measure_strip(1, 600) == 80


def test_a_window_that_cannot_show_its_viewport_measures_nothing(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: CLAMPED_DESKTOP["client"])
    monkeypatch.setattr(wc, "dpi_scale", lambda _hwnd: 1.0)
    assert wc.measure_strip(1, 1080) is None


def test_a_window_with_no_client_area_measures_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: (0, 0))
    assert wc.measure_strip(1, 600) is None


def test_a_strip_is_only_believed_from_the_window_the_probe_asked_for(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phone-sized window can subtract 600 from its height and look like a real strip."""
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: (500, 924))
    monkeypatch.setattr(wc, "dpi_scale", lambda _hwnd: 1.0)
    assert wc.measure_strip(1, 600, 800) is None
    # the probe window Playwright sizes is exact, so a few pixels of rounding is fine
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: (803, 680))
    assert wc.measure_strip(1, 600, 800) == 80


def test_the_probe_width_is_optional_for_a_window_that_only_needs_height(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wc, "client_size", lambda _hwnd: (800, 680))
    monkeypatch.setattr(wc, "dpi_scale", lambda _hwnd: 1.0)
    assert wc.measure_strip(1, 600) == wc.measure_strip(1, 600, 0.0)


def test_the_band_is_scaled_by_the_display_not_assumed(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 150% a 390 CSS px page is 585 screen px, and the strip is 120 rather than 80."""
    _geometry(monkeypatch, outer=(10, 10, 601, 1404), client=(585, 1386), origin=(18, 10),
              scale=1.5)
    assert wc.content_band(1, 390, 844, strip_px=120) == (8, 120, 585, 1266)


def test_the_letterboxing_around_a_phone_page_is_not_part_of_the_band(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chromium paints grey beside a narrow emulated viewport; boxes must not land there."""
    _geometry(monkeypatch, **PHONE)
    assert wc.content_band(1, 390, 844, strip_px=80) == (8, 80, 390, 844)


# --------------------------------------------------------------------------- the paint


def test_an_unpainted_band_is_grabbed_again_and_then_given_up(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    _geometry(monkeypatch, **LAPTOP)
    shot = _capture(monkeypatch, [flat((1296, 988))], tmp_path, css_width=1280, css_height=900)
    assert shot is None, "a white page band is not evidence of a rendered page"
    assert not (tmp_path / "window.png").exists()


def test_a_window_that_only_paints_on_the_third_try_is_still_a_capture(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    _geometry(monkeypatch, **LAPTOP)
    images = [flat((1296, 988)), flat((1296, 988)), painted((1296, 988))]
    shot = _capture(monkeypatch, images, tmp_path, css_width=1280, css_height=900)
    assert isinstance(shot, WindowShot)
    assert shot.path.is_file() and shot.band == (8, 80, 1280, 900)


def test_a_photographed_window_reports_the_css_height_it_really_shows(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    _geometry(monkeypatch, **CLAMPED_DESKTOP)
    shot = _capture(
        monkeypatch, [painted((1936, 1100))], tmp_path, css_width=1920, css_height=1080,
        strip_px=80,
    )
    assert shot is not None
    assert shot.css_width == 1920.0
    assert shot.css_height == pytest.approx(1012.0), "1080 CSS px were asked for, 1012 are on film"


def test_a_chrome_that_is_not_flat_counts_as_painted(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    """The flat check asks for four colours; a real page returns "more than that"."""
    image = painted((1296, 988))
    assert not wc._band_is_flat(image, (8, 80, 1280, 900))
    assert wc._band_is_flat(flat((1296, 988)), (8, 80, 1280, 900))


def test_no_live_window_is_a_plain_no(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    _geometry(monkeypatch, **LAPTOP)
    monkeypatch.setattr(wc, "_use_physical_pixels", lambda: None)
    monkeypatch.setattr(wc, "window_for", lambda _pids, _hint="", _cw=0.0: None)
    assert wc.capture([1], tmp_path / "window.png", css_width=1280, css_height=900) is None


def test_a_window_still_resizing_gets_another_look(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    """Changing profile resizes the window, so its page width only settles a moment later."""
    seen: list[int] = []

    def appearing(_pids, _hint="", _cw=0.0):
        seen.append(1)
        return None if len(seen) < 3 else 4242

    _geometry(monkeypatch, **LAPTOP)
    monkeypatch.setattr(wc, "_use_physical_pixels", lambda: None)
    monkeypatch.setattr(wc, "window_for", appearing)
    monkeypatch.setattr(wc, "raise_window", lambda _hwnd: True)
    monkeypatch.setattr(wc, "_paint", lambda _hwnd: painted((1296, 988)))
    shot = wc.capture([4242], tmp_path / "window.png", css_width=1280, css_height=900)
    assert shot is not None and len(seen) == 3


def test_a_window_that_never_arrives_is_not_waited_for_for_ever(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    seen: list[int] = []

    def never(_pids, _hint="", _cw=0.0):
        seen.append(1)
        return None

    _geometry(monkeypatch, **LAPTOP)
    monkeypatch.setattr(wc, "_use_physical_pixels", lambda: None)
    monkeypatch.setattr(wc, "window_for", never)
    assert wc.capture([1], tmp_path / "window.png", css_width=1280, css_height=900) is None
    assert len(seen) == wc.WINDOW_RETRIES


def test_a_headless_session_never_reaches_the_operating_system(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A headless scan is the common case, and it must not ask Windows for a window."""
    from bughunter.browser import Session
    from bughunter.config import ScanConfig

    def never(*_args, **_kwargs):
        raise AssertionError("a headless session reached Win32")

    monkeypatch.setattr(wc, "capture", never)
    monkeypatch.setattr(wc, "measure_strip", never)
    session = Session(ScanConfig(url="http://site.test/index.html", headless=True))
    assert session.window_capture("chromium", tmp_path / "window.png") is None
    assert session.strip_px("chromium") is None


def test_a_window_whose_band_is_unreadable_is_not_photographed(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    _geometry(monkeypatch, **CLAMPED_DESKTOP)
    monkeypatch.setattr(wc, "_use_physical_pixels", lambda: None)
    monkeypatch.setattr(wc, "window_for", lambda _pids, _hint="", _cw=0.0: 4242)
    monkeypatch.setattr(wc, "_paint", lambda _hwnd: painted((1936, 1100)))
    assert wc.capture([4242], tmp_path / "window.png", css_width=1920, css_height=1080) is None


# --------------------------------------------------------- which window is the right one


@pytest.mark.parametrize(
    "client_css_w,css_width,accepted",
    [
        (390, 390, True),          # the window sized to the page
        (500, 390, True),          # Chromium's minimum window width beside a phone page
        (300, 390, True),          # a window too narrow simply clips the page
        (590, 390, True),          # the most letterboxing still tolerated
        (591, 390, False),         # any wider and it is another profile's window
        (1920, 390, False),        # the desktop window while a phone page was asked for
        (1920, 1920, True),
    ],
)
def test_a_window_wider_than_the_page_is_not_that_page(
    client_css_w: float, css_width: float, accepted: bool
) -> None:
    assert wc._width_matches(client_css_w, css_width) is accepted


def test_the_capture_asks_for_the_window_of_its_own_page_size(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None, tmp_path: Path
) -> None:
    """Two profiles of one browser share a process and a title; only the size tells them apart."""
    seen: list[float] = []

    def pick(_pids, _hint="", cw=0.0):
        seen.append(cw)
        return 4242

    _geometry(monkeypatch, **PHONE)
    monkeypatch.setattr(wc, "_use_physical_pixels", lambda: None)
    monkeypatch.setattr(wc, "window_for", pick)
    monkeypatch.setattr(wc, "raise_window", lambda _hwnd: True)
    monkeypatch.setattr(wc, "_paint", lambda _hwnd: painted((516, 932)))
    shot = wc.capture([4242], tmp_path / "window.png", "Acme Gadgets", 390, 844, strip_px=80)
    assert seen == [390]
    assert shot is not None and shot.band == (8, 80, 390, 844)
    assert shot.css_height == pytest.approx(844.0)
