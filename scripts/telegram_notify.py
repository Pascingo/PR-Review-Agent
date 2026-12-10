import os
from collections import Counter        
import requests
from dotenv import load_dotenv

from pr_reviewer.backend.models import ReviewResult 

load_dotenv()  # searches and loads .env

TELEGRAM_TOKEN = os.getenv("telegram_bot_token")
TELEGRAM_CHAT_ID = os.getenv("telegram_chat_id")


def send_message(text):
    print("CHAT_ID:", repr(TELEGRAM_CHAT_ID))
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
    # -> "PR #12: 2 possible bugs, 1 risk, 1 style hint"


def notify_review(pr: int, result: ReviewResult) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram not configured, skipping.")
        return
    try:
        send_message(format_summary(pr, result))
    except requests.RequestException as e:
        print(f"Telegram notification failed: {e}")  # Review ist trotzdem gepostet

