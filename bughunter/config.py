"""Scan configuration: defaults, device profiles and YAML persistence."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Optional, Sequence

import yaml

PROFILE_NAMES = ("desktop", "laptop", "tablet", "mobile")

DEVICE_PROFILES: dict[str, dict[str, Any]] = {
    "desktop": {"width": 1920, "height": 1080, "dpr": 1, "mobile": False, "user_agent": "desktop"},
    "laptop": {"width": 1366, "height": 768, "dpr": 1, "mobile": False, "user_agent": "desktop"},
    "tablet": {"width": 768, "height": 1024, "dpr": 2, "mobile": True, "user_agent": "mobile"},
    "mobile": {"width": 390, "height": 844, "dpr": 3, "mobile": True, "user_agent": "mobile"},
}

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

#: Engines Playwright installs and drives itself.
PLAYWRIGHT_ENGINES = ("chromium", "firefox", "webkit")

#: Chromium-based browsers that are already installed on this machine instead of
#: Playwright's own build. The key is what ``--browser`` accepts; ``launcher`` is the
#: Playwright engine used to drive it, and ``paths`` are the usual install locations.
EXTERNAL_BROWSERS: dict[str, dict[str, Any]] = {
    "operagx": {
        "label": "Opera GX",
        "launcher": "chromium",
        "env": "BUGHUNTER_OPERAGX_PATH",
        "paths": (
            "%LOCALAPPDATA%/Programs/Opera GX/opera_gx.exe",
            "%LOCALAPPDATA%/Programs/Opera GX/opera.exe",
            "%PROGRAMFILES%/Opera GX/opera_gx.exe",
            "/Applications/Opera GX.app/Contents/MacOS/Opera GX",
            "/usr/bin/opera-gx",
            "~/snap/opera-gx/current/opera-gx",
        ),
    },
}

#: Every name ``--browser`` accepts.
BROWSERS = PLAYWRIGHT_ENGINES + tuple(EXTERNAL_BROWSERS)

BROWSER_LABELS: dict[str, str] = {
    "chromium": "Chromium",
    "firefox": "Firefox",
    "webkit": "WebKit",
    **{name: spec["label"] for name, spec in EXTERNAL_BROWSERS.items()},
}


def browser_label(name: str) -> str:
    """Human-readable name for a browser key, for reports and the UI."""
    return BROWSER_LABELS.get(name, name)


def browser_executable(name: str) -> Optional[Path]:
    """Absolute path to an externally installed browser, or ``None`` if not found.

    Playwright's own engines need no path and always return ``None``.
    """
    spec = EXTERNAL_BROWSERS.get(name)
    if spec is None:
        return None
    override = os.environ.get(spec["env"], "").strip()
    candidates = [override] if override else []
    candidates.extend(spec["paths"])
    for candidate in candidates:
        expanded = Path(os.path.expandvars(os.path.expanduser(candidate)))
        if expanded.is_file():
            return expanded
    return None


def is_browser_available(name: str) -> bool:
    """Can this machine launch that browser right now?

    Playwright's own engines count as available here; whether their browser build is
    actually downloaded is reported by the scan itself when a launch fails.
    """
    if name in PLAYWRIGHT_ENGINES:
        return True
    return browser_executable(name) is not None


def browser_options() -> list[dict[str, Any]]:
    """Every selectable browser with its display name and whether it can run here."""
    return [
        {
            "name": name,
            "label": browser_label(name),
            "available": is_browser_available(name),
            "external": name in EXTERNAL_BROWSERS,
        }
        for name in BROWSERS
    ]


def device_options() -> list[dict[str, Any]]:
    """Device profiles with the resolution and class a tester needs to choose between them."""
    return [
        {
            "name": name,
            "label": name.capitalize(),
            "size": f"{profile['width']} \u00d7 {profile['height']}",
            "mobile": bool(profile["mobile"]),
            "dpr": profile["dpr"],
        }
        for name, profile in DEVICE_PROFILES.items()
    ]


def check_options() -> list[dict[str, Any]]:
    """Each check with the one-line description the UI shows under the toggle."""
    return [{"name": name, "hint": CHECK_HINTS.get(name, "")} for name in ALL_CHECKS]


def require_browser(name: str) -> None:
    """Fail before a scan starts when a requested browser cannot be launched."""
    if name in PLAYWRIGHT_ENGINES:
        return
    spec = EXTERNAL_BROWSERS.get(name)
    if spec is None:
        raise ValueError(f"unknown browser {name!r}; choose from {list(BROWSERS)}")
    if browser_executable(name) is None:
        raise ValueError(
            f"{spec['label']} was not found. Install it, or set {spec['env']} to its "
            f"executable, or drop it from --browser (available: {list(BROWSERS)})."
        )


#: Check modules that make up a full scan, in execution order.
ALL_CHECKS = (
    "links",
    "console",
    "layout",
    "images",
    "accessibility",
    "content",
    "interactive",
    "performance",
    "seo",
    "responsive",
)

#: One line per check, shown where a human chooses which checks to run.
CHECK_HINTS: dict[str, str] = {
    "links": "Links that 404, redirect chains and loops, off-site links checked with HEAD only",
    "console": "JavaScript errors, failed requests and mixed content",
    "layout": "Horizontal scroll, overlapping elements, clipped text",
    "images": "Missing alt text, broken loads, files that are too big",
    "accessibility": "axe-core rules, contrast, labels, heading order, keyboard focus",
    "content": "Placeholder copy, doubled words, empty list items",
    "interactive": "Dead buttons, tabs and dropdowns - only safe elements are touched",
    "performance": "Load time, LCP, page weight and request count against budget",
    "seo": "Titles, descriptions, canonical and duplicates across the site",
    "responsive": "The same page compared across device profiles",
}

DEFAULTS: dict[str, Any] = {
    "url": "",
    "max_pages": 15,
    "max_depth": 2,
    "allowed_domains": [],
    "devices": ["desktop", "mobile"],
    "browsers": ["chromium"],
    "polite": True,
    "requests_per_second": 1.5,
    "respect_robots_txt": True,
    "submit_forms": False,
    "allow_login": False,
    "check": list(ALL_CHECKS),
    "headless": True,
    "page_timeout_s": 25.0,
    "navigation_wait_ms": 1200,
    "output_dir": "reports",
    "db_path": "bughunter.sqlite3",
    "config_path": "bughunter.yaml",
    #: The Entry Test lets a tester submit three bugs, so that many are recommended.
    "max_bugs_per_report": 3,
    "external_link_timeout_s": 10.0,
    "image_max_bytes": 250_000,
    "page_weight_warn_mb": 4.0,
    "load_time_warn_s": 3.0,
    "lcp_warn_ms": 2500,
    "axe_path": None,
}


@dataclass
class ScanConfig:
    """Validated, serialisable settings for one scan."""

    url: str = DEFAULTS["url"]
    max_pages: int = DEFAULTS["max_pages"]
    max_depth: int = DEFAULTS["max_depth"]
    allowed_domains: list[str] = field(default_factory=list)
    devices: list[str] = field(default_factory=lambda: list(DEFAULTS["devices"]))
    browsers: list[str] = field(default_factory=lambda: list(DEFAULTS["browsers"]))
    polite: bool = DEFAULTS["polite"]
    requests_per_second: float = DEFAULTS["requests_per_second"]
    respect_robots_txt: bool = DEFAULTS["respect_robots_txt"]
    submit_forms: bool = DEFAULTS["submit_forms"]
    allow_login: bool = DEFAULTS["allow_login"]
    check: list[str] = field(default_factory=lambda: list(ALL_CHECKS))
    headless: bool = DEFAULTS["headless"]
    page_timeout_s: float = DEFAULTS["page_timeout_s"]
    navigation_wait_ms: int = DEFAULTS["navigation_wait_ms"]
    output_dir: str = DEFAULTS["output_dir"]
    db_path: str = DEFAULTS["db_path"]
    config_path: str = DEFAULTS["config_path"]
    max_bugs_per_report: int = DEFAULTS["max_bugs_per_report"]
    external_link_timeout_s: float = DEFAULTS["external_link_timeout_s"]
    image_max_bytes: int = DEFAULTS["image_max_bytes"]
    page_weight_warn_mb: float = DEFAULTS["page_weight_warn_mb"]
    load_time_warn_s: float = DEFAULTS["load_time_warn_s"]
    lcp_warn_ms: int = DEFAULTS["lcp_warn_ms"]
    axe_path: Optional[str] = None

    def __post_init__(self) -> None:
        self.validate()

    @property
    def effective_allowed_domains(self) -> list[str]:
        """Domains this scan may crawl: always the start host, plus any extras."""
        from urllib.parse import urlparse

        domains: list[str] = []
        host = urlparse(self.url).hostname
        if host:
            domains.append(host.lower())
        for domain in self.allowed_domains:
            cleaned = domain.lower().lstrip(".")
            if cleaned and cleaned not in domains:
                domains.append(cleaned)
        return domains

    @property
    def delay_seconds(self) -> float:
        """Minimum pause between page loads; polite mode caps at 2 req/s."""
        rate = self.requests_per_second
        if self.polite:
            rate = min(rate, 2.0)
        return 1.0 / max(rate, 0.1)

    def validate(self) -> None:
        if not self.url:
            raise ValueError("a target url is required")
        if not self.url.startswith(("http://", "https://")):
            raise ValueError(f"url must start with http:// or https://, got {self.url!r}")
        if self.max_pages < 1:
            raise ValueError("max_pages must be at least 1")
        if self.max_depth < 0:
            raise ValueError("max_depth cannot be negative")
        if self.max_bugs_per_report < 1:
            raise ValueError("max_bugs_per_report must be at least 1")
        unknown_devices = [d for d in self.devices if d not in DEVICE_PROFILES]
        if unknown_devices:
            raise ValueError(
                f"unknown device profile(s) {unknown_devices}; "
                f"choose from {sorted(DEVICE_PROFILES)}"
            )
        unknown_browsers = [b for b in self.browsers if b not in BROWSERS]
        if unknown_browsers:
            raise ValueError(f"unknown browser(s) {unknown_browsers}; choose from {list(BROWSERS)}")
        unknown_checks = [c for c in self.check if c not in ALL_CHECKS]
        if unknown_checks:
            raise ValueError(f"unknown check(s) {unknown_checks}; choose from {list(ALL_CHECKS)}")
        if not self.devices or not self.browsers or not self.check:
            raise ValueError("devices, browsers and check must each contain at least one entry")

    def enabled(self, check: str) -> bool:
        return check in self.check

    def device_profile(self, name: str) -> dict[str, Any]:
        profile = dict(DEVICE_PROFILES[name])
        profile["user_agent"] = DESKTOP_UA if profile["user_agent"] == "desktop" else MOBILE_UA
        return profile

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScanConfig":
        known = {f.name for f in fields(cls)}
        payload = {k: v for k, v in data.items() if k in known and v is not None}
        return cls(**payload)

    @classmethod
    def from_yaml(cls, path: Path | str, overrides: Optional[dict[str, Any]] = None) -> "ScanConfig":
        file = Path(path)
        data: dict[str, Any] = {}
        if file.is_file():
            loaded = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"{file} must contain a YAML mapping")
            data = loaded
        if overrides:
            data = deep_merge(data, overrides)
        data.setdefault("config_path", str(file))
        return cls.from_dict(data)

    def to_yaml(self, path: Path | str) -> Path:
        file = Path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(
            yaml.safe_dump(self.as_dict(), sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        return file


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` onto ``base`` without mutating either."""
    merged = dict(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def coerce_list(value: Any) -> list[str]:
    """Split CLI-style ``a,b,c`` arguments into a list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, Sequence):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value)]
