"""Backtest trading strategies against historical Delta Exchange candles."""

import argparse
import time
from datetime import datetime

import pandas as pd
import requests

import config
from strategies import supertrend, supertrend_recovery
from tracker import config as tracker_config
from tracker.db import format_usd_inr

TF_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400,
}
REVERSAL_STRATEGIES = {"supertrend", "supertrend_recovery"}
STRATEGY_NAMES = ("supertrend", "supertrend_recovery")
MAX_CANDLES_PER_CALL = 1500


def _rt(x, tick):
    return round(round(x / tick) * tick, 8) if tick else float(x)


def fetch_product_meta(symbol):
    """Fetch contract_value and tick_size for symbol from Delta Exchange public API."""
    url = f"{config.BASE_URL}/v2/products/{symbol}"
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    result = (r.json() or {}).get("result") or {}
    tick = float(result.get("tick_size") or 0.01)
    cv = float(result.get("contract_value") or 1.0)
    return tick if tick > 0 else 0.01, cv if cv > 0 else 1.0


def fetch_historical_candles(symbol, timeframe, days, warmup=30):
    """Fetch closed historical candles for the past `days` days plus warmup bars."""
    tf = TF_SECONDS[timeframe]
    end = int(time.time())
    start = end - int(days * 86400) - int(warmup * tf)
    chunks = []
    cursor_end = end
    chunk_span = MAX_CANDLES_PER_CALL * tf

    while cursor_end > start:
        cursor_start = max(start, cursor_end - chunk_span)
        r = requests.get(
            f"{config.BASE_URL}/v2/history/candles",
            params={"resolution": timeframe, "symbol": symbol, "start": cursor_start, "end": cursor_end},
            timeout=20,
        )
        r.raise_for_status()
        rows = (r.json() or {}).get("result") or []
        if rows:
            chunks.extend(rows)
        if cursor_start <= start:
            break
        cursor_end = cursor_start - tf

    if not chunks:
        return pd.DataFrame()

    df = pd.DataFrame(chunks).drop_duplicates(subset=["time"]).sort_values("time").reset_index(drop=True)
    df = df[df["time"] + tf <= end].reset_index(drop=True)
    return df


def _strategy_signals(df, strategy_name):
    """Return list of (signal, st_band) per bar matching live strategy behavior."""
    if strategy_name == "supertrend":
        history = supertrend.strategy.get_trend_history(df)
        return [
            (("buy" if curr == 1 else "sell") if curr != prev else None, None)
            for prev, curr in history
        ]

    if strategy_name == "supertrend_recovery":
        history = supertrend_recovery.strategy.get_trend_history(df)
        return [
            (
                ("buy" if curr == 1 else "sell")
                if (prev is not None and curr != prev)
                else None,
                band,
            )
            for prev, curr, band in history
        ]

    raise ValueError(f"Unknown strategy: {strategy_name}")


def _init_sl_tp(side, entry_price, sl_pct, trail_sl_pct, tp_pct, tick):
    sl_price = None
    tp_price = None
    if trail_sl_pct is not None:
        trail_amt = max(tick, _rt(entry_price * trail_sl_pct, tick))
        sl_price = _rt(entry_price - trail_amt if side == "buy" else entry_price + trail_amt, tick)
    elif sl_pct is not None:
        raw_sl = entry_price * (1 - sl_pct) if side == "buy" else entry_price * (1 + sl_pct)
        sl_price = _rt(raw_sl, tick)

    if tp_pct is not None:
        raw_tp = entry_price * (1 + tp_pct) if side == "buy" else entry_price * (1 - tp_pct)
        tp_price = _rt(raw_tp, tick)
    return sl_price, tp_price


def run_backtest(
    df,
    strategy_name,
    size=10,
    contract_value=1.0,
    tick=0.01,
    side_mode="both",
    sl_pct=None,
    trail_sl_pct=None,
    tp_pct=None,
    fee_pct=0.0005,
    warmup=30,
):
    """Simulate trades over historical candles and return trade list + performance summary."""
    if df.empty or len(df) <= warmup:
        return _summarize(strategy_name, len(df), [])

    signals = _strategy_signals(df, strategy_name)
    reverse_position = strategy_name in REVERSAL_STRATEGIES

    trades = []
    pos = None

    def _open_trade(side, entry_px, bar_time):
        sl_px, tp_px = _init_sl_tp(side, entry_px, sl_pct, trail_sl_pct, tp_pct, tick)
        entry_fee = abs(size) * contract_value * entry_px * fee_pct
        return {
            "side": side,
            "entry_price": entry_px,
            "entry_time": bar_time,
            "sl_price": sl_px,
            "tp_price": tp_px,
            "entry_fee": entry_fee,
            "best_price": entry_px,
        }

    def _close_trade(open_pos, exit_px, bar_time, reason):
        direction = 1.0 if open_pos["side"] == "buy" else -1.0
        gross_pnl = (exit_px - open_pos["entry_price"]) * direction * size * contract_value
        exit_fee = abs(size) * contract_value * exit_px * fee_pct
        total_fee = open_pos["entry_fee"] + exit_fee
        net_pnl = gross_pnl - total_fee
        notional = open_pos["entry_price"] * size * contract_value
        pnl_pct = (net_pnl / notional) * 100.0 if notional else 0.0
        trades.append({
            "side": open_pos["side"],
            "entry_price": open_pos["entry_price"],
            "exit_price": exit_px,
            "entry_time": open_pos["entry_time"],
            "exit_time": bar_time,
            "reason": reason,
            "gross_pnl": gross_pnl,
            "fee": total_fee,
            "pnl": net_pnl,
            "pnl_pct": pnl_pct,
        })

    for i in range(warmup, len(df)):
        row = df.iloc[i]
        bar_time = int(row["time"])
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])
        sig, st_band = signals[i]

        # 1. Check intrabar SL/TP triggers conservatively (SL checked before TP).
        if pos is not None:
            if trail_sl_pct is not None:
                trail_amt = max(tick, _rt(pos["entry_price"] * trail_sl_pct, tick))
                if pos["side"] == "buy" and high > pos["best_price"]:
                    pos["best_price"] = high
                    cand_sl = _rt(high - trail_amt, tick)
                    if pos["sl_price"] is None or cand_sl > pos["sl_price"]:
                        pos["sl_price"] = cand_sl
                elif pos["side"] == "sell" and low < pos["best_price"]:
                    pos["best_price"] = low
                    cand_sl = _rt(low + trail_amt, tick)
                    if pos["sl_price"] is None or cand_sl < pos["sl_price"]:
                        pos["sl_price"] = cand_sl

            sl_hit = False
            tp_hit = False
            if pos["sl_price"] is not None:
                sl_hit = (low <= pos["sl_price"]) if pos["side"] == "buy" else (high >= pos["sl_price"])
            if pos["tp_price"] is not None:
                tp_hit = (high >= pos["tp_price"]) if pos["side"] == "buy" else (low <= pos["tp_price"])

            if sl_hit:
                reason = "Trail SL" if trail_sl_pct is not None else "Stop Loss"
                _close_trade(pos, pos["sl_price"], bar_time, reason)
                pos = None
            elif tp_hit:
                _close_trade(pos, pos["tp_price"], bar_time, "Take Profit")
                pos = None

        # 2. Evaluate signal at candle close (same as live bot).
        if sig in {"buy", "sell"}:
            allowed_entry = (
                side_mode == "both"
                or (side_mode == "long" and sig == "buy")
                or (side_mode == "short" and sig == "sell")
            )
            if pos is not None:
                opposite = (pos["side"] == "buy" and sig == "sell") or (pos["side"] == "sell" and sig == "buy")
                if opposite and (reverse_position or not allowed_entry):
                    _close_trade(pos, close, bar_time, "Reversal" if allowed_entry else "Signal Exit")
                    pos = _open_trade(sig, close, bar_time) if allowed_entry else None
            elif allowed_entry:
                pos = _open_trade(sig, close, bar_time)

    open_mtm = None
    if pos is not None:
        last_px = float(df.iloc[-1]["close"])
        direction = 1.0 if pos["side"] == "buy" else -1.0
        open_mtm = (last_px - pos["entry_price"]) * direction * size * contract_value

    return _summarize(strategy_name, len(df), trades, open_pos=pos, open_mtm=open_mtm)


def _summarize(strategy_name, candle_count, trades, open_pos=None, open_mtm=None):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] < 0]
    total = len(trades)
    win_rate = (len(wins) / total * 100.0) if total else 0.0
    net_pnl = sum(t["pnl"] for t in trades)
    gross_pnl = sum(t["gross_pnl"] for t in trades)
    total_fee = sum(t["fee"] for t in trades)
    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)

    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        equity += t["pnl"]
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

    best = max((t["pnl"] for t in trades), default=0.0)
    worst = min((t["pnl"] for t in trades), default=0.0)
    avg_win = (gross_profit / len(wins)) if wins else 0.0
    avg_loss = (-gross_loss / len(losses)) if losses else 0.0

    return {
        "strategy": strategy_name,
        "candles": candle_count,
        "trades": trades,
        "closed_trades": total,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "gross_pnl": gross_pnl,
        "total_fee": total_fee,
        "net_pnl": net_pnl,
        "profit_factor": profit_factor,
        "max_drawdown": max_dd,
        "best_trade": best,
        "worst_trade": worst,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "open_pos": open_pos,
        "open_mtm": open_mtm,
    }


def format_summary(symbol, timeframe, days, size, results, show_trades=False):
    lines = [f"📊 BACKTEST | {symbol} ({timeframe}) | Last {days}d | Lot Size: {size}", ""]
    for r in results:
        pf = "inf" if r["profit_factor"] == float("inf") else f"{r['profit_factor']:.2f}"
        lines.extend([
            f"⚙️ Strategy: {r['strategy']} ({r['candles']} candles)",
            f"🎯 Win Rate: {r['win_rate']:.1f}% ({r['wins']}W / {r['losses']}L of {r['closed_trades']} trades)",
            f"💰 Net PnL: {format_usd_inr(r['net_pnl'])} | Fees: {format_usd_inr(-r['total_fee'])} | PF: {pf}",
            f"📉 Max Drawdown: ${r['max_drawdown']:,.2f} | Best: {format_usd_inr(r['best_trade'])} | Worst: {format_usd_inr(r['worst_trade'])}",
        ])
        if r["open_pos"] is not None:
            side_lbl = "LONG" if r["open_pos"]["side"] == "buy" else "SHORT"
            lines.append(
                f"📌 Still Open: {side_lbl} @ {r['open_pos']['entry_price']} | Unrealized: {format_usd_inr(r['open_mtm'] or 0.0)}"
            )
        if show_trades and r["trades"]:
            lines.append("  Trades:")
            for idx, t in enumerate(r["trades"], start=1):
                ts_in = datetime.fromtimestamp(t["entry_time"]).strftime("%m-%d %H:%M")
                ts_out = datetime.fromtimestamp(t["exit_time"]).strftime("%m-%d %H:%M")
                side_lbl = "LONG" if t["side"] == "buy" else "SHORT"
                lines.append(
                    f"   {idx:2d}. {side_lbl:5s} {ts_in} -> {ts_out} | "
                    f"{t['entry_price']} -> {t['exit_price']} ({t['reason']}) | "
                    f"{format_usd_inr(t['pnl'])} ({t['pnl_pct']:+.2f}%)"
                )
        lines.append("")
    return "\n".join(lines).rstrip()


def main():
    parser = argparse.ArgumentParser(description="Backtest Delta Exchange trading strategies.")
    parser.add_argument("--symbol", default="BTCUSD", help="Symbol or comma-separated symbols (e.g. BTCUSD,ETHUSD)")
    parser.add_argument("--strategy", default="all", choices=["all", *STRATEGY_NAMES], help="Strategy name or 'all'")
    parser.add_argument("--timeframe", default="15m", choices=list(TF_SECONDS.keys()), help="Candle timeframe")
    parser.add_argument("--days", type=float, default=30, help="Lookback days to backtest")
    parser.add_argument("--size", type=int, default=10, help="Contract lot size")
    parser.add_argument("--side", default="both", choices=["both", "long", "short"], help="Allowed direction")
    parser.add_argument("--sl", type=float, default=None, help="Fixed stop-loss %% (e.g. 1.5)")
    parser.add_argument("--trail-sl", type=float, default=None, help="Trailing stop-loss %% (e.g. 1.5)")
    parser.add_argument("--tp", type=float, default=None, help="Take-profit %% (e.g. 3.0)")
    parser.add_argument("--fee-pct", type=float, default=0.05, help="Fee %% per side (default 0.05)")
    parser.add_argument("--trades", action="store_true", help="Print individual simulated trades")
    args = parser.parse_args()

    if args.sl is not None and args.trail_sl is not None:
        parser.error("Use either --sl or --trail-sl, not both.")

    strat_list = list(STRATEGY_NAMES) if args.strategy == "all" else [args.strategy]
    sl_pct = args.sl / 100.0 if args.sl is not None else None
    trail_sl_pct = args.trail_sl / 100.0 if args.trail_sl is not None else None
    tp_pct = args.tp / 100.0 if args.tp is not None else None
    fee_pct = args.fee_pct / 100.0

    for raw_sym in args.symbol.split(","):
        symbol = raw_sym.strip().upper()
        if not symbol:
            continue
        tick, cv = fetch_product_meta(symbol)
        df = fetch_historical_candles(symbol, args.timeframe, args.days)
        if df.empty:
            print(f"[{symbol}] No historical candles returned.")
            continue
        results = [
            run_backtest(
                df,
                strat,
                size=args.size,
                contract_value=cv,
                tick=tick,
                side_mode=args.side,
                sl_pct=sl_pct,
                trail_sl_pct=trail_sl_pct,
                tp_pct=tp_pct,
                fee_pct=fee_pct,
            )
            for strat in strat_list
        ]
        print(format_summary(symbol, args.timeframe, args.days, args.size, results, show_trades=args.trades))
        print()


if __name__ == "__main__":
    main()
