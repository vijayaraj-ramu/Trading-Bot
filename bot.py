"""
Delta Exchange India - multi-user indicator bot
Install:  python -m pip install -r requirements.txt
Run:      python bot.py
"""
import hashlib
import hmac
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400,
}

STRATEGIES = {
    "ema_crossover": ema_crossover,
    "supertrend": supertrend,
    "supertrend_recovery": supertrend_recovery,
}
REVERSAL_STRATEGIES = {supertrend, supertrend_recovery}
ERROR_NOTIFY_COOLDOWN = 300
_PRODUCT_CACHE_LOCK = threading.Lock()
_LATEST_PRICES_LOCK = threading.Lock()


def api(method, path, params=None, body=None, auth=False, creds=None):
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    payload = json.dumps(body) if body else ""
    headers = {"User-Agent": "python-bot", "Content-Type": "application/json"}
    if auth:
        if creds is None:
            raise ValueError("API credentials are required for authenticated requests.")
        api_key, api_secret = creds
        ts = str(int(time.time()))
        msg = method + ts + path + query + payload
        sig = hmac.new(api_secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        headers.update({"api-key": api_key, "timestamp": ts, "signature": sig})
    r = requests.request(
        method, config.BASE_URL + path + query, data=payload or None, headers=headers, timeout=15
    )
    try:
        data = r.json()
    except ValueError:
        snippet = (r.text or "").strip().splitlines()[0][:200] if r.text else "<empty>"
        raise RuntimeError(f"API error {r.status_code}: non-JSON response: {snippet}")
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


def get_wallet_balance(creds, preferred_assets=("USD", "USDT")):
    """Return (available_balance, total_balance, asset_symbol) or None if unavailable."""
    if not creds:
        return None
    try:
        res = api("GET", "/v2/wallet/balances", auth=True, creds=creds)
        rows = res.get("result") or []
        if not isinstance(rows, list) or not rows:
            return None
        for asset in preferred_assets:
            for row in rows:
                if (row.get("asset_symbol") or "").upper() == asset:
                    avail = float(row.get("available_balance") or 0.0)
                    total = float(row.get("balance") or 0.0)
                    return avail, total, asset
        # Fallback to first row with a non-zero balance or first entry
        best = max(rows, key=lambda r: float(r.get("available_balance") or 0.0))
        return (
            float(best.get("available_balance") or 0.0),
            float(best.get("balance") or 0.0),
            best.get("asset_symbol") or "USD",
        )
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
    side_icon = "📈" if closed_side == "LONG" else "📉"
    pnl_icon = "⚪"
    if closed_trade is not None:
        pnl_icon = "🟢" if closed_trade["pnl"] > 0 else ("🔴" if closed_trade["pnl"] < 0 else "⚪")

    lines = [
        f"{pnl_icon} {header} | {sym_cfg.symbol}",
        f"{side_icon} Closed: {closed_side} | 📦 Size: {closed_size}",
        f"📊 Strategy: {sym_cfg.strategy} ({sym_cfg.timeframe})",
    ]
    if closed_trade is not None:
        pnl = closed_trade["pnl"]
        pnl_pct = closed_trade["pnl_pct"]
        lines.append(f"💱 Entry: {closed_trade['entry_price']} → Exit: {exit_price}")
        lines.append(f"💰 PnL: {tracker.format_usd_inr(pnl)} ({pnl_pct:+.2f}%)")
    else:
        lines.append(f"💵 Ref Price: {exit_price}")

    if order_id is not None:
        lines.append(f"🆔 Order ID: {order_id}")

    summaries = tracker.get_strategy_summary(sym_cfg.strategy, user_id=user_id)
    if summaries:
        s = summaries[0]
        lines.append(
            f"📈 Stats ({s['strategy']}): {s['closed_trades']} trades | "
            f"W={s['wins']} / L={s['losses']} ({s['win_rate']:.1f}%) | "
            f"Net={tracker.format_usd_inr(s['total_pnl'])}"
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
        signed_trail = -trail_amt if side == "buy" else trail_amt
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
    side_icon = "📈" if side == "buy" else "📉"
    order_lines = [
        f"{side_icon} ORDER OPENED | {sym_cfg.symbol}",
        f"Side: {side.upper()} | 📦 Size: {sym_cfg.size}",
        f"📊 Strategy: {sym_cfg.strategy} ({sym_cfg.timeframe})",
        f"💵 Entry Price: {entry_price}",
        f"🛑 SL: {sl_label or 'None'} | 🎯 TP: {tp_price or 'None'}",
    ]
    if order_id is not None:
        order_lines.append(f"🆔 Order ID: {order_id}")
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
    with _PRODUCT_CACHE_LOCK:
        cached = product_cache.get(symbol)
    if cached is not None:
        return cached
    info = get_product_info(symbol, fallback_tick)
    with _PRODUCT_CACHE_LOCK:
        return product_cache.setdefault(symbol, info)


def _snapshot_latest_prices(latest_prices):
    with _LATEST_PRICES_LOCK:
        return dict(latest_prices)


def _set_latest_price(latest_prices, symbol, price):
    with _LATEST_PRICES_LOCK:
        latest_prices[symbol] = price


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
            f"🚨 BOT ERROR | {sub['symbol']}",
            f"📊 Strategy: {sub['strategy']} ({sub['timeframe']})",
            f"⚠️ Error: {message}",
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

    runnable = [sub for sub in subs if sub["strategy"] in signals]
    if not runnable:
        return

    # Prime product info once per symbol when cold to avoid duplicate API lookups across users.
    try:
        _get_cached_product(symbol, product_cache, runnable[0].get("tick"))
    except Exception:
        pass

    def _process_sub(sub):
        strat_name = sub["strategy"]
        try:
            product_info = _get_cached_product(symbol, product_cache, sub.get("tick"))
            _run_subscription_for_candle(sub, signals[strat_name], price, product_info)
        except Exception as exc:
            print(f"[user={sub['user_id']} {symbol}] Error:", exc)
            _notify_sub_error(sub, exc)

    if len(runnable) == 1:
        _process_sub(runnable[0])
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(runnable))) as pool:
            list(pool.map(_process_sub, runnable))


def _daily_report_enabled():
    return bool(config.DAILY_REPORT)


def _daily_report_hhmm():
    raw = config.DAILY_REPORT_TIME or "23:59"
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
    with _LATEST_PRICES_LOCK:
        cached = latest_prices.get(symbol)
    if cached is not None:
        return float(cached)
    for tf in ("15m", "5m", "1m"):
        df = get_candles(symbol, tf, n=5)
        if not df.empty:
            price = float(df["close"].iloc[-1])
            _set_latest_price(latest_prices, symbol, price)
            return price
    return None


def _user_creds(user_row):
    if not (user_row and user_row.get("api_key") and user_row.get("api_secret_enc")):
        return None
    try:
        return user_row["api_key"], crypto.decrypt_secret(user_row["api_secret_enc"])
    except Exception:
        return None


def _get_user_leverage(product_id, user_row):
    creds = _user_creds(user_row)
    return get_order_leverage(product_id, creds) if creds else None


def _get_user_balance(user_row):
    creds = _user_creds(user_row)
    return get_wallet_balance(creds) if creds else None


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
                    balance_fn=_get_user_balance,
                    open_prices_fn=lambda: _snapshot_latest_prices(latest_prices),
                    on_change_fn=wake_event.set,
                )
                tracker.set_meta("tg_update_offset", offset)
        except Exception as exc:
            print("[telegram-poller] Error:", exc)
            time.sleep(5)


def main():
    tracker.init_db()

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
    print(f"Bot started | {config.BASE_URL} | active_subscriptions={len(subs)}")
    for user in tracker.list_users():
        if not user.get("is_active"):
            continue
        active_subs = tracker.get_user_subscriptions(user["id"], active_only=True)
        has_key = bool(user.get("api_key") and user.get("api_secret_enc"))
        if has_key or active_subs:
            notify(
                f"🚀 BOT STARTED | Active subscriptions: {len(active_subs)}",
                chat_id=user["telegram_chat_id"],
            )

    daily_enabled = _daily_report_enabled()
    report_hour, report_minute = _daily_report_hhmm()
    next_report_at = _next_daily_report_ts(report_hour, report_minute) if daily_enabled else None

    while True:
        now = time.time()
        subs = tracker.get_active_subscriptions()

        grouped = {}
        for sub in subs:
            if sub["strategy"] not in STRATEGIES or sub["timeframe"] not in TF_SECONDS:
                continue
            grouped.setdefault((sub["symbol"], sub["timeframe"]), []).append(sub)

        for key in list(stream_states):
            if key not in grouped:
                del stream_states[key]

        due_streams = []
        for (symbol, timeframe), group_subs in grouped.items():
            st = stream_states.setdefault(
                (symbol, timeframe),
                {"last_candle": None, "last_price": None, "next_run": 0.0, "errors": 0},
            )
            if now >= st["next_run"]:
                due_streams.append((symbol, timeframe, st, group_subs))

        def _run_due(item):
            symbol, timeframe, st, group_subs = item
            try:
                _run_stream_step(symbol, timeframe, st, group_subs, product_cache)
                if st["last_price"] is not None:
                    _set_latest_price(latest_prices, symbol, st["last_price"])
                st["errors"] = 0
                st["next_run"] = next_run_time(TF_SECONDS[timeframe])
            except Exception as exc:
                st["errors"] = st.get("errors", 0) + 1
                backoff = min(60, 10 * st["errors"])
                regular_next = next_run_time(TF_SECONDS[timeframe])
                st["next_run"] = min(regular_next, time.time() + backoff)
                print(
                    f"[{symbol} {timeframe}] Market Error (retry in {int(max(1, st['next_run'] - time.time()))}s):",
                    exc,
                )

        if len(due_streams) == 1:
            _run_due(due_streams[0])
        elif due_streams:
            with ThreadPoolExecutor(max_workers=min(4, len(due_streams))) as pool:
                list(pool.map(_run_due, due_streams))

        if daily_enabled and time.time() >= next_report_at:
            for user in tracker.list_users():
                has_subs = bool(tracker.get_user_subscriptions(user["id"]))
                has_trades = bool(tracker.get_closed_trades(user_id=user["id"]))
                if user.get("api_key") or has_subs or has_trades:
                    notify(
                        tracker.format_daily_report(
                            open_prices=_snapshot_latest_prices(latest_prices),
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
