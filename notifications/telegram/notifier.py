"""Send trade and error alerts via the Telegram Bot API."""

import requests

from . import config

TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"


def is_configured():
    return config.ENABLED and bool(config.BOT_TOKEN and config.CHAT_ID)


def send_message(text):
    """Post a text message to the configured Telegram chat."""
    if not is_configured():
        return False

    url = TELEGRAM_API_URL.format(token=config.BOT_TOKEN)
    response = requests.post(
        url,
        json={"chat_id": config.CHAT_ID, "text": text},
        timeout=10,
    )
    data = response.json()
    if not response.ok or data.get("ok") is False:
        raise RuntimeError(f"Telegram API error {response.status_code}: {data}")
    return True
