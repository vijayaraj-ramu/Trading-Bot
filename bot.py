"""
Delta Exchange India - indicator bot
Install:  python -m pip install -r requirements.txt
Run:      BOT_ENV=test python bot.py or python bot.py for live settings.
"""
import time, hmac, hashlib, json
import requests
import pandas as pd

import config
from strategies import ema_crossover, supertrend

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


def get_product_id():
    return api("GET", f"/v2/products/{config.SYMBOL}")["result"]["id"]


def get_candles(n=200):
    tf = TF_SECONDS[config.TIMEFRAME]
    end = int(time.time())
    start = end - tf * n
    res = api("GET", "/v2/history/candles",
              {"resolution": config.TIMEFRAME, "symbol": config.SYMBOL, "start": start, "end": end})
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


def rt(x):  # round to tick
    return round(round(x / config.TICK) * config.TICK, 8)


def place_order(product_id, side, price):
    if side == "buy":
        sl, tp = price * (1 - config.SL_PCT), price * (1 + config.TP_PCT)
    else:
        sl, tp = price * (1 + config.SL_PCT), price * (1 - config.TP_PCT)
    body = {
        "product_id": product_id,
        "size": config.SIZE,
        "side": side,
        "order_type": "market_order",
        "bracket_stop_loss_price": str(rt(sl)),
        "bracket_take_profit_price": str(rt(tp)),
    }
    return api("POST", "/v2/orders", body=body, auth=True)


def execute_signal(product_id, side, price, reverse_position=False):
    size = position_size(product_id)
    if size:
        opposite = (size > 0 and side == "sell") or (size < 0 and side == "buy")
        if not reverse_position or not opposite:
            print("Position already open, skipping.")
            return

        close_order = api("POST", "/v2/orders", body={
            "product_id": product_id,
            "size": abs(size),
            "side": side,
            "order_type": "market_order",
            "reduce_only": True,
        }, auth=True)
        print("Close order:", close_order)
        for _ in range(10):
            if position_size(product_id) == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("Position closure could not be confirmed. Reversal entry skipped.")

    print("Order:", place_order(product_id, side, price))


STRATEGIES = {
    "ema_crossover": ema_crossover,
    "supertrend": supertrend,
}


def main():
    strategy = STRATEGIES.get(config.STRATEGY)
    if strategy is None:
        raise ValueError(f"Unknown strategy {config.STRATEGY!r}. Choose from {', '.join(STRATEGIES)}.")
    pid = get_product_id()
    tf = TF_SECONDS[config.TIMEFRAME]
    print(f"Bot started: {config.SYMBOL} {config.TIMEFRAME} strategy={config.STRATEGY} "
          f"| product_id={pid} | DRY_RUN={config.DRY_RUN} | {config.BASE_URL}")
    last_candle = None
    while True:
        try:
            df = get_candles()
            if not df.empty:
                candle = df["time"].iloc[-1]
                if last_candle is None or candle > last_candle:
                    last_candle = candle
                    signal = strategy.get_signal(df)
                    price = float(df["close"].iloc[-1])
                    print(time.strftime("%H:%M:%S"), f"close={price} signal={signal}")
                    if signal and not config.DRY_RUN:
                        execute_signal(pid, signal, price, reverse_position=strategy is supertrend)
        except Exception as e:
            print("Error:", e)
        # sleep until just after the next candle closes
        time.sleep(tf - (time.time() % tf) + 3)


if __name__ == "__main__":
    main()
