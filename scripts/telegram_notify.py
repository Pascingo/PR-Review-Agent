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


def notify_review(pr: int, result: ReviewResult) -> None:
    _notify(format_summary(pr, result))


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
