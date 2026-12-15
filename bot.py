"""
Delta Exchange India - multi-user indicator bot
Install:  python -m pip install -r requirements.txt
Run:      BOT_ENV=test python bot.py or python bot.py for live settings.
"""
import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timedelta

import pandas as pd
import requests

import config
import tracker
from notifications import notify
from notifications.telegram import commands as tg_commands
from notifications.telegram import config as tg_config
from notifications.telegram import get_updates
from strategies import ema_crossover, supertrend, supertrend_recovery
from tracker import crypto

TF_SECONDS = {
    "5s": 5, "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400,
}

STRATEGIES = {
    "ema_crossover": ema_crossover,
    "supertrend": supertrend,
    "supertrend_recovery": supertrend_recovery,
}
REVERSAL_STRATEGIES = {supertrend, supertrend_recovery}
ERROR_NOTIFY_COOLDOWN = 300


def api(method, path, params=None, body=None, auth=False, creds=None):
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    payload = json.dumps(body) if body else ""
    headers = {"User-Agent": "python-bot", "Content-Type": "application/json"}
    if auth:
        api_key, api_secret = creds if creds is not None else (config.API_KEY, config.API_SECRET)
        ts = str(int(time.time()))
        msg = method + ts + path + query + payload
        sig = hmac.new(api_secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        headers.update({"api-key": api_key, "timestamp": ts, "signature": sig})
    r = requests.request(
        method, config.BASE_URL + path + query, data=payload or None, headers=headers, timeout=15
    )
    data = r.json()
    if not r.ok or data.get("success") is False:
        raise RuntimeError(f"API error {r.status_code}: {data}")
    return data


def verify_credentials(api_key, api_secret):
    """Verify Delta Exchange API key & secret with an authenticated wallet request."""
    return api("GET", "/v2/wallet/balances", auth=True, creds=(api_key, api_secret))


def get_order_leverage(product_id, creds):
    """Fetch user's configured leverage for a product on Delta Exchange, or None."""
    if not creds:
        return None
    try:
        res = api("GET", f"/v2/products/{product_id}/orders/leverage", auth=True, creds=creds)
        lev = float(res["result"]["leverage"])
        return lev if lev > 0 else None
    except Exception:
        return None


def get_product_info(symbol, fallback_tick=None):
    result = api("GET", f"/v2/products/{symbol}")["result"]
    raw_tick = result.get("tick_size")
    tick = float(raw_tick) if raw_tick is not None else fallback_tick
    if tick is None or tick <= 0:
        raise ValueError(f"Invalid tick size for {symbol}: {tick!r}")
    raw_contract_value = result.get("contract_value")
    contract_value = float(raw_contract_value) if raw_contract_value is not None else 1.0
    if contract_value <= 0:
        contract_value = 1.0
    return int(result["id"]), tick, contract_value


def get_candles(symbol, timeframe, n=200):
    tf = TF_SECONDS[timeframe]
    end = int(time.time())
    start = end - tf * n
    res = api(
        "GET",
        "/v2/history/candles",
        {"resolution": timeframe, "symbol": symbol, "start": start, "end": end},
    )
    if not res["result"]:
        return pd.DataFrame()
    df = pd.DataFrame(res["result"]).sort_values("time").reset_index(drop=True)
    df = df[df["time"] + tf <= end]  # keep CLOSED candles only
    return df.reset_index(drop=True)


def position_size(product_id, creds=None):
    res = api("GET", "/v2/positions", {"product_id": product_id}, auth=True, creds=creds)
    result = res["result"]
    if isinstance(result, list):
        sizes = [int(row["size"]) for row in result if int(row["product_id"]) == product_id]
        if len(sizes) > 1:
            raise RuntimeError("Multiple positions returned for this product.")
        return sizes[0] if sizes else 0
    return int(result["size"])


def rt(x, tick):  # round to tick
    return round(round(x / tick) * tick, 8)


def _order_id(response):
    if isinstance(response, dict):
        result = response.get("result")
        if isinstance(result, dict) and "id" in result:
            return result["id"]
    return None


def _side_label(size):
    return "LONG" if size > 0 else "SHORT"


def _fill_price(response, fallback_price):
    if isinstance(response, dict):
        result = response.get("result")
        if isinstance(result, dict):
            raw = result.get("average_fill_price")
            if raw not in (None, "", 0, "0"):
                try:
                    val = float(raw)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
    return float(fallback_price)


def _latest_close_fill_price(product_id, close_side, fallback_price, creds=None):
    try:
        res = api("GET", "/v2/fills", {"product_id": product_id, "page_size": 5}, auth=True, creds=creds)
        for fill in res.get("result") or []:
            if fill.get("side") == close_side and fill.get("price"):
                return float(fill["price"])
    except Exception:
        pass
    return float(fallback_price)


def _build_close_notification(
    header,
    sym_cfg,
    closed_side,
    closed_size,
    exit_price,
    closed_trade,
    order_id=None,
    user_id=None,
):
    lines = [
        f"{header} | {sym_cfg.symbol}",
        f"Closed: {closed_side} | Size: {closed_size}",
        f"Strategy: {sym_cfg.strategy} ({sym_cfg.timeframe})",
    ]
    if closed_trade is not None:
        pnl = closed_trade["pnl"]
        pnl_pct = closed_trade["pnl_pct"]
        lines.append(f"Entry: {closed_trade['entry_price']} -> Exit: {exit_price}")
        lines.append(f"PnL: {tracker.format_usd_inr(pnl)} ({pnl_pct:+.2f}%)")
    else:
        lines.append(f"Ref Price: {exit_price}")

    if order_id is not None:
        lines.append(f"Order ID: {order_id}")

    summaries = tracker.get_strategy_summary(sym_cfg.strategy, user_id=user_id)
    if summaries:
        s = summaries[0]
        lines.append(
            f"Stats ({s['strategy']}): Trades={s['closed_trades']} | "
            f"W={s['wins']} / L={s['losses']} ({s['win_rate']:.1f}%) | "
            f"Net PnL={tracker.format_usd_inr(s['total_pnl'])}"
        )
    return "\n".join(lines)


def place_order(product_id, side, price, sym_cfg, tick, creds=None):
    body = {
        "product_id": product_id,
        "size": sym_cfg.size,
        "side": side,
        "order_type": "market_order",
    }
    sl_label = None
    tp_price = None
    if sym_cfg.trail_sl_pct is not None:
        trail_amt = max(tick, rt(price * sym_cfg.trail_sl_pct, tick))
        signed_trail = trail_amt if side == "buy" else -trail_amt
        body["bracket_trail_amount"] = str(signed_trail)
        sl_label = f"Trail {trail_amt} ({sym_cfg.trail_sl_pct * 100:.2f}%)"
    elif sym_cfg.sl_pct is not None:
        sl = price * (1 - sym_cfg.sl_pct) if side == "buy" else price * (1 + sym_cfg.sl_pct)
        sl_price = str(rt(sl, tick))
        body["bracket_stop_loss_price"] = sl_price
        sl_label = sl_price
    if sym_cfg.tp_pct is not None:
        tp = price * (1 + sym_cfg.tp_pct) if side == "buy" else price * (1 - sym_cfg.tp_pct)
        tp_price = str(rt(tp, tick))
        body["bracket_take_profit_price"] = tp_price
    response = api("POST", "/v2/orders", body=body, auth=True, creds=creds)
    return response, sl_label, tp_price


def _close_position(product_id, close_side, open_size, price, sym_cfg, close_reason, header, creds=None, user_id=0, chat_id=None):
    close_order = api(
        "POST",
        "/v2/orders",
        body={
            "product_id": product_id,
            "size": abs(open_size),
            "side": close_side,
            "order_type": "market_order",
            "reduce_only": True,
        },
        auth=True,
        creds=creds,
    )
    print(f"[{sym_cfg.symbol}] Close order:", close_order)
    for _ in range(10):
        if position_size(product_id, creds=creds) == 0:
            break
        time.sleep(1)
    else:
        raise RuntimeError(
            f"[{sym_cfg.symbol}] Position closure could not be confirmed."
        )

    close_id = _order_id(close_order)
    exit_price = _fill_price(close_order, price)
    closed_trade = tracker.record_close(
        sym_cfg.symbol,
        exit_price,
        close_reason=close_reason,
        order_id=close_id,
        user_id=user_id,
    )
    notify(
        _build_close_notification(
            header,
            sym_cfg,
            _side_label(open_size),
            abs(open_size),
            exit_price,
            closed_trade,
            order_id=close_id,
            user_id=user_id,
        ),
        chat_id=chat_id,
    )


def execute_signal(
    product_id,
    side,
    price,
    sym_cfg,
    tick,
    reverse_position=False,
    known_size=None,
    contract_value=1.0,
    creds=None,
    user_id=0,
    chat_id=None,
):
    side_mode = getattr(sym_cfg, "side_mode", "both") or "both"
    allowed_entry = (
        side_mode == "both"
        or (side_mode == "long" and side == "buy")
        or (side_mode == "short" and side == "sell")
    )

    size = position_size(product_id, creds=creds) if known_size is None else known_size
    if size:
        opposite = (size > 0 and side == "sell") or (size < 0 and side == "buy")
        if not opposite or (not reverse_position and allowed_entry):
            print(f"[{sym_cfg.symbol}] Position already open, skipping.")
            return size

        if not allowed_entry:
            _close_position(
                product_id,
                side,
                size,
                price,
                sym_cfg,
                close_reason="signal_exit",
                header="POSITION CLOSED (SIGNAL EXIT)",
                creds=creds,
                user_id=user_id,
                chat_id=chat_id,
            )
            return 0

        _close_position(
            product_id,
            side,
            size,
            price,
            sym_cfg,
            close_reason="reversal",
            header="POSITION CLOSED (REVERSAL)",
            creds=creds,
            user_id=user_id,
            chat_id=chat_id,
        )

    if not allowed_entry:
        return 0

    order_res, sl_label, tp_price = place_order(product_id, side, price, sym_cfg, tick, creds=creds)
    print(f"[{sym_cfg.symbol}] Order:", order_res)
    order_id = _order_id(order_res)
    entry_price = _fill_price(order_res, price)
    tracker.record_open(
        sym_cfg.symbol,
        sym_cfg.strategy,
        sym_cfg.timeframe,
        side,
        sym_cfg.size,
        entry_price,
        contract_value=contract_value,
        order_id=order_id,
        user_id=user_id,
    )
    order_lines = [
        f"ORDER OPENED | {sym_cfg.symbol}",
        f"Side: {side.upper()} | Size: {sym_cfg.size}",
        f"Strategy: {sym_cfg.strategy} ({sym_cfg.timeframe})",
        f"Entry Price: {entry_price}",
        f"SL: {sl_label or 'None'} | TP: {tp_price or 'None'}",
    ]
    if order_id is not None:
        order_lines.append(f"Order ID: {order_id}")
    notify("\n".join(order_lines), chat_id=chat_id)
    return sym_cfg.size if side == "buy" else -sym_cfg.size


def next_run_time(tf, now=None):
    current = time.time() if now is None else now
    return current + (tf - (current % tf) + 3)


def _sub_to_symbol_config(sub):
    return config.SymbolConfig(
        symbol=sub["symbol"],
        strategy=sub["strategy"],
        timeframe=sub["timeframe"],
        size=int(sub["size"]),
        sl_pct=sub["sl_pct"],
        tp_pct=sub["tp_pct"],
        tick=sub["tick"],
        side_mode=sub.get("side_mode") or "both",
        trail_sl_pct=sub.get("trail_sl_pct"),
    )


def _get_cached_product(symbol, product_cache, fallback_tick=None):
    if symbol not in product_cache:
        product_cache[symbol] = get_product_info(symbol, fallback_tick)
    return product_cache[symbol]


def _notify_sub_error(sub, error):
    message = str(error)
    now = time.time()
    if (
        sub.get("last_error") == message
        and now - float(sub.get("last_error_at") or 0.0) < ERROR_NOTIFY_COOLDOWN
    ):
        return
    tracker.update_subscription_state(sub["id"], last_error=message, last_error_at=now)
    notify(
        "\n".join([
            f"BOT ERROR | {sub['symbol']}",
            f"Strategy: {sub['strategy']} ({sub['timeframe']})",
            f"Error: {message}",
        ]),
        chat_id=sub["telegram_chat_id"],
    )


def _run_subscription_for_candle(sub, signal, price, product_info):
    pid, tick, contract_value = product_info
    sym_cfg = _sub_to_symbol_config(sub)
    strategy = STRATEGIES[sym_cfg.strategy]
    creds = (sub["api_key"], crypto.decrypt_secret(sub["api_secret_enc"]))
    chat_id = sub["telegram_chat_id"]
    user_id = sub["user_id"]

    prev_size = sub.get("last_position_size")
    current_size = None

    if not config.DRY_RUN:
        current_size = position_size(pid, creds=creds)
        if prev_size is not None and prev_size != 0 and current_size == 0:
            close_side = "sell" if prev_size > 0 else "buy"
            exit_price = _latest_close_fill_price(pid, close_side, price, creds=creds)
            closed_trade = tracker.record_close(
                sym_cfg.symbol,
                exit_price,
                close_reason="sl_tp_manual",
                user_id=user_id,
            )
            notify(
                _build_close_notification(
                    "POSITION CLOSED (SL/TP/MANUAL)",
                    sym_cfg,
                    _side_label(prev_size),
                    abs(prev_size),
                    exit_price,
                    closed_trade,
                    user_id=user_id,
                ),
                chat_id=chat_id,
            )
        new_size = current_size
        if signal:
            new_size = execute_signal(
                pid,
                signal,
                price,
                sym_cfg,
                tick,
                reverse_position=strategy in REVERSAL_STRATEGIES,
                known_size=current_size,
                contract_value=contract_value,
                creds=creds,
                user_id=user_id,
                chat_id=chat_id,
            )
        tracker.update_subscription_state(
            sub["id"],
            last_position_size=new_size,
            last_error=None,
        )
    else:
        tracker.update_subscription_state(sub["id"], last_error=None)


def _run_stream_step(symbol, timeframe, stream_state, subs, product_cache):
    df = get_candles(symbol, timeframe)
    if df.empty:
        return
    candle = df["time"].iloc[-1]
    if stream_state["last_candle"] is not None and candle <= stream_state["last_candle"]:
        return

    stream_state["last_candle"] = candle
    price = float(df["close"].iloc[-1])
    stream_state["last_price"] = price

    # Compute each needed strategy signal once for this closed candle.
    signals = {}
    for sub in subs:
        strat_name = sub["strategy"]
        if strat_name not in signals:
            strategy = STRATEGIES.get(strat_name)
            if strategy is None:
                continue
            signals[strat_name] = strategy.get_signal(df)

    for strat_name, sig in signals.items():
        print(
            time.strftime("%H:%M:%S"),
            f"[{symbol} {timeframe} {strat_name}] close={price} signal={sig}",
        )

    for sub in subs:
        strat_name = sub["strategy"]
        if strat_name not in signals:
            continue
        try:
            product_info = _get_cached_product(symbol, product_cache, sub.get("tick"))
            _run_subscription_for_candle(sub, signals[strat_name], price, product_info)
        except Exception as exc:
            print(f"[user={sub['user_id']} {symbol}] Error:", exc)
            _notify_sub_error(sub, exc)


def _run_dry_fallback_step(sym_cfg, stream_state):
    df = get_candles(sym_cfg.symbol, sym_cfg.timeframe)
    if df.empty:
        return
    candle = df["time"].iloc[-1]
    if stream_state["last_candle"] is not None and candle <= stream_state["last_candle"]:
        return
    stream_state["last_candle"] = candle
    price = float(df["close"].iloc[-1])
    stream_state["last_price"] = price
    strategy = STRATEGIES[sym_cfg.strategy]
    sig = strategy.get_signal(df)
    print(
        time.strftime("%H:%M:%S"),
        f"[{sym_cfg.symbol} {sym_cfg.timeframe} {sym_cfg.strategy}] close={price} signal={sig}",
    )


def _daily_report_enabled():
    raw = config.read_optional_str("DAILY_REPORT")
    return True if raw is None else raw.lower() == "true"


def _daily_report_hhmm():
    raw = config.read_optional_str("DAILY_REPORT_TIME") or "23:59"
    parts = raw.split(":")
    if len(parts) != 2:
        raise ValueError("DAILY_REPORT_TIME must be HH:MM (24-hour format).")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("DAILY_REPORT_TIME must be a valid 24-hour time (00:00 to 23:59).")
    return hour, minute


def _next_daily_report_ts(hour, minute, now=None):
    current = datetime.now().astimezone() if now is None else datetime.fromtimestamp(now).astimezone()
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if current >= target:
        target += timedelta(days=1)
    return target.timestamp()


def _get_latest_price(symbol, latest_prices):
    if symbol in latest_prices and latest_prices[symbol] is not None:
        return float(latest_prices[symbol])
    for tf in ("15m", "5m", "1m"):
        df = get_candles(symbol, tf, n=5)
        if not df.empty:
            price = float(df["close"].iloc[-1])
            latest_prices[symbol] = price
            return price
    return None


def _get_user_leverage(product_id, user_row):
    if not (user_row and user_row.get("api_key") and user_row.get("api_secret_enc")):
        return None
    try:
        creds = (user_row["api_key"], crypto.decrypt_secret(user_row["api_secret_enc"]))
        return get_order_leverage(product_id, creds)
    except Exception:
        return None


def _telegram_poller_loop(latest_prices, wake_event):
    raw_offset = tracker.get_meta("tg_update_offset")
    offset = int(raw_offset) if raw_offset else None
    while True:
        try:
            updates = get_updates(offset=offset, timeout=25)
            for upd in updates:
                offset = upd["update_id"] + 1
                tg_commands.handle_update(
                    upd,
                    verify_creds_fn=verify_credentials,
                    product_fn=get_product_info,
                    strategies=STRATEGIES,
                    timeframes=TF_SECONDS,
                    price_fn=lambda sym: _get_latest_price(sym, latest_prices),
                    leverage_fn=_get_user_leverage,
                    open_prices_fn=lambda: dict(latest_prices),
                    on_change_fn=wake_event.set,
                )
                tracker.set_meta("tg_update_offset", offset)
        except Exception as exc:
            print("[telegram-poller] Error:", exc)
            time.sleep(5)


def main():
    tracker.init_db()
    tracker.seed_default_user_from_env()

    product_cache = {}
    stream_states = {}
    latest_prices = {}
    wake_event = threading.Event()

    if tg_config.ENABLED and tg_config.BOT_TOKEN:
        poller = threading.Thread(
            target=_telegram_poller_loop,
            args=(latest_prices, wake_event),
            daemon=True,
        )
        poller.start()
        print("Telegram command listener started.")

    subs = tracker.get_active_subscriptions()
    print(f"Bot started | DRY_RUN={config.DRY_RUN} | {config.BASE_URL} | active_subscriptions={len(subs)}")
    if tg_config.CHAT_ID:
        notify(f"BOT STARTED | DRY_RUN={config.DRY_RUN} | Active subscriptions: {len(subs)}")

    daily_enabled = _daily_report_enabled()
    report_hour, report_minute = _daily_report_hhmm()
    next_report_at = _next_daily_report_ts(report_hour, report_minute) if daily_enabled else None

    while True:
        now = time.time()
        subs = tracker.get_active_subscriptions()

        if subs:
            grouped = {}
            for sub in subs:
                if sub["strategy"] not in STRATEGIES or sub["timeframe"] not in TF_SECONDS:
                    continue
                grouped.setdefault((sub["symbol"], sub["timeframe"]), []).append(sub)

            for key in list(stream_states):
                if key not in grouped:
                    del stream_states[key]

            for (symbol, timeframe), group_subs in grouped.items():
                st = stream_states.setdefault(
                    (symbol, timeframe),
                    {"last_candle": None, "last_price": None, "next_run": 0.0},
                )
                if now < st["next_run"]:
                    continue
                try:
                    _run_stream_step(symbol, timeframe, st, group_subs, product_cache)
                    if st["last_price"] is not None:
                        latest_prices[symbol] = st["last_price"]
                except Exception as exc:
                    print(f"[{symbol} {timeframe}] Market Error:", exc)
                st["next_run"] = next_run_time(TF_SECONDS[timeframe])
        elif config.DRY_RUN:
            # Dry-run fallback using .env/.env.test SYMBOLS when no DB subscriptions exist yet.
            for sym_cfg in config.SYMBOLS:
                if sym_cfg.strategy not in STRATEGIES or sym_cfg.timeframe not in TF_SECONDS:
                    continue
                key = (sym_cfg.symbol, sym_cfg.timeframe)
                st = stream_states.setdefault(
                    key,
                    {"last_candle": None, "last_price": None, "next_run": 0.0},
                )
                if now < st["next_run"]:
                    continue
                try:
                    _run_dry_fallback_step(sym_cfg, st)
                    if st["last_price"] is not None:
                        latest_prices[sym_cfg.symbol] = st["last_price"]
                except Exception as exc:
                    print(f"[{sym_cfg.symbol}] Error:", exc)
                st["next_run"] = next_run_time(TF_SECONDS[sym_cfg.timeframe])

        if daily_enabled and time.time() >= next_report_at:
            for user in tracker.list_users():
                has_subs = bool(tracker.get_user_subscriptions(user["id"]))
                has_trades = bool(tracker.get_closed_trades(user_id=user["id"]))
                if user.get("api_key") or has_subs or has_trades:
                    notify(
                        tracker.format_daily_report(
                            open_prices=dict(latest_prices),
                            user_id=user["id"],
                        ),
                        chat_id=user["telegram_chat_id"],
                    )
            next_report_at = _next_daily_report_ts(report_hour, report_minute, now=time.time() + 60)

        wake_times = [st["next_run"] for st in stream_states.values() if st["next_run"] > 0]
        if next_report_at is not None:
            wake_times.append(next_report_at)
        sleep_for = max(1.0, min(wake_times) - time.time()) if wake_times else 10.0
        wake_event.wait(timeout=sleep_for)
        wake_event.clear()


if __name__ == "__main__":
    main()
