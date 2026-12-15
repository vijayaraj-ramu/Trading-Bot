"""CLI entrypoint to send a test Telegram notification."""

import sys

import config as app_config
from . import config, send_message


def main():
    message = " ".join(sys.argv[1:]).strip() or "Trading-Bot Telegram test message"
    if not config.ENABLED:
        print(f"Telegram disabled (TELEGRAM_ENABLED=false in {app_config.env_file.name}).")
        return 1
    if not (config.BOT_TOKEN and config.CHAT_ID):
        print(f"Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in {app_config.env_file.name}.")
        return 1
    send_message(message)
    print("Telegram test message sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
