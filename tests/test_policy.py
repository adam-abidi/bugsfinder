"""Polite mode: the rate limit and the "never break the site" interaction guard."""

from __future__ import annotations

import time

import pytest

from bughunter.browser import UNSAFE_CLICK_TOKENS, UNSAFE_SELECTOR, Throttle, is_unsafe_interaction
from bughunter.checks.interactive import _safe


def button(**extra) -> dict:
    record = {"tag": "button", "type": "button", "text": "Read more", "aria": "", "id": "",
              "cls": "", "href": "", "in_form": False}
    record.update(extra)
    return record


# -------------------------------------------------------------------------- throttle


def test_the_throttle_spaces_consecutive_hits(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: slept.append(seconds))
    throttle = Throttle(0.5)
    throttle.wait()                      # first hit never waits
    assert slept == []
    throttle.wait()                      # second hit waits out the window
    assert slept == [pytest.approx(0.5, abs=0.05)]


def test_a_slow_page_buys_the_next_request_its_gap_back(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: slept.append(seconds))
    throttle = Throttle(0.5)
    throttle.wait()
    throttle._last = time.monotonic() - 0.9      # the previous load already covered the gap
    assert throttle.wait() == 0.0
    assert slept == []


def test_a_zero_delay_throttle_never_sleeps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail("should not sleep"))
    assert Throttle(0).wait() == 0.0


# -------------------------------------------------------------------------- click guard


@pytest.mark.parametrize("token", UNSAFE_CLICK_TOKENS)
def test_every_blocked_word_appears_in_the_guard(token: str) -> None:
    assert is_unsafe_interaction(button(text=f"Please {token} now")).startswith("polite mode")


def test_the_shopping_flow_is_untouchable() -> None:
    for label in ("Buy now", "Add to basket & checkout", "Pay €12", "Delete my account",
                  "Cancel subscription", "Submit", "Log in", "Sign in", "Download invoice"):
        reason = is_unsafe_interaction(button(text=label))
        assert reason is not None, label


def test_a_control_inside_a_form_is_skipped_whatever_it_says() -> None:
    assert is_unsafe_interaction(button(text="Next", in_form=True)) is not None
    assert is_unsafe_interaction({"tag": "form", "text": ""}) is not None


def test_file_and_image_inputs_are_never_activated() -> None:
    for kind in ("submit", "file", "image"):
        assert f"type={kind}" in str(is_unsafe_interaction(button(type=kind)))
    assert is_unsafe_interaction(button(type="checkbox")) is None


def test_the_reason_travels_in_class_id_and_href_too() -> None:
    assert is_unsafe_interaction(button(cls="js-delete-item")) is not None
    assert is_unsafe_interaction(button(id="checkout-button")) is not None
    assert is_unsafe_interaction(button(href="/account/logout")) is not None
    assert is_unsafe_interaction(button(aria="Remove from cart")) is not None


def test_snapshot_and_long_field_names_both_work() -> None:
    short = is_unsafe_interaction(button(cls="buy-now", aria="Purchase", href="/cart"))
    long = is_unsafe_interaction({"tag": "button", "class": "buy-now", "aria_label": "Purchase",
                                  "href_attr": "/cart", "text": ""})
    assert short is not None and short == long


def test_inert_controls_are_fair_game() -> None:
    for control in (button(), button(text="Next"), button(role="tab", text="Details"),
                    button(text="Open gallery", cls="accordion__trigger"),
                    button(tag="summary", text="Terms"), button(href="/about")):
        assert is_unsafe_interaction(control) is None, control


def test_the_css_selector_names_the_same_dangers() -> None:
    for fragment in ("form button[type=submit]", "input[type=file]", "[href*='logout']"):
        assert fragment in UNSAFE_SELECTOR


# -------------------------------------------------------------------------- wiring


def test_the_interactive_check_only_offers_safe_controls_when_polite() -> None:
    risky = button(text="Buy now")
    assert _safe(risky) is False
    assert _safe(risky, polite=False) is True
    assert _safe(button(), polite=False) is True
