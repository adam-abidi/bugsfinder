"""Configuration: defaults, validation, YAML round-trip and polite-mode maths."""

from __future__ import annotations

from pathlib import Path

import pytest

from bughunter.config import (
    ALL_CHECKS,
    BROWSERS,
    DEVICE_PROFILES,
    EXTERNAL_BROWSERS,
    PLAYWRIGHT_ENGINES,
    ScanConfig,
    browser_executable,
    browser_label,
    browser_options,
    coerce_list,
    deep_merge,
    is_browser_available,
    require_browser,
)


def test_defaults_are_polite_and_chromium_only() -> None:
    config = ScanConfig.from_dict({"url": "https://example.com"})
    assert config.polite is True
    assert config.respect_robots_txt is True
    assert config.submit_forms is False
    assert config.allow_login is False
    assert config.browsers == ["chromium"]
    assert config.devices == ["desktop", "mobile"]
    assert config.check == list(ALL_CHECKS)


@pytest.mark.parametrize("url", ["", "example.com", "ftp://example.com", "javascript:alert(1)"])
def test_rejects_urls_that_are_not_http(url: str) -> None:
    with pytest.raises(ValueError):
        ScanConfig.from_dict({"url": url})


def test_from_dict_ignores_unknown_keys_and_none_overrides() -> None:
    config = ScanConfig.from_dict(
        {"url": "https://example.com", "not_a_setting": 1, "max_pages": None}
    )
    assert config.max_pages == 15
    assert not hasattr(config, "not_a_setting")


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_pages": 0},
        {"max_depth": -1},
        {"devices": ["smarttv"]},
        {"browsers": ["explorer"]},
        {"check": ["magic"]},
        {"devices": [], "browsers": ["chromium"], "check": ["links"]},
    ],
)
def test_validate_rejects_bad_settings(overrides: dict) -> None:
    with pytest.raises(ValueError):
        ScanConfig.from_dict({"url": "https://example.com", **overrides})


def test_effective_allowed_domains_always_include_the_start_host() -> None:
    config = ScanConfig.from_dict({"url": "https://Shop.Example/a/b"})
    assert config.effective_allowed_domains == ["shop.example"]
    other = ScanConfig.from_dict(
        {"url": "https://shop.example", "allowed_domains": [".cdn.example", "other.test"]}
    )
    assert other.effective_allowed_domains == ["shop.example", "cdn.example", "other.test"]
    repeated = ScanConfig.from_dict(
        {"url": "https://shop.example", "allowed_domains": ["shop.example"]}
    )
    assert repeated.effective_allowed_domains == ["shop.example"]


def test_polite_mode_caps_the_rate_at_two_requests_per_second() -> None:
    fast = ScanConfig.from_dict(
        {"url": "https://example.com", "requests_per_second": 50, "polite": True}
    )
    assert fast.delay_seconds == pytest.approx(0.5)
    impolite = ScanConfig.from_dict(
        {"url": "https://example.com", "requests_per_second": 50, "polite": False}
    )
    assert impolite.delay_seconds == pytest.approx(0.02)


def test_yaml_round_trip_keeps_every_setting(tmp_path: Path) -> None:
    original = ScanConfig.from_dict(
        {
            "url": "https://example.com",
            "max_pages": 7,
            "devices": ["tablet"],
            "browsers": ["firefox", "webkit"],
            "check": ["links", "seo"],
            "polite": False,
            "output_dir": str(tmp_path / "out"),
        }
    )
    path = original.to_yaml(tmp_path / "profile.yaml")
    reloaded = ScanConfig.from_yaml(path)
    assert reloaded.as_dict() == {**original.as_dict(), "config_path": reloaded.config_path}
    assert reloaded.max_pages == 7
    assert reloaded.browsers == ["firefox", "webkit"]
    assert reloaded.check == ["links", "seo"]
    assert reloaded.polite is False


def test_yaml_overrides_win_and_nested_lists_are_replaced(tmp_path: Path) -> None:
    path = tmp_path / "profile.yaml"
    path.write_text("url: https://yaml.example\nmax_pages: 4\n", encoding="utf-8")
    config = ScanConfig.from_yaml(path, {"url": "https://cli.example", "devices": ["mobile"]})
    assert config.url == "https://cli.example"
    assert config.max_pages == 4
    assert config.devices == ["mobile"]
    assert config.config_path == str(path)


def test_yaml_mapping_is_required(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ValueError):
        ScanConfig.from_yaml(path)


def test_device_profile_resolves_the_user_agent() -> None:
    config = ScanConfig.from_dict({"url": "https://example.com"})
    desktop = config.device_profile("desktop")
    mobile = config.device_profile("mobile")
    assert desktop["width"] == 1920 and "Windows" in desktop["user_agent"]
    assert mobile["width"] == 390 and mobile["user_agent"] != desktop["user_agent"]
    assert set(DEVICE_PROFILES) == {"desktop", "laptop", "tablet", "mobile"}
    assert set(BROWSERS) == set(PLAYWRIGHT_ENGINES) | set(EXTERNAL_BROWSERS)


def test_external_browsers_are_labelled_and_locatable(monkeypatch, tmp_path: Path) -> None:
    marker = tmp_path / "opera_gx.exe"
    marker.write_bytes(b"")
    monkeypatch.setenv("BUGHUNTER_OPERAGX_PATH", str(marker))
    assert browser_label("operagx") == "Opera GX"
    assert browser_label("chromium") == "Chromium"
    assert browser_executable("operagx") == marker
    assert is_browser_available("operagx")
    require_browser("operagx")


def test_a_missing_fork_is_reported_before_the_scan(monkeypatch) -> None:
    monkeypatch.setenv("BUGHUNTER_OPERAGX_PATH", r"C:\nowhere\opera_gx.exe")
    monkeypatch.setitem(EXTERNAL_BROWSERS["operagx"], "paths", ("~/definitely-not-here",))
    assert browser_executable("operagx") is None
    assert not is_browser_available("operagx")
    with pytest.raises(ValueError, match="Opera GX was not found"):
        require_browser("operagx")
    with pytest.raises(ValueError, match="unknown browser"):
        require_browser("safari")


def test_playwright_engines_need_no_install_path() -> None:
    for engine in PLAYWRIGHT_ENGINES:
        assert browser_executable(engine) is None
        require_browser(engine)


def test_browser_options_expose_the_choice_to_the_ui() -> None:
    options = browser_options()
    assert [option["name"] for option in options] == list(BROWSERS)
    operagx = next(option for option in options if option["name"] == "operagx")
    assert operagx["label"] == "Opera GX" and operagx["external"]
    assert not any(option["external"] for option in options if option["name"] == "chromium")


def test_enabled_reports_check_selection() -> None:
    config = ScanConfig.from_dict({"url": "https://example.com", "check": ["links"]})
    assert config.enabled("links") and not config.enabled("seo")


@pytest.mark.parametrize(
    "value,expected",
    [
        ("a,b , c", ["a", "b", "c"]),
        (["a", " b "], ["a", "b"]),
        (None, []),
        ("", []),
        (7, ["7"]),
    ],
)
def test_coerce_list(value: object, expected: list[str]) -> None:
    assert coerce_list(value) == expected


def test_deep_merge_does_not_mutate_its_inputs() -> None:
    base = {"a": {"b": 1}, "list": [1]}
    override = {"a": {"c": 2}, "list": [2]}
    merged = deep_merge(base, override)
    assert merged == {"a": {"b": 1, "c": 2}, "list": [2]}
    assert base == {"a": {"b": 1}, "list": [1]}
