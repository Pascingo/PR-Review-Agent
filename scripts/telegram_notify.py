import os
from collections import Counter

import requests
from dotenv import load_dotenv

from pr_reviewer.backend.models import ReviewResult

load_dotenv()  # searches and loads .env

TELEGRAM_TOKEN = os.getenv("telegram_bot_token")
TELEGRAM_CHAT_ID = os.getenv("telegram_chat_id")


def send_message(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": TELEGRAM_CHAT_ID, "text": text},
        timeout=10,
    )
    if not response.ok:
        print(response.text)  # Telegram sagt hier genau, was falsch ist
    response.raise_for_status()
    return response.json()


def format_summary(pr: int, result: ReviewResult) -> str:
    counts = Counter(f.category for f in result.review.findings)
    if not counts:
        return f"PR #{pr}: no findings 🎉"
    parts = []
    if counts["bug"]:
        parts.append(f"{counts['bug']} possible bug{'s' if counts['bug'] != 1 else ''}")
    if counts["risk"]:
        parts.append(f"{counts['risk']} risk{'s' if counts['risk'] != 1 else ''}")
    if counts["style"]:
        parts.append(f"{counts['style']} style hint{'s' if counts['style'] != 1 else ''}")
    return f"PR #{pr}: " + ", ".join(parts)


SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SEVERITY_ICONS = {"high": "🔴", "medium": "🟠", "low": "⚪"}
MAX_FINDINGS = 5  # keeps the message readable on a phone
MAX_TEXT = 200  # characters per finding message and for the summary


def format_message(pr: int, result: ReviewResult, url: str | None = None) -> str:
    """The full message: the one-line summary, a link, the findings and the run.

    Plain text on purpose (no Telegram Markdown), so characters like * or _
    in the model's text cannot break the message.
    """
    lines = [format_summary(pr, result)]
    if url:
        lines.append(url)
    findings = sorted(result.review.findings, key=lambda f: SEVERITY_ORDER[f.severity])
    for finding in findings[:MAX_FINDINGS]:
        place = f"{finding.file}:{finding.line}" if finding.line is not None else finding.file
        icon = SEVERITY_ICONS[finding.severity]
        head = [f"{icon} {finding.category.capitalize()}, {finding.severity}", place]
        if finding.verified:
            head.append("verified by a test")
        lines.append(" · ".join(head) + "\n" + _shorten(finding.message))
    if len(findings) > MAX_FINDINGS:
        lines.append(f"… and {len(findings) - MAX_FINDINGS} more on GitHub")
    step_word = "step" if result.steps == 1 else "steps"
    lines.append(
        f"{_shorten(result.review.summary)}\n"
        f"Model: {result.model} · {result.steps} {step_word} · {result.duration_s} s"
    )
    return "\n\n".join(lines)


def _shorten(text: str) -> str:
    text = " ".join(text.split())  # one line, no stray line breaks from the model
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1].rstrip() + "…"


def notify_review(pr: int, result: ReviewResult, url: str | None = None) -> None:
    _notify(format_message(pr, result, url))


def notify_failure(pr: int, reason: str) -> None:
    """Tell the team that no review was posted, so a silent chat is not mistaken for success."""
    _notify(f"PR #{pr}: AI review not posted ({reason}). Details are in the GitHub Action log.")


def _notify(text: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram not configured, skipping.")
        return
    try:
        send_message(text)
    except requests.RequestException as e:
        print(f"Telegram notification failed: {e}")  # Review ist trotzdem gepostet
