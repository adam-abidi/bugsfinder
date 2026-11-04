"""SQLite persistence for scans, findings and scan-to-scan diffs."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from bughunter.models import Annotation, Category, Finding, PageResult, ScanResult, Severity
from bughunter.testbirds import BugDraft

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    scan_id       TEXT PRIMARY KEY,
    target_url    TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    duration_s    REAL,
    score         REAL,
    pages_crawled INTEGER,
    finding_count INTEGER,
    output_dir    TEXT,
    config_json   TEXT,
    devices_json  TEXT,
    browsers_json TEXT,
    crawled_json  TEXT,
    skipped_json  TEXT,
    errors_json   TEXT
);
CREATE TABLE IF NOT EXISTS findings (
    id            TEXT NOT NULL,
    scan_id       TEXT NOT NULL REFERENCES scans(scan_id) ON DELETE CASCADE,
    fingerprint   TEXT NOT NULL,
    title         TEXT NOT NULL,
    severity      TEXT NOT NULL,
    category      TEXT NOT NULL,
    page_url      TEXT NOT NULL,
    device        TEXT,
    browser       TEXT,
    check_name    TEXT,
    steps_json    TEXT,
    expected      TEXT,
    actual        TEXT,
    suggested_fix TEXT,
    elements_json TEXT,
    annotations_json TEXT,
    evidence_json TEXT,
    occurrences_json TEXT,
    screenshot    TEXT,
    review_label  TEXT,
    PRIMARY KEY (scan_id, id)
);
CREATE INDEX IF NOT EXISTS findings_scan ON findings(scan_id);
CREATE INDEX IF NOT EXISTS findings_fingerprint ON findings(fingerprint);
CREATE TABLE IF NOT EXISTS page_results (
    scan_id     TEXT NOT NULL REFERENCES scans(scan_id) ON DELETE CASCADE,
    url         TEXT NOT NULL,
    device      TEXT,
    browser     TEXT,
    status      INTEGER,
    load_ms     REAL,
    lcp_ms      REAL,
    requests    INTEGER,
    bytes       INTEGER,
    screenshot  TEXT,
    window_shot TEXT,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS page_results_scan ON page_results(scan_id);
CREATE TABLE IF NOT EXISTS testbirds_drafts (
    scan_id     TEXT NOT NULL REFERENCES scans(scan_id) ON DELETE CASCADE,
    finding_id  TEXT NOT NULL,
    draft_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (scan_id, finding_id)
);
CREATE INDEX IF NOT EXISTS testbirds_drafts_scan ON testbirds_drafts(scan_id);
"""


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database file was first created."""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(scans)")}
    for column in ("devices_json", "browsers_json", "crawled_json", "skipped_json", "errors_json"):
        if column not in existing:
            conn.execute(f"ALTER TABLE scans ADD COLUMN {column} TEXT")
    page_columns = {row["name"] for row in conn.execute("PRAGMA table_info(page_results)")}
    if "detail_json" not in page_columns:
        conn.execute("ALTER TABLE page_results ADD COLUMN detail_json TEXT")
    if "window_shot" not in page_columns:
        conn.execute("ALTER TABLE page_results ADD COLUMN window_shot TEXT")


def _migrate_findings_key(conn: sqlite3.Connection) -> None:
    """Re-key the findings table on (scan_id, id).

    A finding id is a hash of its fingerprint, so the same defect gets the same id in
    every scan. While the primary key was ``id`` alone, a second scan of a site
    overwrote the first scan's rows and history/diff quietly lost the baseline.
    """
    info = conn.execute("PRAGMA table_info(findings)").fetchall()
    if [row["name"] for row in info if row["pk"]] != ["id"]:
        return
    names = ", ".join(f'"{row["name"]}"' for row in info)
    conn.execute("DROP INDEX IF EXISTS findings_scan")
    conn.execute("DROP INDEX IF EXISTS findings_fingerprint")
    conn.execute("ALTER TABLE findings RENAME TO findings_old_key")
    conn.executescript(SCHEMA)
    conn.execute(f"INSERT OR IGNORE INTO findings ({names}) SELECT {names} FROM findings_old_key")
    conn.execute("DROP TABLE findings_old_key")


@dataclass
class ScanSummary:
    """Row-level metadata for one stored scan."""

    scan_id: str
    target_url: str
    started_at: str
    finished_at: Optional[str]
    duration_s: Optional[float]
    score: Optional[float]
    pages_crawled: Optional[int]
    finding_count: int
    output_dir: Optional[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "target_url": self.target_url,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": self.duration_s,
            "score": self.score,
            "pages_crawled": self.pages_crawled,
            "finding_count": self.finding_count,
            "output_dir": self.output_dir,
        }


@dataclass
class ScanDiff:
    """Comparison of two scans keyed on finding fingerprint."""

    baseline_scan_id: str
    current_scan_id: str
    new: list[Finding]
    fixed: list[Finding]
    unchanged: list[Finding]
    changed: list[tuple[Finding, Finding]]

    @property
    def counts(self) -> dict[str, int]:
        return {
            "new": len(self.new),
            "fixed": len(self.fixed),
            "unchanged": len(self.unchanged),
            "changed": len(self.changed),
        }


class ScanStore:
    """Read/write access to the BugsFinder database."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            _migrate_findings_key(conn)
            conn.executescript(SCHEMA)
            _ensure_columns(conn)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def save_scan(self, result: ScanResult) -> None:
        """Insert (or replace) a scan with all of its findings and page telemetry."""
        with self._connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO scans
                   (scan_id, target_url, started_at, finished_at, duration_s, score,
                    pages_crawled, finding_count, output_dir, config_json,
                    devices_json, browsers_json, crawled_json, skipped_json, errors_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    result.scan_id,
                    result.target_url,
                    result.started_at.isoformat(),
                    result.finished_at.isoformat() if result.finished_at else None,
                    result.duration_seconds,
                    round(result.score, 1),
                    len(result.crawled_urls),
                    len(result.findings),
                    str(result.output_dir) if result.output_dir else None,
                    json.dumps(result.config),
                    json.dumps(result.devices),
                    json.dumps(result.browsers),
                    json.dumps(result.crawled_urls),
                    json.dumps(result.skipped_urls),
                    json.dumps(result.errors),
                ),
            )
            conn.execute("DELETE FROM findings WHERE scan_id = ?", (result.scan_id,))
            conn.execute("DELETE FROM page_results WHERE scan_id = ?", (result.scan_id,))
            conn.executemany(
                """INSERT OR REPLACE INTO findings
                   (id, scan_id, fingerprint, title, severity, category, page_url, device,
                    browser, check_name, steps_json, expected, actual, suggested_fix,
                    elements_json, annotations_json, evidence_json, occurrences_json,
                    screenshot, review_label)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [_finding_row(result.scan_id, f) for f in result.findings],
            )
            conn.executemany(
                """INSERT INTO page_results
                   (scan_id, url, device, browser, status, load_ms, lcp_ms, requests, bytes,
                    screenshot, window_shot, detail_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        result.scan_id,
                        page.url,
                        page.device,
                        page.browser,
                        page.status,
                        round(page.load_ms, 1),
                        page.lcp_ms,
                        page.requests,
                        page.transferred_bytes,
                        str(page.screenshot) if page.screenshot else None,
                        str(page.window_screenshot) if page.window_screenshot else None,
                        json.dumps(_page_detail(page)),
                    )
                    for page in result.pages
                ],
            )

    def list_scans(self, limit: int = 50) -> list[ScanSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                # rowid breaks ties, so a rescan inside the same second still lists newest first
                "SELECT * FROM scans ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_summary_from_row(row) for row in rows]

    def get_scan(self, scan_id: str) -> Optional[ScanSummary]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM scans WHERE scan_id = ?", (scan_id,)).fetchone()
        return _summary_from_row(row) if row else None

    def findings(self, scan_id: str) -> list[Finding]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM findings WHERE scan_id = ? ORDER BY rowid", (scan_id,)
            ).fetchall()
        return [_finding_from_row(row) for row in rows]

    def load_result(self, scan_id: str) -> Optional[ScanResult]:
        """Rehydrate a stored scan (findings and telemetry; screenshots by path)."""
        summary = self.get_scan(scan_id)
        if summary is None:
            return None
        findings = self.findings(scan_id)
        with self._connect() as conn:
            pages = conn.execute(
                "SELECT * FROM page_results WHERE scan_id = ? ORDER BY rowid", (scan_id,)
            ).fetchall()
            urls = conn.execute(
                "SELECT DISTINCT url FROM page_results WHERE scan_id = ?", (scan_id,)
            ).fetchall()
            config_row = conn.execute(
                "SELECT * FROM scans WHERE scan_id = ?", (scan_id,)
            ).fetchone()
        started = datetime.fromisoformat(summary.started_at)
        finished = (
            datetime.fromisoformat(summary.finished_at) if summary.finished_at else None
        )
        return ScanResult(
            scan_id=scan_id,
            target_url=summary.target_url,
            started_at=started,
            finished_at=finished,
            findings=findings,
            pages=[_page_from_row(row) for row in pages],
            crawled_urls=_json_list(config_row, "crawled_json") or [row["url"] for row in urls],
            skipped_urls=_json_list(config_row, "skipped_json"),
            errors=_json_list(config_row, "errors_json"),
            devices=_json_list(config_row, "devices_json") or sorted(
                {f.device for f in findings if f.device}
            ),
            browsers=_json_list(config_row, "browsers_json") or sorted(
                {f.browser for f in findings if f.browser}
            ),
            config=json.loads(config_row["config_json"] or "{}") if config_row else {},
            output_dir=Path(summary.output_dir) if summary.output_dir else None,
            score=summary.score or 0.0,
        )

    def set_review_label(self, scan_id: str, finding_id: str, label: str) -> None:
        """Record the human decision on whether an item is a bug or a usability problem."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE findings SET review_label = ? WHERE scan_id = ? AND id = ?",
                (label, scan_id, finding_id),
            )

    # --- Testbirds drafts -------------------------------------------------------

    def save_draft(self, draft: BugDraft) -> None:
        """Store one draft exactly as the tester left it, edits and all."""
        stamp = draft.updated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = draft.as_dict()
        payload["updated_at"] = stamp
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO testbirds_drafts"
                " (scan_id, finding_id, draft_json, updated_at) VALUES (?, ?, ?, ?)",
                (draft.scan_id, draft.finding_id, json.dumps(payload, default=str), stamp),
            )

    def save_drafts(self, drafts: Iterable[BugDraft]) -> int:
        written = 0
        for draft in drafts:
            self.save_draft(draft)
            written += 1
        return written

    def load_draft(self, scan_id: str, finding_id: str) -> Optional[BugDraft]:
        """The stored version of a draft, if the tester touched it."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT draft_json FROM testbirds_drafts WHERE scan_id = ? AND finding_id = ?",
                (scan_id, finding_id),
            ).fetchone()
        return _draft_from_row(row)

    def load_drafts(self, scan_id: str) -> list[BugDraft]:
        """Every stored draft for a scan, in the order they were saved."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT draft_json FROM testbirds_drafts WHERE scan_id = ? ORDER BY rowid",
                (scan_id,),
            ).fetchall()
        drafts: list[BugDraft] = []
        for row in rows:
            draft = _draft_from_row(row)
            if draft is not None:
                drafts.append(draft)
        return drafts

    def draft_ids(self, scan_id: str) -> list[str]:
        """Which findings of a scan already have a stored draft."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT finding_id FROM testbirds_drafts WHERE scan_id = ? ORDER BY rowid",
                (scan_id,),
            ).fetchall()
        return [row["finding_id"] for row in rows]

    def delete_draft(self, scan_id: str, finding_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM testbirds_drafts WHERE scan_id = ? AND finding_id = ?",
                (scan_id, finding_id),
            )
            deleted = cursor.rowcount
        return deleted > 0

    def diff(self, baseline_scan_id: str, current_scan_id: str) -> ScanDiff:
        """Classify findings between two scans as new, fixed, changed or unchanged."""
        baseline = {f.fingerprint(): f for f in self.findings(baseline_scan_id)}
        current = {f.fingerprint(): f for f in self.findings(current_scan_id)}
        new = [f for key, f in current.items() if key not in baseline]
        fixed = [f for key, f in baseline.items() if key not in current]
        unchanged: list[Finding] = []
        changed: list[tuple[Finding, Finding]] = []
        for key, current_finding in current.items():
            old = baseline.get(key)
            if old is None:
                continue
            if old.severity == current_finding.severity:
                unchanged.append(current_finding)
            else:
                changed.append((old, current_finding))
        return ScanDiff(
            baseline_scan_id=baseline_scan_id,
            current_scan_id=current_scan_id,
            new=new,
            fixed=fixed,
            unchanged=unchanged,
            changed=changed,
        )


def _page_detail(page: PageResult) -> dict[str, Any]:
    return {
        "console_errors": page.console_errors,
        "failed_requests": page.failed_requests,
        "mixed_content": page.mixed_content,
    }


def _json_list(row: Any, column: str) -> list[str]:
    if row is None or row[column] is None:
        return []
    try:
        value = json.loads(row[column])
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _finding_row(scan_id: str, finding: Finding) -> tuple[Any, ...]:
    return (
        finding.id,
        scan_id,
        finding.fingerprint(),
        finding.title,
        finding.severity.value,
        finding.category.value,
        finding.page_url,
        finding.device,
        finding.browser,
        finding.check,
        json.dumps(finding.steps),
        finding.expected,
        finding.actual,
        finding.suggested_fix,
        json.dumps(finding.elements),
        json.dumps([a.as_dict() for a in finding.annotations]),
        json.dumps(finding.evidence),
        json.dumps(finding.occurrences),
        str(finding.screenshot) if finding.screenshot else None,
        finding.review_label,
    )


def _finding_from_row(row: sqlite3.Row) -> Finding:
    annotations = [
        Annotation(a["x"], a["y"], a["width"], a["height"], a.get("label", ""))
        for a in json.loads(row["annotations_json"] or "[]")
    ]
    return Finding(
        id=row["id"],
        title=row["title"],
        severity=Severity.from_str(row["severity"]),
        category=Category.from_str(row["category"]),
        page_url=row["page_url"],
        device=row["device"] or "",
        browser=row["browser"] or "",
        steps=json.loads(row["steps_json"] or "[]"),
        expected=row["expected"] or "",
        actual=row["actual"] or "",
        suggested_fix=row["suggested_fix"] or "",
        check=row["check_name"] or "",
        elements=json.loads(row["elements_json"] or "[]"),
        annotations=annotations,
        screenshot=Path(row["screenshot"]) if row["screenshot"] else None,
        evidence=json.loads(row["evidence_json"] or "{}"),
        occurrences=json.loads(row["occurrences_json"] or "[]"),
        review_label=row["review_label"] or "needs-review",
    )


def _page_from_row(row: sqlite3.Row) -> PageResult:
    keys = row.keys()
    detail = json.loads(row["detail_json"] or "{}") if "detail_json" in keys else {}
    window = row["window_shot"] if "window_shot" in keys else None
    return PageResult(
        url=row["url"],
        device=row["device"] or "",
        browser=row["browser"] or "",
        status=row["status"],
        load_ms=row["load_ms"] or 0.0,
        lcp_ms=row["lcp_ms"],
        requests=row["requests"] or 0,
        transferred_bytes=row["bytes"] or 0,
        screenshot=Path(row["screenshot"]) if row["screenshot"] else None,
        window_screenshot=Path(window) if window else None,
        console_errors=list(detail.get("console_errors", [])),
        failed_requests=list(detail.get("failed_requests", [])),
        mixed_content=list(detail.get("mixed_content", [])),
    )


def _summary_from_row(row: sqlite3.Row) -> ScanSummary:
    return ScanSummary(
        scan_id=row["scan_id"],
        target_url=row["target_url"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        duration_s=row["duration_s"],
        score=row["score"],
        pages_crawled=row["pages_crawled"],
        finding_count=row["finding_count"] or 0,
        output_dir=row["output_dir"],
    )


def _draft_from_row(row: Any) -> Optional[BugDraft]:
    """Rehydrate a stored draft; unreadable JSON is dropped, not fatal."""
    if row is None:
        return None
    try:
        return BugDraft.from_dict(json.loads(row["draft_json"]))
    except (TypeError, ValueError, KeyError):
        return None
