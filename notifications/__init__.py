"""Notification dispatchers for trading bot events."""

from . import telegram


def notify(message, chat_id=None):
    """Send a notification across configured channels without raising."""
    for channel_name, sender in (("telegram", telegram.send_message),):
        try:
            sender(message, chat_id=chat_id)
        except Exception as exc:
            print(f"[{channel_name}] Notification error:", exc)
