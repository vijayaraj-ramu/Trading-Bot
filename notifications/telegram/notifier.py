"""Send messages and poll updates via the Telegram Bot API."""

import requests

from . import config

TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/{method}"


def is_configured(chat_id=None):
    target_chat = chat_id if chat_id is not None else config.CHAT_ID
    return config.ENABLED and bool(config.BOT_TOKEN and target_chat)


def _call_telegram(method, payload=None, timeout=10):
    url = TELEGRAM_API_URL.format(token=config.BOT_TOKEN, method=method)
    response = requests.post(url, json=payload or {}, timeout=timeout)
    data = response.json()
    if not response.ok or data.get("ok") is False:
        raise RuntimeError(f"Telegram API error {response.status_code}: {data}")
    return data


def send_message(text, chat_id=None):
    """Post a text message to the specified or default Telegram chat."""
    target_chat = str(chat_id) if chat_id is not None else config.CHAT_ID
    if not is_configured(target_chat):
        return False
    _call_telegram("sendMessage", {"chat_id": target_chat, "text": text})
    return True


def delete_message(chat_id, message_id):
    """Best-effort deletion of a Telegram message (e.g., to hide pasted API secrets)."""
    if not (config.ENABLED and config.BOT_TOKEN and chat_id and message_id):
        return False
    try:
        _call_telegram(
            "deleteMessage",
            {"chat_id": str(chat_id), "message_id": int(message_id)},
            timeout=5,
        )
        return True
    except Exception:
        return False


def get_updates(offset=None, timeout=25):
    """Long-poll Telegram updates for bot commands."""
    if not (config.ENABLED and config.BOT_TOKEN):
        return []
    payload = {"timeout": timeout, "allowed_updates": ["message"]}
    if offset is not None:
        payload["offset"] = int(offset)
    data = _call_telegram("getUpdates", payload, timeout=timeout + 10)
    return data.get("result") or []
