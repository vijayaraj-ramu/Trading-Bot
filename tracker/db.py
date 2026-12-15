"""SQLite trade persistence and day-wise / strategy P&L reporting."""

import sqlite3
from datetime import date, datetime

from . import config

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    strategy TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    side TEXT NOT NULL,
    size INTEGER NOT NULL,
    contract_value REAL NOT NULL DEFAULT 1.0,
    entry_price REAL NOT NULL,
    entry_order_id TEXT,
    opened_at TEXT NOT NULL,
    exit_price REAL,
    exit_order_id TEXT,
    close_reason TEXT,
    pnl REAL,
    pnl_pct REAL,
    status TEXT NOT NULL DEFAULT 'open',
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades (status);
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades (strategy, status);
"""

COIN_ALIASES = {
    "BTCUSD": "BTC",
    "BTCUSDT": "BTC",
    "ETHUSD": "ETH",
    "ETHUSDT": "ETH",
    "XAUTUSD": "Gold",
    "XAUTUSDT": "Gold",
}


def _connect():
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_local_dt(ts_str):
    if not ts_str:
        return None
    normalized = ts_str.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    return dt.astimezone()


def _coin_label(symbol):
    if symbol in COIN_ALIASES:
        return COIN_ALIASES[symbol]
    for suffix in ("USDT", "USD"):
        if symbol.endswith(suffix) and len(symbol) > len(suffix):
            return symbol[: -len(suffix)]
    return symbol


def init_db():
    """Create the trades table and indexes if they do not exist."""
    with _connect() as conn:
        conn.executescript(SCHEMA_SQL)


def get_open_trade(symbol):
    """Return the latest open trade dict for a symbol, or None."""
    init_db()
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT * FROM trades
            WHERE symbol = ? AND status = 'open'
            ORDER BY id DESC
            LIMIT 1
            """,
            (symbol,),
        ).fetchone()
    return dict(row) if row else None


def get_open_trades():
    """Return all currently open trade dicts ordered by oldest first."""
    init_db()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM trades
            WHERE status = 'open'
            ORDER BY id ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def _compute_pnl(side, size, contract_value, entry_price, exit_price):
    direction = 1.0 if side == "buy" else -1.0
    price_diff = (exit_price - entry_price) * direction
    pnl = price_diff * size * contract_value
    pnl_pct = (price_diff / entry_price) * 100.0 if entry_price else 0.0
    return pnl, pnl_pct


def record_open(
    symbol,
    strategy,
    timeframe,
    side,
    size,
    entry_price,
    contract_value=1.0,
    order_id=None,
):
    """Record a newly opened trade; close any stale open row for the symbol first."""
    init_db()
    now = _now_iso()
    order_id_str = str(order_id) if order_id is not None else None
    with _connect() as conn:
        conn.execute(
            """
            UPDATE trades
            SET status = 'closed', close_reason = 'superseded', closed_at = ?
            WHERE symbol = ? AND status = 'open'
            """,
            (now, symbol),
        )
        cur = conn.execute(
            """
            INSERT INTO trades (
                symbol, strategy, timeframe, side, size, contract_value,
                entry_price, entry_order_id, opened_at, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
            """,
            (
                symbol,
                strategy,
                timeframe,
                side,
                int(size),
                float(contract_value),
                float(entry_price),
                order_id_str,
                now,
            ),
        )
        return cur.lastrowid


def record_close(symbol, exit_price, close_reason="closed", order_id=None):
    """Close the latest open trade for symbol and compute realized P&L."""
    init_db()
    now = _now_iso()
    exit_val = float(exit_price)
    order_id_str = str(order_id) if order_id is not None else None

    with _connect() as conn:
        row = conn.execute(
            """
            SELECT * FROM trades
            WHERE symbol = ? AND status = 'open'
            ORDER BY id DESC
            LIMIT 1
            """,
            (symbol,),
        ).fetchone()
        if row is None:
            return None

        pnl, pnl_pct = _compute_pnl(
            row["side"],
            row["size"],
            row["contract_value"],
            row["entry_price"],
            exit_val,
        )
        conn.execute(
            """
            UPDATE trades
            SET exit_price = ?, exit_order_id = ?, close_reason = ?,
                pnl = ?, pnl_pct = ?, status = 'closed', closed_at = ?
            WHERE id = ?
            """,
            (exit_val, order_id_str, close_reason, pnl, pnl_pct, now, row["id"]),
        )
        updated = dict(row)
        updated.update(
            {
                "exit_price": exit_val,
                "exit_order_id": order_id_str,
                "close_reason": close_reason,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "status": "closed",
                "closed_at": now,
            }
        )
        return updated


def get_closed_trades(strategy=None):
    """Return all closed trades with valid realized P&L."""
    init_db()
    where_parts = ["status = 'closed'", "pnl IS NOT NULL"]
    params = []
    if strategy:
        where_parts.append("strategy = ?")
        params.append(strategy)

    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM trades
            WHERE {' AND '.join(where_parts)}
            ORDER BY id ASC
            """,
            tuple(params),
        ).fetchall()
    return [dict(row) for row in rows]


def count_opened_on(target_date, strategy=None):
    """Return number of trades opened on target_date in local time."""
    init_db()
    where_clause = "WHERE strategy = ?" if strategy else ""
    params = (strategy,) if strategy else ()

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT opened_at FROM trades {where_clause}",
            params,
        ).fetchall()

    count = 0
    for row in rows:
        opened_dt = _parse_local_dt(row["opened_at"])
        if opened_dt is not None and opened_dt.date() == target_date:
            count += 1
    return count


def get_strategy_summary(strategy=None):
    """Return closed-trade counts, wins/losses, win rate, and net P&L by strategy."""
    init_db()
    where_clause = "WHERE strategy = ?" if strategy else ""
    params = (strategy,) if strategy else ()

    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT
                strategy,
                SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_trades,
                SUM(CASE WHEN status = 'closed' AND pnl IS NOT NULL THEN 1 ELSE 0 END) AS closed_trades,
                SUM(CASE WHEN status = 'closed' AND pnl > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN status = 'closed' AND pnl < 0 THEN 1 ELSE 0 END) AS losses,
                SUM(CASE WHEN status = 'closed' AND pnl = 0 THEN 1 ELSE 0 END) AS breakeven,
                COALESCE(SUM(CASE WHEN status = 'closed' THEN pnl ELSE 0 END), 0.0) AS total_pnl
            FROM trades
            {where_clause}
            GROUP BY strategy
            ORDER BY total_pnl DESC, strategy ASC
            """,
            params,
        ).fetchall()

    results = []
    for row in rows:
        closed = row["closed_trades"] or 0
        wins = row["wins"] or 0
        losses = row["losses"] or 0
        breakeven = row["breakeven"] or 0
        total_pnl = float(row["total_pnl"] or 0.0)
        win_rate = (wins / closed * 100.0) if closed else 0.0
        results.append(
            {
                "strategy": row["strategy"],
                "open_trades": row["open_trades"] or 0,
                "closed_trades": closed,
                "wins": wins,
                "losses": losses,
                "breakeven": breakeven,
                "win_rate": win_rate,
                "total_pnl": total_pnl,
            }
        )
    return results


def get_symbol_summary(strategy=None):
    """Return trade counts and P&L grouped by strategy and symbol."""
    init_db()
    where_clause = "WHERE strategy = ?" if strategy else ""
    params = (strategy,) if strategy else ()

    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT
                strategy,
                symbol,
                SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_trades,
                SUM(CASE WHEN status = 'closed' AND pnl IS NOT NULL THEN 1 ELSE 0 END) AS closed_trades,
                SUM(CASE WHEN status = 'closed' AND pnl > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN status = 'closed' AND pnl < 0 THEN 1 ELSE 0 END) AS losses,
                COALESCE(SUM(CASE WHEN status = 'closed' THEN pnl ELSE 0 END), 0.0) AS total_pnl
            FROM trades
            {where_clause}
            GROUP BY strategy, symbol
            ORDER BY strategy ASC, total_pnl DESC, symbol ASC
            """,
            params,
        ).fetchall()

    return [
        {
            "strategy": row["strategy"],
            "symbol": row["symbol"],
            "open_trades": row["open_trades"] or 0,
            "closed_trades": row["closed_trades"] or 0,
            "wins": row["wins"] or 0,
            "losses": row["losses"] or 0,
            "total_pnl": float(row["total_pnl"] or 0.0),
        }
        for row in rows
    ]


def format_pnl(value):
    return f"{value:+.4f}" if 0 < abs(value) < 0.01 else f"{value:+,.2f}"


def format_usd_inr(usd_value):
    sign = "+" if usd_value >= 0 else "-"
    abs_usd = abs(usd_value)
    usd_str = f"{sign}${abs_usd:,.4f}" if 0 < abs_usd < 0.01 else f"{sign}${abs_usd:,.2f}"
    inr_val = round(abs_usd * config.USD_INR_RATE)
    inr_str = f"{sign}₹{inr_val:,}"
    return f"{usd_str} ({inr_str})"


def _pnl_dot(value):
    if value > 0:
        return "🟢"
    if value < 0:
        return "🔴"
    return "⚪"


def _trade_label(trade):
    side = "LONG" if trade["side"] == "buy" else "SHORT"
    return f"{_coin_label(trade['symbol'])} {side} ({trade['strategy']})"


def format_daily_report(report_date=None, strategy=None, open_prices=None):
    """Format a day-wise P&L report with monthly totals, strategy/coin breakdown, and open trades."""
    if report_date is None:
        target_date = datetime.now().astimezone().date()
    elif isinstance(report_date, str):
        target_date = date.fromisoformat(report_date)
    else:
        target_date = report_date

    target_month = (target_date.year, target_date.month)
    closed_trades = get_closed_trades(strategy=strategy)

    day_trades = []
    month_trades = []
    all_trades = []
    for trade in closed_trades:
        closed_dt = _parse_local_dt(trade.get("closed_at"))
        if closed_dt is None:
            continue
        trade_date = closed_dt.date()
        if trade_date <= target_date:
            all_trades.append(trade)
        if (trade_date.year, trade_date.month) == target_month and trade_date <= target_date:
            month_trades.append(trade)
        if trade_date == target_date:
            day_trades.append(trade)

    opened_today = count_opened_on(target_date, strategy=strategy)

    date_label = target_date.strftime("%-d %b")
    lines = [f"📊 Your {config.REPORT_NAME} P&L · {date_label}", ""]

    day_pnl = sum(t["pnl"] for t in day_trades)
    day_wins = sum(1 for t in day_trades if t["pnl"] > 0)
    day_losses = sum(1 for t in day_trades if t["pnl"] < 0)
    day_even = sum(1 for t in day_trades if t["pnl"] == 0)

    lines.append(f"{_pnl_dot(day_pnl)} P&L: {format_usd_inr(day_pnl)}")
    lines.append(f"Trades opened: {opened_today}")
    closed_summary = f"Trades closed: {len(day_trades)} · {day_wins} won · {day_losses} lost"
    if day_even:
        closed_summary += f" · {day_even} even"
    lines.append(closed_summary)

    if day_trades:
        best = max(day_trades, key=lambda t: t["pnl"])
        worst = min(day_trades, key=lambda t: t["pnl"])
        lines.append(f"Best: {_trade_label(best)} {format_usd_inr(best['pnl'])}")
        lines.append(f"Worst: {_trade_label(worst)} {format_usd_inr(worst['pnl'])}")

        by_coin = {}
        by_strategy = {}
        for t in day_trades:
            coin = _coin_label(t["symbol"])
            coin_entry = by_coin.setdefault(coin, {"pnl": 0.0, "count": 0})
            coin_entry["pnl"] += t["pnl"]
            coin_entry["count"] += 1
            strat = t["strategy"]
            entry = by_strategy.setdefault(strat, {"pnl": 0.0, "count": 0, "wins": 0, "losses": 0})
            entry["pnl"] += t["pnl"]
            entry["count"] += 1
            if t["pnl"] > 0:
                entry["wins"] += 1
            elif t["pnl"] < 0:
                entry["losses"] += 1

        coin_parts = [
            f"{coin} ({info['count']}) {format_usd_inr(info['pnl'])}"
            for coin, info in by_coin.items()
        ]
        lines.append("By coin: " + " · ".join(coin_parts))

        strat_parts = [
            f"{name} ({info['count']}) {format_usd_inr(info['pnl'])} ({info['wins']}W/{info['losses']}L)"
            for name, info in by_strategy.items()
        ]
        lines.append("By strategy: " + " · ".join(strat_parts))

    month_pnl = sum(t["pnl"] for t in month_trades)
    all_pnl = sum(t["pnl"] for t in all_trades)
    lines.append("")
    lines.append(f"This month: {format_usd_inr(month_pnl)} over {len(month_trades)} trades")
    lines.append(f"All time: {format_usd_inr(all_pnl)} over {len(all_trades)} trades")

    open_trades = get_open_trades()
    if strategy:
        open_trades = [t for t in open_trades if t["strategy"] == strategy]

    lines.append("")
    if not open_trades:
        lines.append("Open trades: None")
    else:
        lines.append(f"Open trades ({len(open_trades)}):")
        total_unrealized = 0.0
        has_any_price = False
        for t in open_trades:
            side = "LONG" if t["side"] == "buy" else "SHORT"
            item = f"• {t['symbol']} {side} {t['size']} ({t['strategy']}) @ {t['entry_price']}"
            if open_prices and t["symbol"] in open_prices and open_prices[t["symbol"]] is not None:
                mark_px = float(open_prices[t["symbol"]])
                u_pnl, u_pct = _compute_pnl(
                    t["side"], t["size"], t["contract_value"], t["entry_price"], mark_px
                )
                total_unrealized += u_pnl
                has_any_price = True
                item += f" · Now {mark_px} · {format_usd_inr(u_pnl)} ({u_pct:+.2f}%)"
            lines.append(item)
        if has_any_price and len(open_trades) > 1:
            lines.append(f"Open unrealized total: {format_usd_inr(total_unrealized)}")

    return "\n".join(lines)


def format_report(strategy=None, title="STRATEGY P&L REPORT"):
    """Format an all-time summary report of trade counts and P&L per strategy and symbol."""
    summaries = get_strategy_summary(strategy)
    if not summaries:
        return f"{title}\nNo trades recorded yet."

    lines = [title]
    total_closed = 0
    total_wins = 0
    total_losses = 0
    grand_pnl = 0.0

    for item in summaries:
        total_closed += item["closed_trades"]
        total_wins += item["wins"]
        total_losses += item["losses"]
        grand_pnl += item["total_pnl"]
        lines.append(
            f"- {item['strategy']}: "
            f"Trades={item['closed_trades']} (Open={item['open_trades']}) | "
            f"W={item['wins']} / L={item['losses']} ({item['win_rate']:.1f}%) | "
            f"PnL={format_usd_inr(item['total_pnl'])}"
        )

    sym_rows = get_symbol_summary(strategy)
    if sym_rows:
        lines.append("")
        lines.append("By Symbol:")
        for row in sym_rows:
            lines.append(
                f"  {row['strategy']} | {row['symbol']}: "
                f"Trades={row['closed_trades']} (W={row['wins']}/L={row['losses']}) | "
                f"PnL={format_usd_inr(row['total_pnl'])}"
            )

    if len(summaries) > 1:
        overall_wr = (total_wins / total_closed * 100.0) if total_closed else 0.0
        lines.append("")
        lines.append(
            f"Total: Trades={total_closed} | W={total_wins} / L={total_losses} "
            f"({overall_wr:.1f}%) | Net PnL={format_usd_inr(grand_pnl)}"
        )

    return "\n".join(lines)
