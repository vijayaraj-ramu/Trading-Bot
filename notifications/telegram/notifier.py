"""Send messages, inline keyboards, and poll updates via the Telegram Bot API."""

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


def send_message(text, chat_id=None, reply_markup=None):
    """Post a text message (with optional inline keyboard) to a Telegram chat."""
    target_chat = str(chat_id) if chat_id is not None else config.CHAT_ID
    if not is_configured(target_chat):
        return False
    payload = {"chat_id": target_chat, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    _call_telegram("sendMessage", payload)
    return True


def edit_message_text(chat_id, message_id, text, reply_markup=None):
    """Edit an existing bot message in place (used for inline keyboard wizards)."""
    if not (config.ENABLED and config.BOT_TOKEN and chat_id and message_id):
        return False
    payload = {"chat_id": str(chat_id), "message_id": int(message_id), "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    _call_telegram("editMessageText", payload)
    return True


def answer_callback_query(callback_query_id, text=None):
    """Acknowledge a Telegram inline button tap."""
    if not (config.ENABLED and config.BOT_TOKEN and callback_query_id):
        return False
    payload = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
    try:
        _call_telegram("answerCallbackQuery", payload, timeout=5)
        return True
    except Exception:
        return False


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
    """Long-poll Telegram updates for bot messages and inline button callbacks."""
    if not (config.ENABLED and config.BOT_TOKEN):
        return []
    payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        payload["offset"] = int(offset)
    data = _call_telegram("getUpdates", payload, timeout=timeout + 10)
    return data.get("result") or []
