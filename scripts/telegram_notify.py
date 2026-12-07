import os
import requests


def send_message(text):
    token = ...      # aus os.environ holen
    chat_id = ...    # aus os.environ holen
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # TODO: mit requests.post(...) chat_id und text an die url schicken


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    send_message("Hallo vom PR-Review-Agent!")