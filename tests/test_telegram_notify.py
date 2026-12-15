"""Tests for the Telegram notification (scripts/telegram_notify.py).

No real message is sent: send_message is replaced by a fake.
"""

import requests

from pr_reviewer.backend.models import Finding, Review, ReviewResult
from scripts import telegram_notify


def make_result(*categories: str) -> ReviewResult:
    """A review result with one finding per given category."""
    findings = [
        Finding(
            file="calc.py",
            line=1,
            category=category,
            severity="medium",
            message="Something to look at.",
            confidence=0.8,
        )
        for category in categories
    ]
    return ReviewResult(
        review=Review(summary="Test review.", findings=findings),
        model="fake-model",
        steps=1,
        duration_s=0.1,
    )


def test_summary_counts_categories() -> None:
    text = telegram_notify.format_summary(12, make_result("bug", "bug", "style"))
    assert text == "PR #12: 2 possible bugs, 1 style hint"


def test_summary_singular_and_risk() -> None:
    text = telegram_notify.format_summary(3, make_result("bug", "risk"))
    assert text == "PR #3: 1 possible bug, 1 risk"


def test_summary_without_findings() -> None:
    text = telegram_notify.format_summary(7, make_result())
    assert text.startswith("PR #7: no findings")


def test_notify_sends_summary(monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(telegram_notify, "TELEGRAM_TOKEN", "token")
    monkeypatch.setattr(telegram_notify, "TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(telegram_notify, "send_message", sent.append)

    telegram_notify.notify_review(12, make_result("bug"))

    assert sent == ["PR #12: 1 possible bug"]


def test_notify_skips_without_token(monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(telegram_notify, "TELEGRAM_TOKEN", None)
    monkeypatch.setattr(telegram_notify, "send_message", sent.append)

    telegram_notify.notify_review(12, make_result("bug"))

    assert sent == []


def test_notify_failure_does_not_crash(monkeypatch) -> None:
    def broken_send(text: str) -> None:
        raise requests.ConnectionError("no network")

    monkeypatch.setattr(telegram_notify, "TELEGRAM_TOKEN", "token")
    monkeypatch.setattr(telegram_notify, "TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(telegram_notify, "send_message", broken_send)

    telegram_notify.notify_review(12, make_result("bug"))  # must not raise


def test_failure_message(monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(telegram_notify, "TELEGRAM_TOKEN", "token")
    monkeypatch.setattr(telegram_notify, "TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(telegram_notify, "send_message", sent.append)

    telegram_notify.notify_failure(25, "posting on GitHub failed")

    expected = (
        "PR #25: AI review not posted (posting on GitHub failed). "
        "Details are in the GitHub Action log."
    )
    assert sent == [expected]
