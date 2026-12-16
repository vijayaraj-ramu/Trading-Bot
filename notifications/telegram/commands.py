"""Telegram bot command router and interactive /set setup wizard."""

import json
from datetime import date

import config as app_config
import tracker
from tracker import crypto
from .notifier import answer_callback_query, delete_message, edit_message_text, send_message

DIRECTION_LABELS = {
    "long": "Long Only",
    "short": "Short Only",
    "both": "Both (Long & Short)",
}


def _wizard_key(chat_id):
    return f"wizard:{chat_id}"


def _get_wizard(chat_id):
    raw = tracker.get_meta(_wizard_key(chat_id))
    return json.loads(raw) if raw else None


def _save_wizard(chat_id, state):
    tracker.set_meta(_wizard_key(chat_id), json.dumps(state))


def _clear_wizard(chat_id):
    tracker.set_meta(_wizard_key(chat_id), "")


def _parse_optional_pct(raw):
    text = raw.strip().lower()
    if text in {"", "0", "0.0", "none", "null", "-"}:
        return None
    if text.endswith("%"):
        val = float(text[:-1].strip()) / 100.0
    else:
        val = float(text)
    if val < 0:
        raise ValueError("Percentage must be >= 0.")
    return val if val > 0 else None


def _parse_wizard_pct(raw):
    """Parse user-entered SL/TP percentage: supports '1.5%', '1.5' (>=0.2 -> %), or '0.015' (<0.2 -> ratio)."""
    text = raw.strip().lower()
    if text in {"", "0", "0.0", "none", "null", "skip", "-"}:
        return None
    if text.endswith("%"):
        val = float(text[:-1].strip()) / 100.0
    else:
        num = float(text)
        if num < 0:
            raise ValueError("Percentage must be >= 0.")
        val = num / 100.0 if num >= 0.2 else num
    if val > 1.0:
        raise ValueError("Percentage cannot exceed 100%.")
    return val if val > 0 else None


def _format_amt(usd_amount):
    sign = "" if usd_amount >= 0 else "-"
    abs_usd = abs(usd_amount)
    usd_str = f"{sign}${abs_usd:,.4f}" if 0 < abs_usd < 0.01 else f"{sign}${abs_usd:,.2f}"
    inr_val = round(abs_usd * tracker.config.USD_INR_RATE)
    return f"{usd_str} ({sign}₹{inr_val:,})"


def _pct_label(pct):
    return f"{pct * 100:.2f}".rstrip("0").rstrip(".") + "%"


def _position_notional(wiz):
    return float(wiz["size"]) * float(wiz["contract_value"]) * float(wiz["price"])


def _margin_info(wiz, notional):
    lev = wiz.get("leverage")
    if lev and lev > 0:
        return f"{lev:g}x Margin: {_format_amt(notional / lev)}"
    return f"~10x Margin: {_format_amt(notional / 10)}"


def _required_margin(wiz, notional):
    lev = wiz.get("leverage")
    lev_val = lev if (lev and lev > 0) else 10.0
    return notional / lev_val


def _balance_warning_lines(wiz, notional):
    avail = wiz.get("available_balance")
    if avail is None:
        return []
    req_margin = _required_margin(wiz, notional)
    if req_margin > avail:
        return [
            "⚠️ Margin Check: Insufficient balance — reduce Lot Size or adjust leverage on Delta."
        ]
    return ["Margin Check: ✅ Sufficient balance"]


def _sl_summary_line(wiz, notional):
    if wiz.get("trail_sl_pct") is not None:
        pct = wiz["trail_sl_pct"]
        risk = notional * pct
        return f"Stop Loss: Trailing {_pct_label(pct)} · Risk ~{_format_amt(risk)}"
    if wiz.get("sl_pct") is not None:
        pct = wiz["sl_pct"]
        risk = notional * pct
        return f"Stop Loss: Fixed {_pct_label(pct)} · Risk ~{_format_amt(risk)}"
    if wiz.get("strategy") == "ema_supertrend_recovery":
        return "Stop Loss: SuperTrend Line Trail"
    return "Stop Loss: None"


def _tp_summary_line(wiz, notional):
    if wiz.get("tp_pct") is not None:
        pct = wiz["tp_pct"]
        target = notional * pct
        return f"Take Profit: {_pct_label(pct)} · Target ~{_format_amt(target)}"
    return "Take Profit: None"


def _kb(rows):
    return {"inline_keyboard": rows}


def _send_or_edit(chat_id, message_id, text, reply_markup=None):
    if message_id:
        try:
            edit_message_text(chat_id, message_id, text, reply_markup=reply_markup)
            return
        except Exception:
            pass
    send_message(text, chat_id=chat_id, reply_markup=reply_markup)


def _prompt_direction(chat_id, wiz, message_id=None):
    one_lot = float(wiz["contract_value"]) * float(wiz["price"])
    text = "\n".join([
        f"⚙️ Setup {wiz['symbol']}",
        f"Price: ${wiz['price']:,.4f} | 1 Lot = {_format_amt(one_lot)}",
        "",
        "Step 1/6: Choose trade direction:",
    ])
    markup = _kb([
        [
            {"text": "📈 Long Only", "callback_data": "wiz:dir:long"},
            {"text": "📉 Short Only", "callback_data": "wiz:dir:short"},
        ],
        [{"text": "🔄 Both (Long & Short)", "callback_data": "wiz:dir:both"}],
        [{"text": "❌ Cancel", "callback_data": "wiz:cancel"}],
    ])
    _send_or_edit(chat_id, message_id, text, markup)


def _prompt_strategy(chat_id, wiz, strategies, message_id=None):
    text = "\n".join([
        f"⚙️ Setup {wiz['symbol']}",
        f"Direction: {DIRECTION_LABELS[wiz['side_mode']]}",
        "",
        "Step 2/6: Choose strategy:",
    ])
    rows = [
        [{"text": name, "callback_data": f"wiz:strat:{name}"}]
        for name in sorted(strategies)
    ]
    rows.append([{"text": "❌ Cancel", "callback_data": "wiz:cancel"}])
    _send_or_edit(chat_id, message_id, text, _kb(rows))


def _prompt_timeframe(chat_id, wiz, timeframes, message_id=None):
    text = "\n".join([
        f"⚙️ Setup {wiz['symbol']}",
        f"Direction: {DIRECTION_LABELS[wiz['side_mode']]} | Strategy: {wiz['strategy']}",
        "",
        "Step 3/6: Choose timeframe:",
    ])
    tfs = list(timeframes)
    rows = []
    for i in range(0, len(tfs), 4):
        rows.append([{"text": tf, "callback_data": f"wiz:tf:{tf}"} for tf in tfs[i : i + 4]])
    rows.append([{"text": "❌ Cancel", "callback_data": "wiz:cancel"}])
    _send_or_edit(chat_id, message_id, text, _kb(rows))


def _prompt_size(chat_id, wiz, message_id=None):
    one_lot = float(wiz["contract_value"]) * float(wiz["price"])
    lev = wiz.get("leverage")
    lev_val = lev if (lev and lev > 0) else 10.0
    lev_tag = f"{lev_val:g}x" if (lev and lev > 0) else "~10x"
    avail = wiz.get("available_balance")

    preview_lots = [1, 5, 10, 25]
    preview_lines = []
    for n in preview_lots:
        margin_req = (n * one_lot) / lev_val
        status = ""
        if avail is not None:
            status = " ⚠️" if margin_req > avail else " ✅"
        preview_lines.append(
            f"• {n} lot{'s' if n > 1 else ''}: Value {_format_amt(n * one_lot)} | {lev_tag} Margin {_format_amt(margin_req)}{status}"
        )

    text = "\n".join([
        f"⚙️ Setup {wiz['symbol']} | {wiz['strategy']} ({wiz['timeframe']})",
        f"Price: ${wiz['price']:,.4f} | 1 Lot = {_format_amt(one_lot)}",
        "",
        "Step 4/6: Choose or type Lot Size:",
        *preview_lines,
        "",
        "Tap a button or reply with any number (e.g. 15):",
    ])
    markup = _kb([
        [
            {"text": "1", "callback_data": "wiz:size:1"},
            {"text": "5", "callback_data": "wiz:size:5"},
            {"text": "10", "callback_data": "wiz:size:10"},
            {"text": "25", "callback_data": "wiz:size:25"},
            {"text": "50", "callback_data": "wiz:size:50"},
            {"text": "100", "callback_data": "wiz:size:100"},
        ],
        [{"text": "❌ Cancel", "callback_data": "wiz:cancel"}],
    ])
    _send_or_edit(chat_id, message_id, text, markup)


def _prompt_sl(chat_id, wiz, message_id=None):
    notional = _position_notional(wiz)
    text = "\n".join([
        f"⚙️ Setup {wiz['symbol']} | {wiz['strategy']} ({wiz['timeframe']})",
        f"Lot Size: {wiz['size']} · Value: {_format_amt(notional)} · {_margin_info(wiz, notional)}",
        *_balance_warning_lines(wiz, notional),
        "",
        "Step 5/6: Choose Stop Loss (Fixed, Trailing, or Skip):",
        f"• 1% Risk = ~{_format_amt(notional * 0.01)} | 2% Risk = ~{_format_amt(notional * 0.02)}",
    ])
    none_label = (
        "📈 Trail SuperTrend Line (Recommended)"
        if wiz.get("strategy") == "ema_supertrend_recovery"
        else "🚫 No Stop Loss"
    )
    markup = _kb([
        [{"text": none_label, "callback_data": "wiz:sl:none:0"}],
        [
            {"text": "🛑 Fixed 0.5%", "callback_data": "wiz:sl:fixed:0.005"},
            {"text": "🛑 Fixed 1%", "callback_data": "wiz:sl:fixed:0.01"},
            {"text": "🛑 Fixed 2%", "callback_data": "wiz:sl:fixed:0.02"},
        ],
        [
            {"text": "📐 Trail 0.5%", "callback_data": "wiz:sl:trail:0.005"},
            {"text": "📐 Trail 1%", "callback_data": "wiz:sl:trail:0.01"},
            {"text": "📐 Trail 2%", "callback_data": "wiz:sl:trail:0.02"},
        ],
        [
            {"text": "✏️ Custom Fixed %", "callback_data": "wiz:sl:custom_fixed:0"},
            {"text": "✏️ Custom Trail %", "callback_data": "wiz:sl:custom_trail:0"},
        ],
        [{"text": "❌ Cancel", "callback_data": "wiz:cancel"}],
    ])
    _send_or_edit(chat_id, message_id, text, markup)


def _prompt_tp(chat_id, wiz, message_id=None):
    notional = _position_notional(wiz)
    text = "\n".join([
        f"⚙️ Setup {wiz['symbol']} | {wiz['strategy']} ({wiz['timeframe']})",
        f"Lot Size: {wiz['size']} · Value: {_format_amt(notional)}",
        _sl_summary_line(wiz, notional),
        "",
        "Step 6/6: Choose Take Profit (Optional):",
        f"• 1% Target = ~{_format_amt(notional * 0.01)} | 2% Target = ~{_format_amt(notional * 0.02)}",
    ])
    markup = _kb([
        [{"text": "🚫 No Take Profit", "callback_data": "wiz:tp:none"}],
        [
            {"text": "🎯 TP 1%", "callback_data": "wiz:tp:0.01"},
            {"text": "🎯 TP 2%", "callback_data": "wiz:tp:0.02"},
            {"text": "🎯 TP 3%", "callback_data": "wiz:tp:0.03"},
            {"text": "🎯 TP 5%", "callback_data": "wiz:tp:0.05"},
        ],
        [{"text": "✏️ Custom TP %", "callback_data": "wiz:tp:custom"}],
        [{"text": "❌ Cancel", "callback_data": "wiz:cancel"}],
    ])
    _send_or_edit(chat_id, message_id, text, markup)


def _finish_wizard(chat_id, user_id, wiz, on_change_fn=None, message_id=None):
    tracker.upsert_subscription(
        user_id,
        wiz["symbol"],
        wiz["strategy"],
        wiz["timeframe"],
        wiz["size"],
        sl_pct=wiz.get("sl_pct"),
        tp_pct=wiz.get("tp_pct"),
        tick=wiz.get("tick"),
        side_mode=wiz.get("side_mode", "both"),
        trail_sl_pct=wiz.get("trail_sl_pct"),
    )
    _clear_wizard(chat_id)
    if on_change_fn:
        on_change_fn()

    notional = _position_notional(wiz)
    summary = "\n".join([
        f"✅ Saved {wiz['symbol']}!",
        f"Direction: {DIRECTION_LABELS[wiz.get('side_mode', 'both')]}",
        f"Strategy: {wiz['strategy']} ({wiz['timeframe']})",
        f"Lot Size: {wiz['size']} · Value: {_format_amt(notional)} · {_margin_info(wiz, notional)}",
        *_balance_warning_lines(wiz, notional),
        _sl_summary_line(wiz, notional),
        _tp_summary_line(wiz, notional),
    ])
    _send_or_edit(chat_id, message_id, summary)


def _send_chunked(chat_id, text, limit=3900):
    if len(text) <= limit:
        send_message(text, chat_id=chat_id)
        return
    chunk = []
    size = 0
    for line in text.splitlines():
        add_len = len(line) + 1
        if chunk and size + add_len > limit:
            send_message("\n".join(chunk), chat_id=chat_id)
            chunk = [line]
            size = add_len
        else:
            chunk.append(line)
            size += add_len
    if chunk:
        send_message("\n".join(chunk), chat_id=chat_id)


def _help_text(strategies, timeframes, is_admin=False):
    ip_hint = app_config.SERVER_PUBLIC_IP
    lines = [
        "🤖 Trading-Bot Commands",
        "",
        "1️⃣ Create a Delta Exchange India API key (Trading only, NO Withdrawal).",
    ]
    if ip_hint:
        lines.append(f"2️⃣ Whitelist server IP: {ip_hint}")
    else:
        lines.append("2️⃣ Whitelist this bot server's IP on your Delta API key.")
    lines.extend([
        "3️⃣ Connect your API key:",
        "   /connect <API_KEY> <API_SECRET>",
        "4️⃣ Configure a coin interactively (step-by-step):",
        "   /set BTCUSD",
        "   (Or quick 1-line: /set BTCUSD supertrend_recovery 15m 10 [SL] [TP])",
        "",
        f"📊 Strategies: {', '.join(sorted(strategies))}",
        f"⏱️ Timeframes: {', '.join(timeframes)}",
        "",
        "💬 Other commands:",
        "🟢 /status - Account & strategy settings",
        "📅 /pnl [YYYY-MM-DD] - Day-wise P&L report",
        "📈 /pnl_all - All-time strategy summary",
        "🗑️ /remove <SYMBOL> - Remove a symbol",
        "⏸️ /pause - Pause your trading",
        "▶️ /resume - Resume your trading",
        "❌ /cancel - Cancel current setup",
        "🔌 /disconnect - Remove your stored API key",
    ])
    if is_admin:
        lines.extend([
            "",
            "👑 Admin commands:",
            "👥 /users - All users list",
            "🟢 /active_users - Active users list",
            "⏸️ /inactive_users - Inactive users list",
            "📊 /report - Detailed report (all users)",
            "👤 /report user <id|chat_id|@user> - By user",
            "⚙️ /report strategy <name> - By strategy",
            "🪙 /report coin <symbol> - By coin",
        ])
    return "\n".join(lines)


def _handle_callback(
    cb,
    verify_creds_fn,
    product_fn,
    strategies,
    timeframes,
    on_change_fn=None,
):
    cb_id = cb.get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    from_user = cb.get("from") or {}

    answer_callback_query(cb_id)
    if not chat_id or not data.startswith("wiz:"):
        return

    user = tracker.ensure_user(
        chat_id,
        username=from_user.get("username"),
        first_name=from_user.get("first_name"),
    )

    if data == "wiz:cancel":
        _clear_wizard(chat_id)
        _send_or_edit(chat_id, message_id, "❌ Setup cancelled.")
        return

    wiz = _get_wizard(chat_id)
    if not wiz:
        send_message("⌛ Setup session expired. Send /set <SYMBOL> to start again.", chat_id=chat_id)
        return

    parts = data.split(":")
    action = parts[1]

    if action == "dir" and len(parts) == 3:
        side_mode = parts[2]
        if side_mode not in DIRECTION_LABELS:
            return
        wiz["side_mode"] = side_mode
        wiz["step"] = "strategy"
        _save_wizard(chat_id, wiz)
        _prompt_strategy(chat_id, wiz, strategies, message_id=message_id)
        return

    if action == "strat" and len(parts) == 3:
        strat = parts[2]
        if strat not in strategies:
            return
        wiz["strategy"] = strat
        wiz["step"] = "timeframe"
        _save_wizard(chat_id, wiz)
        _prompt_timeframe(chat_id, wiz, timeframes, message_id=message_id)
        return

    if action == "tf" and len(parts) == 3:
        tf = parts[2]
        if tf not in timeframes:
            return
        wiz["timeframe"] = tf
        wiz["step"] = "size"
        _save_wizard(chat_id, wiz)
        _prompt_size(chat_id, wiz, message_id=message_id)
        return

    if action == "size" and len(parts) == 3:
        size = int(parts[2])
        wiz["size"] = size
        wiz["step"] = "sl"
        _save_wizard(chat_id, wiz)
        _prompt_sl(chat_id, wiz, message_id=message_id)
        return

    if action == "sl" and len(parts) == 4:
        sl_kind, val_str = parts[2], parts[3]
        if sl_kind == "none":
            wiz["sl_pct"] = None
            wiz["trail_sl_pct"] = None
            wiz["step"] = "tp"
            _save_wizard(chat_id, wiz)
            _prompt_tp(chat_id, wiz, message_id=message_id)
        elif sl_kind == "fixed":
            wiz["sl_pct"] = float(val_str)
            wiz["trail_sl_pct"] = None
            wiz["step"] = "tp"
            _save_wizard(chat_id, wiz)
            _prompt_tp(chat_id, wiz, message_id=message_id)
        elif sl_kind == "trail":
            wiz["sl_pct"] = None
            wiz["trail_sl_pct"] = float(val_str)
            wiz["step"] = "tp"
            _save_wizard(chat_id, wiz)
            _prompt_tp(chat_id, wiz, message_id=message_id)
        elif sl_kind in {"custom_fixed", "custom_trail"}:
            wiz["custom_sl_kind"] = "fixed" if sl_kind == "custom_fixed" else "trail"
            wiz["step"] = "sl_custom"
            _save_wizard(chat_id, wiz)
            label = "Fixed SL" if wiz["custom_sl_kind"] == "fixed" else "Trailing SL"
            _send_or_edit(
                chat_id,
                message_id,
                f"✏️ Enter {label} % for {wiz['symbol']} (e.g. 1.5 or 1.5% for 1.5%, or 0 to skip):",
            )
        return

    if action == "tp" and len(parts) == 3:
        val_str = parts[2]
        if val_str == "none":
            wiz["tp_pct"] = None
            _finish_wizard(chat_id, user["id"], wiz, on_change_fn=on_change_fn, message_id=message_id)
        elif val_str == "custom":
            wiz["step"] = "tp_custom"
            _save_wizard(chat_id, wiz)
            _send_or_edit(
                chat_id,
                message_id,
                f"✏️ Enter Take Profit % for {wiz['symbol']} (e.g. 2.5 or 2.5%, or 0 to skip):",
            )
        else:
            wiz["tp_pct"] = float(val_str)
            _finish_wizard(chat_id, user["id"], wiz, on_change_fn=on_change_fn, message_id=message_id)


def _handle_wizard_text(chat_id, user_id, text, on_change_fn=None):
    wiz = _get_wizard(chat_id)
    if not wiz:
        return False

    step = wiz.get("step")
    if step == "size":
        try:
            size = int(text.strip())
            if size <= 0:
                raise ValueError
        except ValueError:
            send_message("⚠️ Please enter a positive whole number for Lot Size (e.g. 10), or /cancel.", chat_id=chat_id)
            return True
        wiz["size"] = size
        wiz["step"] = "sl"
        _save_wizard(chat_id, wiz)
        _prompt_sl(chat_id, wiz)
        return True

    if step == "sl_custom":
        try:
            pct = _parse_wizard_pct(text)
        except ValueError as exc:
            send_message(f"⚠️ {exc} Try e.g. 1.5 or 1.5%, or 0 to skip.", chat_id=chat_id)
            return True
        if wiz.get("custom_sl_kind") == "trail":
            wiz["trail_sl_pct"] = pct
            wiz["sl_pct"] = None
        else:
            wiz["sl_pct"] = pct
            wiz["trail_sl_pct"] = None
        wiz["step"] = "tp"
        _save_wizard(chat_id, wiz)
        _prompt_tp(chat_id, wiz)
        return True

    if step == "tp_custom":
        try:
            pct = _parse_wizard_pct(text)
        except ValueError as exc:
            send_message(f"⚠️ {exc} Try e.g. 2.5 or 2.5%, or 0 to skip.", chat_id=chat_id)
            return True
        wiz["tp_pct"] = pct
        _finish_wizard(chat_id, user_id, wiz, on_change_fn=on_change_fn)
        return True

    if step in {"direction", "strategy", "timeframe", "sl", "tp"}:
        send_message("👆 Please tap one of the buttons above, or send /cancel.", chat_id=chat_id)
        return True

    return False


def _handle_my_chat_member(upd, on_change_fn=None):
    """Mark a private-chat user inactive if they block or stop the bot."""
    chat = upd.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id or chat.get("type", "private") != "private":
        return
    new_status = ((upd.get("new_chat_member") or {}).get("status") or "").lower()
    if new_status in {"kicked", "left"}:
        _clear_wizard(chat_id)
        existing = tracker.get_user_by_chat_id(chat_id)
        if existing and existing.get("is_active"):
            tracker.set_user_active(chat_id, False)
            print(f"[telegram] User {chat_id} blocked/stopped the bot; marked inactive.")
            if on_change_fn:
                on_change_fn()


def handle_update(
    update,
    verify_creds_fn,
    product_fn,
    strategies,
    timeframes,
    price_fn=None,
    leverage_fn=None,
    balance_fn=None,
    open_prices_fn=None,
    on_change_fn=None,
):
    """Process one Telegram update (message, callback_query, or my_chat_member)."""
    if "my_chat_member" in update:
        _handle_my_chat_member(update["my_chat_member"], on_change_fn=on_change_fn)
        return

    if "callback_query" in update:
        _handle_callback(
            update["callback_query"],
            verify_creds_fn=verify_creds_fn,
            product_fn=product_fn,
            strategies=strategies,
            timeframes=timeframes,
            on_change_fn=on_change_fn,
        )
        return

    msg = update.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id or not text:
        return

    from_user = msg.get("from") or {}
    user = tracker.ensure_user(
        chat_id,
        username=from_user.get("username"),
        first_name=from_user.get("first_name"),
    )

    if not text.startswith("/"):
        if not _handle_wizard_text(chat_id, user["id"], text, on_change_fn=on_change_fn):
            send_message(
                _help_text(strategies, timeframes, is_admin=bool(user.get("is_admin"))),
                chat_id=chat_id,
            )
        return

    # Any slash command clears an in-progress wizard cleanly.
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd == "/cancel":
        _clear_wizard(chat_id)
        send_message("❌ Setup cancelled.", chat_id=chat_id)
        return

    _clear_wizard(chat_id)

    if cmd in {"/start", "/help"}:
        send_message(
            _help_text(strategies, timeframes, is_admin=bool(user.get("is_admin"))),
            chat_id=chat_id,
        )
        return

    if cmd == "/connect":
        delete_message(chat_id, msg.get("message_id"))
        if len(args) != 2:
            send_message("ℹ️ Usage: /connect <API_KEY> <API_SECRET>", chat_id=chat_id)
            return
        api_key, api_secret = args
        try:
            verify_creds_fn(api_key, api_secret)
        except Exception as exc:
            send_message(
                f"❌ API verification failed: {exc}\n"
                "🔍 Check your API key/secret and confirm server IP whitelisting on Delta Exchange.",
                chat_id=chat_id,
            )
            return
        tracker.set_user_credentials(chat_id, api_key, api_secret)
        if on_change_fn:
            on_change_fn()
        send_message(
            f"✅ Connected! Key 🔑 {crypto.mask_key(api_key)} verified and encrypted.\n"
            "⚙️ Next: run /set BTCUSD to configure your strategy.",
            chat_id=chat_id,
        )
        return

    if cmd == "/disconnect":
        tracker.clear_user_credentials(chat_id)
        if on_change_fn:
            on_change_fn()
        send_message("🔌 API credentials deleted and trading paused.", chat_id=chat_id)
        return

    if cmd == "/pause":
        tracker.set_user_active(chat_id, False)
        send_message("⏸️ Trading paused for your account. Use /resume to continue.", chat_id=chat_id)
        return

    if cmd == "/resume":
        if not (user.get("api_key") and user.get("api_secret_enc")):
            send_message("⚠️ Connect your API key first: /connect <API_KEY> <API_SECRET>", chat_id=chat_id)
            return
        tracker.set_user_active(chat_id, True)
        if on_change_fn:
            on_change_fn()
        send_message("▶️ Trading resumed for your account.", chat_id=chat_id)
        return

    if cmd == "/set":
        if not args:
            send_message("ℹ️ Send /set <SYMBOL>, for example: /set BTCUSD", chat_id=chat_id)
            return

        symbol = args[0].upper()
        try:
            pid, tick, contract_value = product_fn(symbol)
            live_price = float(price_fn(symbol)) if price_fn else None
        except Exception as exc:
            send_message(f"❌ Could not load {symbol} from Delta Exchange: {exc}", chat_id=chat_id)
            return

        user_leverage = leverage_fn(pid, user) if leverage_fn else None
        bal_info = balance_fn(user) if balance_fn else None
        avail_bal = bal_info[0] if bal_info else None
        bal_asset = bal_info[2] if bal_info else None

        if len(args) == 1:
            if live_price is None:
                send_message(f"⚠️ Could not fetch latest price for {symbol}. Try again shortly.", chat_id=chat_id)
                return
            wiz = {
                "step": "direction",
                "symbol": symbol,
                "price": live_price,
                "tick": tick,
                "contract_value": contract_value,
                "leverage": user_leverage,
                "available_balance": avail_bal,
                "balance_asset": bal_asset,
                "side_mode": "both",
                "strategy": None,
                "timeframe": None,
                "size": None,
                "sl_pct": None,
                "trail_sl_pct": None,
                "tp_pct": None,
            }
            _save_wizard(chat_id, wiz)
            _prompt_direction(chat_id, wiz)
            return

        # Quick 1-line mode: /set <SYMBOL> <STRATEGY> <TIMEFRAME> <SIZE> [SL_PCT] [TP_PCT]
        if len(args) not in {4, 5, 6}:
            send_message(
                "ℹ️ Use interactive setup: /set BTCUSD\n"
                "Or 1-line: /set <SYMBOL> <STRATEGY> <TIMEFRAME> <SIZE> [SL_PCT] [TP_PCT]",
                chat_id=chat_id,
            )
            return
        strategy = args[1]
        timeframe = args[2]
        if strategy not in strategies:
            send_message(f"⚠️ Unknown strategy {strategy!r}. Choose: {', '.join(sorted(strategies))}", chat_id=chat_id)
            return
        if timeframe not in timeframes:
            send_message(f"⚠️ Unsupported timeframe {timeframe!r}. Choose: {', '.join(timeframes)}", chat_id=chat_id)
            return
        try:
            size = int(args[3])
            if size <= 0:
                raise ValueError
        except ValueError:
            send_message("⚠️ SIZE must be a positive whole number.", chat_id=chat_id)
            return
        try:
            sl_pct = _parse_optional_pct(args[4]) if len(args) >= 5 else None
            tp_pct = _parse_optional_pct(args[5]) if len(args) >= 6 else None
        except ValueError as exc:
            send_message(f"⚠️ {exc}", chat_id=chat_id)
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

        if live_price:
            wiz_preview = {
                "symbol": symbol,
                "strategy": strategy,
                "timeframe": timeframe,
                "size": size,
                "price": live_price,
                "contract_value": contract_value,
                "leverage": user_leverage,
                "available_balance": avail_bal,
                "balance_asset": bal_asset,
                "side_mode": "both",
                "sl_pct": sl_pct,
                "trail_sl_pct": None,
                "tp_pct": tp_pct,
            }
            notional = _position_notional(wiz_preview)
            send_message(
                "\n".join([
                    f"✅ Saved {symbol}!",
                    f"Direction: {DIRECTION_LABELS['both']}",
                    f"Strategy: {strategy} ({timeframe})",
                    f"Lot Size: {size} · Value: {_format_amt(notional)} · {_margin_info(wiz_preview, notional)}",
                    *_balance_warning_lines(wiz_preview, notional),
                    _sl_summary_line(wiz_preview, notional),
                    _tp_summary_line(wiz_preview, notional),
                ]),
                chat_id=chat_id,
            )
        else:
            send_message(
                f"✅ Saved: {symbol} | {strategy} ({timeframe}) | 📦 size={size} | "
                f"🛑 SL={sl_pct} | 🎯 TP={tp_pct} | tick={tick}",
                chat_id=chat_id,
            )
        return

    if cmd == "/remove":
        if len(args) != 1:
            send_message("ℹ️ Usage: /remove <SYMBOL>", chat_id=chat_id)
            return
        symbol = args[0].upper()
        removed = tracker.remove_subscription(user["id"], symbol)
        if removed:
            send_message(f"🗑️ Removed {symbol} from your active strategies.", chat_id=chat_id)
        else:
            send_message(f"ℹ️ No subscription found for {symbol}.", chat_id=chat_id)
        return

    if cmd == "/status":
        fresh_user = tracker.get_user_by_chat_id(chat_id)
        subs = tracker.get_user_subscriptions(fresh_user["id"])
        status_label = "🟢 ACTIVE" if fresh_user["is_active"] else "⏸️ PAUSED"
        has_key = bool(fresh_user.get("api_key"))
        key_label = f"🔑 {crypto.mask_key(fresh_user.get('api_key'))}" if has_key else "🔴 Not connected"
        lines = [
            f"Account Status: {status_label}",
            f"API Key: {key_label}",
            "",
        ]
        if not subs:
            lines.append("📊 Strategies: None configured (/set BTCUSD)")
        else:
            lines.append("📊 Strategies:")
            mode_icons = {"long": "📈 Long Only", "short": "📉 Short Only", "both": "🔄 Both"}
            open_prices = {}
            if open_prices_fn:
                try:
                    open_prices = open_prices_fn() or {}
                except Exception:
                    open_prices = {}
            product_cache = {}
            has_creds = bool(fresh_user.get("api_key") and fresh_user.get("api_secret_enc"))

            for s in subs:
                mode = s.get("side_mode") or "both"
                mode_text = mode_icons.get(mode, f"🔄 {mode}")
                pos_sz = s.get("last_position_size")
                if pos_sz and pos_sz > 0:
                    pos_text = f"🟢 LONG {pos_sz}"
                elif pos_sz and pos_sz < 0:
                    pos_text = f"🔴 SHORT {abs(pos_sz)}"
                else:
                    pos_text = "⚪ Flat"

                margin_suffix = ""
                try:
                    sym = s["symbol"]
                    if sym not in product_cache and product_fn:
                        info = product_fn(sym)
                        if isinstance(info, (tuple, list)) and len(info) >= 3:
                            product_cache[sym] = (info[0], float(info[2]))
                    p_entry = product_cache.get(sym)
                    px = open_prices.get(sym)
                    if px is None and price_fn:
                        px = price_fn(sym)
                    if p_entry and px is not None:
                        pid, contract_val = p_entry
                        lev = leverage_fn(pid, fresh_user) if (leverage_fn and has_creds) else None
                        lots = abs(pos_sz) if (pos_sz and pos_sz != 0) else int(s["size"])
                        notional = lots * contract_val * float(px)
                        margin_suffix = f" | Value: {_format_amt(notional)} | {_margin_info({'leverage': lev}, notional)}"
                except Exception:
                    margin_suffix = ""

                sl_text = (
                    f"📐 Trail {_pct_label(s['trail_sl_pct'])}"
                    if s.get("trail_sl_pct") is not None
                    else (
                        f"🛑 SL {_pct_label(s['sl_pct'])}"
                        if s.get("sl_pct") is not None
                        else (
                            "📐 Trail SuperTrend Line"
                            if s["strategy"] == "ema_supertrend_recovery"
                            else "🚫 SL None"
                        )
                    )
                )
                tp_text = f"🎯 TP {_pct_label(s['tp_pct'])}" if s.get("tp_pct") is not None else "🚫 TP None"
                lines.append(f"• {s['symbol']}: {s['strategy']} ({s['timeframe']})")
                lines.append(f"  {mode_text} | 📦 Size: {s['size']} | {sl_text} | {tp_text}")
                lines.append(f"  {pos_text}{margin_suffix}")
        send_message("\n".join(lines), chat_id=chat_id)
        return

    if cmd == "/pnl":
        target_date = None
        if args:
            try:
                target_date = date.fromisoformat(args[0])
            except ValueError:
                send_message("ℹ️ Usage: /pnl [YYYY-MM-DD]", chat_id=chat_id)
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

    if cmd in {"/users", "/active_users", "/inactive_users", "/report"}:
        if not user.get("is_admin"):
            send_message("⛔ Admin access required.", chat_id=chat_id)
            return

        if cmd == "/users":
            _send_chunked(chat_id, tracker.format_users_list("all"))
            return
        if cmd == "/active_users":
            _send_chunked(chat_id, tracker.format_users_list("active"))
            return
        if cmd == "/inactive_users":
            _send_chunked(chat_id, tracker.format_users_list("inactive"))
            return

        open_prices = open_prices_fn() if open_prices_fn else None
        if not args:
            _send_chunked(chat_id, tracker.format_admin_report(open_prices=open_prices))
            return
        if len(args) == 2 and args[0].lower() == "user":
            _send_chunked(chat_id, tracker.format_admin_report(user_identifier=args[1], open_prices=open_prices))
            return
        if len(args) == 2 and args[0].lower() == "strategy":
            _send_chunked(chat_id, tracker.format_admin_report(strategy=args[1], open_prices=open_prices))
            return
        if len(args) == 2 and args[0].lower() == "coin":
            _send_chunked(chat_id, tracker.format_admin_report(coin=args[1], open_prices=open_prices))
            return

        send_message(
            "ℹ️ Usage:\n"
            "/report\n"
            "/report user <id|chat_id|@username>\n"
            "/report strategy <name>\n"
            "/report coin <symbol>",
            chat_id=chat_id,
        )
        return

    send_message("❓ Unknown command. Send /help to see available commands.", chat_id=chat_id)
