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

    assert sent[0].startswith("PR #12: 1 possible bug\n\n")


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


URL = "https://github.com/o/r/pull/25"


def finding(**changes) -> Finding:
    values = {
        "file": "calc.py",
        "line": 12,
        "category": "bug",
        "severity": "high",
        "message": "Division by zero when the list is empty.",
        "confidence": 0.9,
    }
    return Finding(**(values | changes))


def result_with(*findings: Finding) -> ReviewResult:
    return ReviewResult(
        review=Review(summary="Adds an average function.", findings=list(findings)),
        model="gemini-3.5-flash-lite",
        steps=2,
        duration_s=12.0,
    )


def test_full_message_with_findings() -> None:
    style = finding(
        file="app.py", line=3, category="style", severity="low", message="Unused import os."
    )
    text = telegram_notify.format_message(25, result_with(style, finding(verified=True)), URL)
    assert text == (
        "PR #25: 1 possible bug, 1 style hint\n\n"
        f"{URL}\n\n"
        "🔴 Bug, high · calc.py:12 · verified by a test\n"
        "Division by zero when the list is empty.\n\n"
        "⚪ Style, low · app.py:3\n"
        "Unused import os.\n\n"
        "Adds an average function.\n"
        "Model: gemini-3.5-flash-lite · 2 steps · 12.0 s"
    )


def test_full_message_without_findings() -> None:
    text = telegram_notify.format_message(7, make_result(), URL)
    assert text == (
        f"PR #7: no findings 🎉\n\n{URL}\n\nTest review.\nModel: fake-model · 1 step · 0.1 s"
    )


def test_only_the_most_severe_findings_are_listed() -> None:
    findings = [finding(severity="low", line=i) for i in range(1, 7)]
    findings.append(finding(severity="high", line=99))
    text = telegram_notify.format_message(1, result_with(*findings))
    assert text.count("🔴") == 1 and text.count("⚪") == 4
    assert text.index("calc.py:99") < text.index("calc.py:1\n")
    assert "… and 2 more on GitHub" in text


def test_long_text_is_shortened_to_one_line() -> None:
    long_message = "word " * 100 + "\nsecond line"
    text = telegram_notify.format_message(1, result_with(finding(message=long_message)))
    shown = text.split("\n\n")[1].split("\n")[1]
    assert len(shown) == telegram_notify.MAX_TEXT and shown.endswith("…")


def test_finding_without_line() -> None:
    text = telegram_notify.format_message(1, result_with(finding(line=None)))
    assert "🔴 Bug, high · calc.py\n" in text
