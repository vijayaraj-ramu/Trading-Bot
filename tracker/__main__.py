"""CLI report for day-wise and strategy trade counts & P&L."""

import argparse

from notifications import notify
from . import format_daily_report, format_report


def main():
    parser = argparse.ArgumentParser(description="Show day-wise and per-strategy trade P&L.")
    parser.add_argument("--date", help="Date for daily report (YYYY-MM-DD, defaults to today).")
    parser.add_argument("--all", action="store_true", help="Show all-time strategy summary instead of daily.")
    parser.add_argument("--strategy", help="Filter report to one strategy name.")
    parser.add_argument(
        "--telegram",
        action="store_true",
        help="Also send the report to Telegram.",
    )
    args = parser.parse_args()

    if args.all:
        report = format_report(strategy=args.strategy)
    else:
        report = format_daily_report(report_date=args.date, strategy=args.strategy)

    print(report)
    if args.telegram:
        notify(report)


if __name__ == "__main__":
    main()
