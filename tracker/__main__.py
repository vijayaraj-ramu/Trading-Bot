"""CLI report for day-wise, strategy, and admin trade counts & P&L."""

import argparse

import tracker
from notifications import notify


def main():
    parser = argparse.ArgumentParser(description="Show day-wise, per-strategy, and admin trade P&L.")
    parser.add_argument("--date", help="Date for daily report (YYYY-MM-DD, defaults to today).")
    parser.add_argument("--all", action="store_true", help="Show all-time strategy summary instead of daily.")
    parser.add_argument("--strategy", help="Filter report to one strategy name.")
    parser.add_argument("--chat-id", help="Filter report to a specific Telegram chat ID.")
    parser.add_argument("--set-admin", help="Promote a Telegram chat ID to admin (is_admin=1).")
    parser.add_argument(
        "--telegram",
        action="store_true",
        help="Also send the report to Telegram.",
    )
    args = parser.parse_args()

    if args.set_admin:
        user = tracker.set_user_admin(args.set_admin, is_admin=True)
        print(f"Admin enabled for user #{user['id']} (chat_id={user['telegram_chat_id']}, is_admin={user['is_admin']}).")
        return 0

    user_id = None
    if args.chat_id:
        user = tracker.get_user_by_chat_id(args.chat_id)
        if user is None:
            print(f"No user found for chat_id={args.chat_id}")
            return 1
        user_id = user["id"]

    if args.all:
        report = tracker.format_report(strategy=args.strategy, user_id=user_id)
    else:
        report = tracker.format_daily_report(
            report_date=args.date,
            strategy=args.strategy,
            user_id=user_id,
        )

    print(report)
    if args.telegram:
        notify(report, chat_id=args.chat_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
