import os
import requests
from dotenv import load_dotenv


load_dotenv()  # searches and loads .env

TELEGRAM_TOKEN = os.getenv("telegram_bot_token")
TELEGRAM_CHAT_ID = os.getenv("telegram_chat_id")

if not TELEGRAM_TOKEN:
    raise ValueError("TELEGRAM_TOKEN is missing in .env")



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

send_message("Hallo vom Bot 👋")

