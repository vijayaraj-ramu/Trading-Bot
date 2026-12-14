"""Notification dispatchers for trading bot events."""

from . import telegram


def notify(message):
    """Send a notification across all configured channels without raising."""
    for channel_name, sender in (("telegram", telegram.send_message),):
        try:
            sender(message)
        except Exception as exc:
            print(f"[{channel_name}] Notification error:", exc)
