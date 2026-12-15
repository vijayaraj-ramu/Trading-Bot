"""CLI entrypoint to send a test Telegram notification."""

import argparse

import tracker
from . import send_message


def main():
    parser = argparse.ArgumentParser(description="Send a test Telegram message.")
    parser.add_argument("message", nargs="*", help="Optional message text.")
    parser.add_argument("--chat-id", help="Target Telegram chat ID (defaults to registered users).")
    args = parser.parse_args()

    text = " ".join(args.message).strip() or "🤖 Trading-Bot Telegram test message"

    if args.chat_id:
        send_message(text, chat_id=args.chat_id)
        print(f"Telegram test message sent to {args.chat_id}.")
        return 0

    users = tracker.list_users()
    if not users:
        print("No registered Telegram users yet. Open your bot in Telegram and send /start first.")
        return 1

    for user in users:
        send_message(text, chat_id=user["telegram_chat_id"])
        print(f"Telegram test message sent to {user['telegram_chat_id']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
