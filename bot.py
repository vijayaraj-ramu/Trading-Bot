"""
Delta Exchange India - indicator bot
Install:  python -m pip install -r requirements.txt
Run:      BOT_ENV=test python bot.py or python bot.py for live settings.
"""
import time, hmac, hashlib, json
import requests
import pandas as pd

import config
from strategies import ema_crossover, supertrend, supertrend_recovery

TF_SECONDS = {"5s":5,"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
              "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400}


def api(method, path, params=None, body=None, auth=False):
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    payload = json.dumps(body) if body else ""
    headers = {"User-Agent": "python-bot", "Content-Type": "application/json"}
    if auth:
        ts = str(int(time.time()))
        msg = method + ts + path + query + payload
        sig = hmac.new(config.API_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
        headers.update({"api-key": config.API_KEY, "timestamp": ts, "signature": sig})
    r = requests.request(method, config.BASE_URL + path + query,
                         data=payload or None, headers=headers, timeout=15)
    data = r.json()
    if not r.ok or data.get("success") is False:
        raise RuntimeError(f"API error {r.status_code}: {data}")
    return data


def get_product_info(symbol, fallback_tick=None):
    result = api("GET", f"/v2/products/{symbol}")["result"]
    raw_tick = result.get("tick_size")
    tick = float(raw_tick) if raw_tick is not None else fallback_tick
    if tick is None or tick <= 0:
        raise ValueError(f"Invalid tick size for {symbol}: {tick!r}")
    return int(result["id"]), tick


def get_candles(symbol, timeframe, n=200):
    tf = TF_SECONDS[timeframe]
    end = int(time.time())
    start = end - tf * n
    res = api("GET", "/v2/history/candles",
              {"resolution": timeframe, "symbol": symbol, "start": start, "end": end})
    if not res["result"]:
        return pd.DataFrame()
    df = pd.DataFrame(res["result"]).sort_values("time").reset_index(drop=True)
    df = df[df["time"] + tf <= end]          # keep CLOSED candles only
    return df.reset_index(drop=True)


def position_size(product_id):
    res = api("GET", "/v2/positions", {"product_id": product_id}, auth=True)
    result = res["result"]
    if isinstance(result, list):
        sizes = [int(row["size"]) for row in result if int(row["product_id"]) == product_id]
        if len(sizes) > 1:
            raise RuntimeError("Multiple positions returned for this product.")
        return sizes[0] if sizes else 0
    return int(result["size"])


def rt(x, tick):  # round to tick
    return round(round(x / tick) * tick, 8)


def place_order(product_id, side, price, sym_cfg, tick):
    body = {
        "product_id": product_id,
        "size": sym_cfg.size,
        "side": side,
        "order_type": "market_order",
    }
    if sym_cfg.sl_pct is not None:
        sl = price * (1 - sym_cfg.sl_pct) if side == "buy" else price * (1 + sym_cfg.sl_pct)
        body["bracket_stop_loss_price"] = str(rt(sl, tick))
    if sym_cfg.tp_pct is not None:
        tp = price * (1 + sym_cfg.tp_pct) if side == "buy" else price * (1 - sym_cfg.tp_pct)
        body["bracket_take_profit_price"] = str(rt(tp, tick))
    return api("POST", "/v2/orders", body=body, auth=True)


def execute_signal(product_id, side, price, sym_cfg, tick, reverse_position=False):
    size = position_size(product_id)
    if size:
        opposite = (size > 0 and side == "sell") or (size < 0 and side == "buy")
        if not reverse_position or not opposite:
            print(f"[{sym_cfg.symbol}] Position already open, skipping.")
            return

        close_order = api("POST", "/v2/orders", body={
            "product_id": product_id,
            "size": abs(size),
            "side": side,
            "order_type": "market_order",
            "reduce_only": True,
        }, auth=True)
        print(f"[{sym_cfg.symbol}] Close order:", close_order)
        for _ in range(10):
            if position_size(product_id) == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError(f"[{sym_cfg.symbol}] Position closure could not be confirmed. Reversal entry skipped.")

    print(f"[{sym_cfg.symbol}] Order:", place_order(product_id, side, price, sym_cfg, tick))


STRATEGIES = {
    "ema_crossover": ema_crossover,
    "supertrend": supertrend,
    "supertrend_recovery": supertrend_recovery,
}
REVERSAL_STRATEGIES = {supertrend, supertrend_recovery}


def next_run_time(tf, now=None):
    current = time.time() if now is None else now
    return current + (tf - (current % tf) + 3)


def build_symbol_states():
    states = []
    for sym_cfg in config.SYMBOLS:
        strategy = STRATEGIES.get(sym_cfg.strategy)
        if strategy is None:
            raise ValueError(
                f"Unknown strategy {sym_cfg.strategy!r} for {sym_cfg.symbol}. "
                f"Choose from {', '.join(STRATEGIES)}."
            )
        if sym_cfg.timeframe not in TF_SECONDS:
            raise ValueError(
                f"Unsupported timeframe {sym_cfg.timeframe!r} for {sym_cfg.symbol}. "
                f"Choose from {', '.join(TF_SECONDS)}."
            )
        pid, tick = get_product_info(sym_cfg.symbol, sym_cfg.tick)
        states.append({
            "cfg": sym_cfg,
            "strategy": strategy,
            "tf": TF_SECONDS[sym_cfg.timeframe],
            "product_id": pid,
            "tick": tick,
            "last_candle": None,
            "next_run": 0.0,
        })
    return states


def run_symbol_step(state):
    cfg = state["cfg"]
    df = get_candles(cfg.symbol, cfg.timeframe)
    if df.empty:
        return
    candle = df["time"].iloc[-1]
    if state["last_candle"] is not None and candle <= state["last_candle"]:
        return

    state["last_candle"] = candle
    signal = state["strategy"].get_signal(df)
    price = float(df["close"].iloc[-1])
    print(
        time.strftime("%H:%M:%S"),
        f"[{cfg.symbol} {cfg.timeframe} {cfg.strategy}] close={price} signal={signal}",
    )
    if signal and not config.DRY_RUN:
        execute_signal(
            state["product_id"],
            signal,
            price,
            cfg,
            state["tick"],
            reverse_position=state["strategy"] in REVERSAL_STRATEGIES,
        )


def main():
    states = build_symbol_states()
    print(f"Bot started | DRY_RUN={config.DRY_RUN} | {config.BASE_URL}")
    for state in states:
        cfg = state["cfg"]
        print(
            f"  - {cfg.symbol}: timeframe={cfg.timeframe} strategy={cfg.strategy} "
            f"size={cfg.size} sl={cfg.sl_pct} tp={cfg.tp_pct} "
            f"tick={state['tick']} product_id={state['product_id']}"
        )

    while True:
        now = time.time()
        for state in states:
            if now < state["next_run"]:
                continue
            try:
                run_symbol_step(state)
            except Exception as e:
                print(f"[{state['cfg'].symbol}] Error:", e)
            state["next_run"] = next_run_time(state["tf"])

        sleep_for = max(1.0, min(state["next_run"] for state in states) - time.time())
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
