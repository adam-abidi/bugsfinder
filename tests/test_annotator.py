"""Screenshot handling: the pixel budget, the annotation overlay and the live-window base.

A finding can be drawn either on the stitched full-page render or on the photographed
browser window; which one it lands on, and whether the address bar survives, is the part
the report promises to a tester, so it is pinned here.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

from bughunter.annotator import (
    MAX_IMAGE_PIXELS,
    annotate_findings,
    draw_annotations,
    fit_to_budget,
    scale_factor,
)
from bughunter.models import Annotation, Severity
from bughunter.windowcapture import WindowShot
from tests.conftest import finding


def page(tmp_path: Path, size=(400, 300), colour=(255, 255, 255)) -> Path:
    path = tmp_path / "page.png"
    Image.new("RGB", size, colour).save(path)
    return path


# ---------------------------------------------------------------------- pixel budget


def test_small_captures_are_left_alone(tmp_path: Path) -> None:
    shot = page(tmp_path, (800, 600))
    before = shot.read_bytes()
    assert fit_to_budget(shot) == shot
    assert shot.read_bytes() == before


def test_huge_capture_is_scaled_into_the_budget(tmp_path: Path) -> None:
    shot = page(tmp_path, (6000, 4000), (10, 20, 30))
    fit_to_budget(shot)
    width, height = Image.open(shot).size
    assert width * height <= MAX_IMAGE_PIXELS
    assert width / height == 6000 / 4000          # aspect ratio survives


def test_a_broken_file_is_returned_untouched(tmp_path: Path) -> None:
    junk = tmp_path / "junk.png"
    junk.write_bytes(b"not a png")
    assert fit_to_budget(junk) == junk


# ---------------------------------------------------------------------- annotation


def test_css_pixels_become_image_pixels() -> None:
    assert scale_factor(3840, 1920) == 2
    assert scale_factor(0, 0, 1080, 540) == 2
    assert scale_factor(0, 0) == 1.0


def test_the_box_is_drawn_onto_the_capture(tmp_path: Path) -> None:
    shot = page(tmp_path, (800, 600))
    out = draw_annotations(
        source=shot,
        target=tmp_path / "out.png",
        annotations=[Annotation(100, 100, 200, 80, "broken link")],
        css_width=400,                      # the capture is at 2x scale
        severity=Severity.CRITICAL,
    )
    assert out is not None and out.is_file()
    with Image.open(out) as handle:
        marked = handle.convert("RGB")
    box = ImageChops.difference(marked, Image.open(shot).convert("RGB")).getbbox()
    assert box, "the annotation must actually change pixels"
    # 2x scale: the CSS box (100,100)-(300,180) lands on (200,200)-(600,360)
    assert box[0] <= 205 and box[1] <= 205
    assert box[2] >= 590 and box[3] >= 350


def test_the_caption_bar_is_added_under_the_page(tmp_path: Path) -> None:
    shot = page(tmp_path, (400, 200))
    out = draw_annotations(
        source=shot,
        target=tmp_path / "captioned.png",
        annotations=[Annotation(10, 10, 60, 30, "overlap")],
        css_width=400,
        caption="[Critical] Two elements overlap - Bug",
    )
    with Image.open(out) as handle:
        image = handle.convert("RGB")
    assert image.height > 200, "the caption strip is extra height"
    strip = image.crop((0, 200, image.width, image.height))
    assert ImageChops.difference(strip, Image.new("RGB", strip.size, (255, 255, 255))).getbbox()
    page_area = image.crop((0, 0, 400, 200))
    assert ImageChops.difference(page_area, Image.open(shot).convert("RGB")).getbbox(), (
        "the box has to stay visible below the caption"
    )


def test_nothing_is_written_without_boxes(tmp_path: Path) -> None:
    shot = page(tmp_path)
    assert draw_annotations(shot, tmp_path / "x.png", [], css_width=400) is None


def test_annotate_findings_stops_at_the_per_page_limit(tmp_path: Path) -> None:
    shot = page(tmp_path, (600, 400))
    found = [
        finding("dead link", severity=Severity.MAJOR, check="links", screenshot=shot)
        for _ in range(3)
    ]
    for item in found:
        item.annotations = [Annotation(5, 5, 50, 20, "spot")]
    written = annotate_findings(found, tmp_path / "annotated", {found[0].page_url: 600},
                                limit_per_page=2)
    assert written == 2
    assert found[0].screenshot != shot
    assert found[0].evidence["original_screenshot"] == str(shot)
    assert found[2].screenshot == shot, "the third finding is left as the plain capture"
    assert all(p.stat().st_size > 1000 for p in (tmp_path / "annotated").glob("*.png"))


# ---------------------------------------------------------------- live window captures


def window(tmp_path: Path) -> Path:
    """A grabbed browser: dark strip down to y=80, then the page band from (8, 80)."""
    path = tmp_path / "page-window.png"
    image = Image.new("RGB", (1296, 988), (255, 255, 255))
    ImageDraw.Draw(image).rectangle([0, 0, 1296, 80], fill=(24, 24, 24))
    image.save(path)
    return path


def _window_shot(path: Path) -> WindowShot:
    return WindowShot(path, (8, 80, 1280, 900), 1280.0, 900.0)


def test_a_box_on_a_window_capture_is_placed_below_the_browser_strip(tmp_path: Path) -> None:
    shot = window(tmp_path)
    out = draw_annotations(
        source=shot,
        target=tmp_path / "on-window.png",
        annotations=[Annotation(100, 100, 200, 80, "no focus ring")],
        css_width=1280,
        origin=(8, 80),
        band=(1280, 900),
    )
    with Image.open(out) as handle:
        marked = handle.convert("RGB")
    box = ImageChops.difference(marked.crop((0, 0, 1296, 988)), Image.open(shot).convert("RGB")).getbbox()
    assert box is not None
    # CSS (100,100)-(300,180) at 1x, plus the band origin: (108,180)-(308,260), label above
    assert box[0] >= 100 and box[0] <= 112
    assert 150 <= box[1] <= 185, "the label sits above the box, still inside the page band"
    assert box[2] >= 300 and box[3] >= 255


def test_a_first_screen_problem_is_reported_on_the_live_window(tmp_path: Path) -> None:
    shot = page(tmp_path, (1280, 2000))
    grab = window(tmp_path)
    found = [
        finding("no focus ring", severity=Severity.MAJOR, check="accessibility", screenshot=shot)
    ]
    found[0].annotations = [Annotation(100, 100, 200, 80, "Apply coupon")]
    annotate_findings(found, tmp_path / "annotated", {found[0].page_url: 1280},
                      window_shots={str(shot): _window_shot(grab)})
    assert found[0].evidence["capture"] == "live browser window"
    with Image.open(found[0].screenshot) as handle:
        image = handle.convert("RGB")
    assert image.width == 1296, "the report image is the whole window, frame included"
    strip = image.crop((0, 0, 1296, 80))
    assert ImageChops.difference(strip, Image.new("RGB", strip.size, (24, 24, 24))).getbbox() is None, (
        "the address bar has to survive untouched into the report"
    )


def test_a_problem_below_the_fold_stays_on_the_full_page_render(tmp_path: Path) -> None:
    shot = page(tmp_path, (1280, 2000))
    found = [
        finding("hidden content", severity=Severity.MAJOR, check="layout", screenshot=shot)
    ]
    found[0].annotations = [Annotation(100, 1500, 400, 60, "clipped")]
    annotate_findings(found, tmp_path / "annotated", {found[0].page_url: 1280},
                      window_shots={str(shot): _window_shot(window(tmp_path))})
    assert found[0].evidence["capture"] == "full page render"
    with Image.open(found[0].screenshot) as handle:
        assert handle.width == 1280, "the whole page is drawn, not the first screen of it"
