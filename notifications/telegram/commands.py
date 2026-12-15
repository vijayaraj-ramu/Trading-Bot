"""Telegram bot command router for multi-user onboarding and controls."""

import os
from datetime import date

import config as app_config
import tracker
from tracker import crypto
from .notifier import delete_message, send_message


def _parse_optional_pct(raw):
    text = raw.strip().lower()
    if text in {"", "0", "0.0", "none", "null", "-"}:
        return None
    val = float(text)
    if val < 0:
        raise ValueError("SL/TP percentage must be >= 0.")
    return val if val > 0 else None


def _help_text(strategies, timeframes):
    ip_hint = os.getenv("SERVER_PUBLIC_IP") or app_config.read_optional_str("SERVER_PUBLIC_IP")
    lines = [
        "Trading-Bot Multi-User Commands",
        "",
        "1. Create a Delta Exchange India API key (Trading only, NO Withdrawal).",
    ]
    if ip_hint:
        lines.append(f"2. Whitelist server IP: {ip_hint}")
    else:
        lines.append("2. Whitelist this bot server's IP on your Delta API key.")
    lines.extend([
        "3. Connect your API key:",
        "   /connect <API_KEY> <API_SECRET>",
        "4. Add a strategy:",
        "   /set BTCUSD supertrend_recovery 15m 10",
        "   Optional SL/TP: /set BTCUSD supertrend_recovery 15m 10 0.01 0.02",
        "",
        f"Strategies: {', '.join(sorted(strategies))}",
        f"Timeframes: {', '.join(timeframes)}",
        "",
        "Other commands:",
        "/status - Account & strategy settings",
        "/pnl [YYYY-MM-DD] - Day-wise P&L report",
        "/pnl_all - All-time strategy summary",
        "/remove <SYMBOL> - Remove a symbol",
        "/pause - Pause your trading",
        "/resume - Resume your trading",
        "/disconnect - Remove your stored API key",
    ])
    return "\n".join(lines)


def handle_update(
    update,
    verify_creds_fn,
    product_fn,
    strategies,
    timeframes,
    open_prices_fn=None,
    on_change_fn=None,
):
    """Process one Telegram update message and reply to the sender."""
    msg = update.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id or not text.startswith("/"):
        return

    from_user = msg.get("from") or {}
    user = tracker.ensure_user(
        chat_id,
        username=from_user.get("username"),
        first_name=from_user.get("first_name"),
    )

    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd in {"/start", "/help"}:
        send_message(_help_text(strategies, timeframes), chat_id=chat_id)
        return

    if cmd == "/connect":
        delete_message(chat_id, msg.get("message_id"))
        if len(args) != 2:
            send_message("Usage: /connect <API_KEY> <API_SECRET>", chat_id=chat_id)
            return
        api_key, api_secret = args
        try:
            verify_creds_fn(api_key, api_secret)
        except Exception as exc:
            send_message(
                f"API verification failed: {exc}\n"
                "Check your API key/secret and confirm server IP whitelisting on Delta Exchange.",
                chat_id=chat_id,
            )
            return
        tracker.set_user_credentials(chat_id, api_key, api_secret)
        if on_change_fn:
            on_change_fn()
        send_message(
            f"Connected! Key {crypto.mask_key(api_key)} verified and encrypted.\n"
            "Next: set a strategy with /set BTCUSD supertrend_recovery 15m 10",
            chat_id=chat_id,
        )
        return

    if cmd == "/disconnect":
        tracker.clear_user_credentials(chat_id)
        if on_change_fn:
            on_change_fn()
        send_message("API credentials deleted and trading paused.", chat_id=chat_id)
        return

    if cmd == "/pause":
        tracker.set_user_active(chat_id, False)
        send_message("Trading paused for your account. Use /resume to continue.", chat_id=chat_id)
        return

    if cmd == "/resume":
        if not (user.get("api_key") and user.get("api_secret_enc")):
            send_message("Connect your API key first: /connect <API_KEY> <API_SECRET>", chat_id=chat_id)
            return
        tracker.set_user_active(chat_id, True)
        if on_change_fn:
            on_change_fn()
        send_message("Trading resumed for your account.", chat_id=chat_id)
        return

    if cmd == "/set":
        if len(args) not in {4, 5, 6}:
            send_message(
                "Usage: /set <SYMBOL> <STRATEGY> <TIMEFRAME> <SIZE> [SL_PCT] [TP_PCT]\n"
                "Example: /set BTCUSD supertrend_recovery 15m 10\n"
                "With SL/TP: /set BTCUSD supertrend_recovery 15m 10 0.01 0.02",
                chat_id=chat_id,
            )
            return
        symbol = args[0].upper()
        strategy = args[1]
        timeframe = args[2]
        if strategy not in strategies:
            send_message(f"Unknown strategy {strategy!r}. Choose: {', '.join(sorted(strategies))}", chat_id=chat_id)
            return
        if timeframe not in timeframes:
            send_message(f"Unsupported timeframe {timeframe!r}. Choose: {', '.join(timeframes)}", chat_id=chat_id)
            return
        try:
            size = int(args[3])
            if size <= 0:
                raise ValueError
        except ValueError:
            send_message("SIZE must be a positive whole number.", chat_id=chat_id)
            return
        try:
            sl_pct = _parse_optional_pct(args[4]) if len(args) >= 5 else None
            tp_pct = _parse_optional_pct(args[5]) if len(args) >= 6 else None
        except ValueError as exc:
            send_message(str(exc), chat_id=chat_id)
            return
        try:
            _, tick, _ = product_fn(symbol)
        except Exception as exc:
            send_message(f"Could not find symbol {symbol} on Delta Exchange: {exc}", chat_id=chat_id)
            return

        tracker.upsert_subscription(
            user["id"],
            symbol,
            strategy,
            timeframe,
            size,
            sl_pct=sl_pct,
            tp_pct=tp_pct,
            tick=tick,
        )
        if on_change_fn:
            on_change_fn()
        send_message(
            f"Saved: {symbol} | {strategy} ({timeframe}) | size={size} | "
            f"SL={sl_pct} | TP={tp_pct} | tick={tick}",
            chat_id=chat_id,
        )
        return

    if cmd == "/remove":
        if len(args) != 1:
            send_message("Usage: /remove <SYMBOL>", chat_id=chat_id)
            return
        symbol = args[0].upper()
        removed = tracker.remove_subscription(user["id"], symbol)
        if removed:
            send_message(f"Removed {symbol} from your active strategies.", chat_id=chat_id)
        else:
            send_message(f"No subscription found for {symbol}.", chat_id=chat_id)
        return

    if cmd == "/status":
        fresh_user = tracker.get_user_by_chat_id(chat_id)
        subs = tracker.get_user_subscriptions(fresh_user["id"])
        status_label = "ACTIVE" if fresh_user["is_active"] else "PAUSED"
        key_label = crypto.mask_key(fresh_user.get("api_key"))
        lines = [
            f"Account Status: {status_label}",
            f"API Key: {key_label}",
            "",
        ]
        if not subs:
            lines.append("Strategies: None configured (/set BTCUSD supertrend_recovery 15m 10)")
        else:
            lines.append("Strategies:")
            for s in subs:
                lines.append(
                    f"• {s['symbol']}: {s['strategy']} ({s['timeframe']}) "
                    f"size={s['size']} sl={s['sl_pct']} tp={s['tp_pct']}"
                )
        send_message("\n".join(lines), chat_id=chat_id)
        return

    if cmd == "/pnl":
        target_date = None
        if args:
            try:
                target_date = date.fromisoformat(args[0])
            except ValueError:
                send_message("Usage: /pnl [YYYY-MM-DD]", chat_id=chat_id)
                return
        open_prices = open_prices_fn() if open_prices_fn else None
        report = tracker.format_daily_report(
            report_date=target_date,
            open_prices=open_prices,
            user_id=user["id"],
        )
        send_message(report, chat_id=chat_id)
        return

    if cmd == "/pnl_all":
        report = tracker.format_report(user_id=user["id"])
        send_message(report, chat_id=chat_id)
        return

    send_message("Unknown command. Send /help to see available commands.", chat_id=chat_id)
