"""Report rendering: HTML, PDF, JSON and CSV from one :class:`ScanResult`.

The HTML is self-contained (inline CSS, screenshots referenced by relative path) so the
report folder can be zipped and mailed as it is. PDF uses Playwright's own print engine
on that same HTML, which keeps the two exports in step.
"""

from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from bughunter import DISPLAY_NAME, scoring, testbirds
from bughunter.config import DEVICE_PROFILES, browser_label
from bughunter.models import Finding, SEVERITY_ORDER, ScanResult

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
FORMATS = ("html", "pdf", "json", "csv")
ASSET_DIRS = ("screenshots", "annotated")


def _copy_assets(source: Optional[Path], target: Path) -> None:
    """Carry the screenshots along so an exported report folder stays self-contained."""
    if source is None:
        return
    origin = Path(source).resolve()
    if origin == target.resolve():
        return
    for name in ASSET_DIRS:
        folder = origin / name
        if folder.is_dir():
            shutil.copytree(folder, target / name, dirs_exist_ok=True)


def shorturl(url: str, limit: int = 64) -> str:
    """Path + query only, so table cells stay readable."""
    parts = urlsplit(str(url))
    label = parts.netloc + parts.path if parts.netloc else str(url)
    if parts.query:
        label += "?" + parts.query
    return label if len(label) <= limit else "…" + label[-limit:]


def _relpath(target: Any, base: Optional[Path]) -> str:
    """Screenshot path relative to the report file, so the folder stays portable."""
    path = Path(str(target))
    if base is None:
        return path.as_posix()
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _clip(value: Any, limit: int = 220) -> str:
    text = json.dumps(value, default=str) if isinstance(value, (dict, list)) else str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _localdate(value: Any) -> str:
    if isinstance(value, datetime):
        local = value.astimezone() if value.tzinfo else value
        return local.strftime("%Y-%m-%d %H:%M")
    return str(value)


def _environment() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["shorturl"] = shorturl
    env.filters["relpath"] = _relpath
    env.filters["clip"] = _clip
    env.filters["localdate"] = _localdate
    env.filters["browserlabel"] = browser_label
    return env


def template_context(result: ScanResult) -> dict[str, Any]:
    """Everything the template needs, measured from the merged findings."""
    findings = result.findings
    grouped = result.group_by_page()
    pages = len(result.crawled_urls) or len({p.url for p in result.pages})
    gallery: dict[str, list[Path]] = {}
    per_page: dict[tuple[str, str, str], int] = {}
    for finding in findings:
        for url in finding.occurrences:
            for page in result.pages:
                if page.url == url:
                    key = (page.url, page.device, page.browser)
                    per_page[key] = per_page.get(key, 0) + 1
    for page in result.pages:
        shots = [Path(page.screenshot)] if page.screenshot and Path(page.screenshot).is_file() else []
        # the photographed window is the only capture with a tab strip and an address bar
        if page.window_screenshot and Path(page.window_screenshot).is_file():
            shots.append(Path(page.window_screenshot))
        if shots:
            gallery.setdefault(page.device, []).extend(shots)
    return {
        "product": DISPLAY_NAME,
        "result": result,
        "summary": scoring.summary(findings, pages),
        "grouped": grouped,
        "gallery": gallery,
        "device_widths": {name: profile["width"] for name, profile in DEVICE_PROFILES.items()},
        "per_page": per_page,
        "tb_fields": {finding.id: testbirds.fields_for(finding) for finding in findings},
        "severities": [severity.value for severity in SEVERITY_ORDER],
        "polite": bool(result.config.get("polite", True)),
        "generated_at": datetime.now(timezone.utc),
    }


def render_html(result: ScanResult) -> str:
    return _environment().get_template("report.html.jinja").render(**template_context(result))


def write_json(result: ScanResult, path: Path) -> Path:
    payload = result.as_dict()
    # the form's three lists travel with each finding, so a spreadsheet or another tool
    # never has to re-derive them and disagree with the report
    for item, finding in zip(payload["findings"], result.sorted_findings()):
        item["testbirds"] = testbirds.fields_for(finding)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path


CSV_COLUMNS = (
    "id",
    "title",
    "severity",
    "category",
    "check",
    "page_url",
    "devices",
    "browsers",
    "occurrences",
    "steps",
    "expected",
    "actual",
    "suggested_fix",
    "elements",
    "screenshot",
    "review_label",
    "tb_category",
    "tb_occurrence",
    "tb_severity",
)


def _csv_row(finding: Finding) -> dict[str, str]:
    fields = testbirds.fields_for(finding)
    return {
        "id": finding.id,
        "title": finding.title,
        "severity": finding.severity.value,
        "category": finding.category.value,
        "check": finding.check,
        "page_url": finding.page_url,
        "devices": " + ".join(finding.scope["devices"]),
        "browsers": ", ".join(finding.scope["browsers"]),
        "occurrences": "; ".join(finding.occurrences),
        "steps": " ".join(finding.steps),
        "expected": finding.expected,
        "actual": finding.actual,
        "suggested_fix": finding.suggested_fix,
        "elements": "; ".join(finding.elements),
        "screenshot": str(finding.screenshot) if finding.screenshot else "",
        "review_label": finding.review_label,
        "tb_category": fields["category"],
        "tb_occurrence": fields["occurrence"],
        "tb_severity": fields["severity"],
    }


def write_csv(result: ScanResult, path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for finding in result.sorted_findings():
            writer.writerow(_csv_row(finding))
    return path


def write_html(result: ScanResult, path: Path) -> Path:
    path.write_text(render_html(result), encoding="utf-8")
    return path


def write_pdf(html_path: Path, pdf_path: Path) -> Path:
    """Print the rendered HTML with Chromium so the PDF matches what reviewers see."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(html_path.resolve().as_uri(), wait_until="load")
            page.wait_for_timeout(250)
            # folded "Technical evidence" is not printed: the PDF stays a triage
            # document, and the HTML, JSON and CSV carry every detail
            page.pdf(
                path=str(pdf_path),
                format="A4",
                print_background=True,
                margin={"top": "12mm", "bottom": "14mm", "left": "10mm", "right": "10mm"},
                display_header_footer=True,
                header_template="<div></div>",
                footer_template=(
                    f"<div style='font-size:9px;color:#6b7280;width:100%;text-align:center;"
                    f"padding:0 10mm'>{DISPLAY_NAME} &middot; page <span class='pageNumber'></span>"
                    " of <span class='totalPages'></span></div>"
                ),
            )
        finally:
            browser.close()
    return pdf_path


def write_reports(
    result: ScanResult,
    out_dir: Optional[Path] = None,
    formats: Iterable[str] = FORMATS,
) -> dict[str, Path]:
    """Render the requested formats into ``out_dir`` (default: the scan's own folder)."""
    wanted = [name.strip().lower() for name in formats if name and name.strip()]
    unknown = [name for name in wanted if name not in FORMATS]
    if unknown:
        raise ValueError(f"unknown report format(s): {', '.join(unknown)}")
    target = Path(out_dir) if out_dir else (result.output_dir or Path("reports") / result.scan_id)
    target.mkdir(parents=True, exist_ok=True)
    _copy_assets(result.output_dir, target)
    result.output_dir = target

    written: dict[str, Path] = {}
    if "json" in wanted:
        written["json"] = write_json(result, target / "report.json")
    if "csv" in wanted:
        written["csv"] = write_csv(result, target / "findings.csv")
    if "html" in wanted or "pdf" in wanted:
        html_path = write_html(result, target / "report.html")
        written["html"] = html_path
        if "pdf" in wanted:
            try:
                written["pdf"] = write_pdf(html_path, target / "report.pdf")
            except Exception as error:  # pragma: no cover - browser specific
                result.errors.append(f"PDF export failed: {str(error).splitlines()[0]}")
    return written
