"""Screenshot annotation: draw the problem area onto a page capture.

Playwright captures full-page shots at ``device_scale_factor`` pixels per CSS pixel,
so the CSS-space rectangles produced by the checks are scaled before drawing. A live
window capture (see :mod:`bughunter.windowcapture`) is scaled the same way, but its page
starts below the browser's own strip, so the boxes are placed from that band instead of
from the top-left of the image.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Iterable, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

from bughunter.models import Annotation, Finding, Severity
from bughunter.windowcapture import WindowShot

SEVERITY_COLORS = {
    Severity.CRITICAL: (220, 38, 38),
    Severity.MAJOR: (234, 88, 12),
    Severity.MINOR: (202, 138, 4),
    Severity.COSMETIC: (37, 99, 235),
}
LINE_WIDTH = 3
LABEL_HEIGHT = 22
MIN_BOX = 12

#: A full-page capture of a page that overflows sideways, or of a long page shot at a
#: phone's 3x scale, can run to tens of megabytes (and a PDF report with it). Reports
#: are read on screen, so captures are downscaled to this pixel budget when stored.
MAX_IMAGE_PIXELS = 6_000_000


def fit_to_budget(path: Path) -> Path:
    """Shrink a saved capture in place when it exceeds :data:`MAX_IMAGE_PIXELS`."""
    try:
        with Image.open(path) as handle:
            width, height = handle.size
            if width * height <= MAX_IMAGE_PIXELS:
                return path
            ratio = math.sqrt(MAX_IMAGE_PIXELS / (width * height))
            size = (max(1, round(width * ratio)), max(1, round(height * ratio)))
            resized = handle.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    except (OSError, ValueError, Image.DecompressionBombError):
        return path
    resized.save(path, "PNG", optimize=True)
    return path


def _font(size: int = 14) -> ImageFont.ImageFont:
    for candidate in (
        "arial.ttf",
        "segoeui.ttf",
        "DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


def scale_factor(
    image_width: int, css_width: float, image_height: int = 0, css_height: float = 0
) -> float:
    """CSS pixels -> image pixels, using the wider of the two available ratios."""
    if css_width > 0 and image_width > 0:
        return image_width / css_width
    if css_height > 0 and image_height > 0:
        return image_height / css_height
    return 1.0


def draw_annotations(
    source: Path,
    target: Path,
    annotations: Sequence[Annotation],
    css_width: float,
    css_height: float = 0,
    severity: Severity = Severity.MAJOR,
    caption: str = "",
    origin: tuple[float, float] = (0.0, 0.0),
    band: Optional[tuple[float, float]] = None,
) -> Optional[Path]:
    """Return ``target`` holding ``source`` with each annotation boxed.

    ``source`` is normally a full-page capture, where the page starts at the top-left of
    the image. A live-window capture has the browser's own strip above the page, so
    ``band`` is the page area inside that image and ``origin`` where it starts; boxes are
    then measured from there and anything outside the visible page is left off.
    """
    if not annotations or not source.is_file():
        return None
    try:
        with Image.open(source) as handle:
            image = handle.convert("RGBA")
    except (OSError, Image.DecompressionBombError):
        return None

    scale = band[0] / css_width if band and css_width > 0 else scale_factor(
        image.width, css_width, image.height, css_height
    )
    left_edge, top_edge = origin
    right_edge = left_edge + (band[0] if band else float(image.width))
    bottom_edge = top_edge + (band[1] if band else float(image.height))
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    color = SEVERITY_COLORS.get(severity, (234, 88, 12))
    font = _font(max(12, int(14 * scale)))

    for index, annotation in enumerate(annotations, start=1):
        left = left_edge + annotation.x * scale
        top = top_edge + annotation.y * scale
        right = left_edge + (annotation.x + annotation.width) * scale
        bottom = top_edge + (annotation.y + annotation.height) * scale
        if bottom <= top_edge or top >= bottom_edge or right <= left_edge or left >= right_edge:
            continue
        left = max(left_edge, min(left, right_edge - 2))
        top = max(top_edge, min(top, bottom_edge - 2))
        right = min(right_edge, right)
        bottom = min(bottom_edge, bottom)
        if right - left < MIN_BOX or bottom - top < MIN_BOX:
            left = max(left_edge, left - MIN_BOX)
            right = min(right_edge, right + MIN_BOX)
            top = max(top_edge, top - MIN_BOX)
            bottom = min(bottom_edge, bottom + MIN_BOX)
        if right <= left or bottom <= top:
            continue
        line = max(1, int(LINE_WIDTH * scale))
        draw.rectangle([left, top, right, bottom], outline=color + (255,), width=line)
        draw.rectangle(
            [left, top, right, min(bottom, top + 6 * scale)], fill=color + (70,)
        )
        label = f"{index} {annotation.label}".strip()[:60]
        if label:
            label_top = max(top_edge, top - LABEL_HEIGHT * scale)
            label_right = min(right_edge, left + len(label) * 8 * scale + 10)
            if label_right > left:
                draw.rectangle(
                    [left, label_top, label_right, label_top + LABEL_HEIGHT * scale],
                    fill=color + (230,),
                )
                draw.text(
                    (left + 5 * scale, label_top + 3 * scale),
                    label,
                    fill=(255, 255, 255, 255),
                    font=font,
                )

    if caption:
        strip_height = int(30 * scale)
        canvas = Image.new("RGBA", (image.width, image.height + strip_height), (255, 255, 255, 255))
        canvas.paste(image, (0, 0), image)
        canvas.paste(overlay, (0, 0), overlay)
        header = ImageDraw.Draw(canvas)
        header.rectangle([0, image.height, canvas.width, canvas.height], fill=(17, 24, 39, 255))
        header.text((8 * scale, image.height + 6 * scale), caption[:180], fill=(255, 255, 255, 255), font=font)
        image = canvas
    else:
        image = Image.alpha_composite(image, overlay)

    target.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(target, "PNG", optimize=True)
    return target


def caption_for(finding: Finding) -> str:
    return f"[{finding.severity.value}] {finding.title} - {finding.category.value}"


def _in_view(annotations: Sequence[Annotation], window: WindowShot) -> bool:
    """Whether every box fits the page area a live-window capture can show."""
    return all(
        annotation.y >= 0
        and annotation.y + annotation.height <= window.css_height
        and annotation.x + annotation.width > 0
        and annotation.x < window.css_width
        for annotation in annotations
    )


def annotate_findings(
    findings: Iterable[Finding],
    out_dir: Path,
    css_width_by_page: dict[str, float],
    limit_per_page: int = 4,
    window_shots: Optional[dict[str, WindowShot]] = None,
) -> int:
    """Write one annotated screenshot per finding that carries annotation boxes.

    A finding whose boxes are all inside the first screen is drawn on the live-window
    capture when the scan took one, because that is what a tester photographs: the
    browser frame, the address bar and the page as it stands. Anything further down can
    only be shown on the full-page render.
    """
    shots = window_shots or {}
    out_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    per_page: dict[str, int] = {}
    for finding in findings:
        if not finding.annotations or finding.screenshot is None:
            continue
        if per_page.get(finding.page_url, 0) >= limit_per_page:
            continue
        if not finding.screenshot.is_file():
            continue
        per_page[finding.page_url] = per_page.get(finding.page_url, 0) + 1
        target = out_dir / f"{finding.id}-annotated.png"
        original = finding.screenshot
        window = shots.get(str(original))
        on_window = window is not None and _in_view(finding.annotations, window)
        result = draw_annotations(
            source=window.path if on_window else original,
            target=target,
            annotations=finding.annotations,
            css_width=window.css_width if on_window else css_width_by_page.get(finding.page_url, 0.0),
            severity=finding.severity,
            caption=caption_for(finding),
            origin=(window.band[0], window.band[1]) if on_window else (0.0, 0.0),
            band=(window.band[2], window.band[3]) if on_window else None,
        )
        if result:
            finding.evidence["original_screenshot"] = str(original)
            finding.evidence["capture"] = (
                "live browser window" if on_window else "full page render"
            )
            finding.screenshot = result
            written += 1
    return written
