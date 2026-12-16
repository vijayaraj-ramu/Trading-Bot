"""SQLite multi-user, subscription, and trade P&L persistence."""

import sqlite3
import threading
from datetime import date, datetime

from . import config, crypto

_DB_LOCK = threading.RLock()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id TEXT NOT NULL UNIQUE,
    telegram_username TEXT,
    first_name TEXT,
    api_key TEXT,
    api_secret_enc TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    strategy TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    size INTEGER NOT NULL,
    sl_pct REAL,
    tp_pct REAL,
    trail_sl_pct REAL,
    side_mode TEXT NOT NULL DEFAULT 'both',
    tick REAL,
    is_active INTEGER NOT NULL DEFAULT 1,
    last_position_size INTEGER,
    last_error TEXT,
    last_error_at REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, symbol)
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 0,
    symbol TEXT NOT NULL,
    strategy TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    side TEXT NOT NULL,
    size INTEGER NOT NULL,
    contract_value REAL NOT NULL DEFAULT 1.0,
    entry_price REAL NOT NULL,
    entry_order_id TEXT,
    entry_fee REAL NOT NULL DEFAULT 0.0,
    opened_at TEXT NOT NULL,
    exit_price REAL,
    exit_order_id TEXT,
    close_reason TEXT,
    fee REAL NOT NULL DEFAULT 0.0,
    pnl REAL,
    pnl_pct REAL,
    status TEXT NOT NULL DEFAULT 'open',
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS bot_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_status ON trades (status);
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades (strategy, status);
CREATE INDEX IF NOT EXISTS idx_subs_active ON subscriptions (is_active, symbol, timeframe);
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
    conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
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
    """Create tables/indexes and migrate existing trades schema if needed."""
    with _DB_LOCK, _connect() as conn:
        conn.executescript(SCHEMA_SQL)
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(trades)").fetchall()
        }
        if "user_id" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
        if "entry_fee" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN entry_fee REAL NOT NULL DEFAULT 0.0")
        if "fee" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN fee REAL NOT NULL DEFAULT 0.0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_user ON trades (user_id, status)")
        sub_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(subscriptions)").fetchall()
        }
        if "trail_sl_pct" not in sub_cols:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN trail_sl_pct REAL")
        if "side_mode" not in sub_cols:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN side_mode TEXT NOT NULL DEFAULT 'both'")
        user_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "is_admin" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")


def get_meta(key):
    init_db()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute("SELECT value FROM bot_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(key, value):
    init_db()
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO bot_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )


def ensure_user(chat_id, username=None, first_name=None):
    """Register or update a Telegram user and return their row dict."""
    init_db()
    chat_key = str(chat_id)
    now = _now_iso()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_chat_id = ?",
            (chat_key,),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO users (
                    telegram_chat_id, telegram_username, first_name, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, 1, ?, ?)
                """,
                (chat_key, username, first_name, now, now),
            )
        else:
            conn.execute(
                """
                UPDATE users
                SET telegram_username = COALESCE(?, telegram_username),
                    first_name = COALESCE(?, first_name),
                    updated_at = ?
                WHERE telegram_chat_id = ?
                """,
                (username, first_name, now, chat_key),
            )
        updated = conn.execute(
            "SELECT * FROM users WHERE telegram_chat_id = ?",
            (chat_key,),
        ).fetchone()
    return dict(updated)


def get_user_by_chat_id(chat_id):
    init_db()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_chat_id = ?",
            (str(chat_id),),
        ).fetchone()
    return dict(row) if row else None


def list_users():
    init_db()
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    return [dict(row) for row in rows]


def set_user_credentials(chat_id, api_key, api_secret):
    """Encrypt and store Delta API credentials for a Telegram user."""
    user = ensure_user(chat_id)
    enc_secret = crypto.encrypt_secret(api_secret)
    now = _now_iso()
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE users
            SET api_key = ?, api_secret_enc = ?, is_active = 1, updated_at = ?
            WHERE id = ?
            """,
            (api_key, enc_secret, now, user["id"]),
        )
    return get_user_by_chat_id(chat_id)


def clear_user_credentials(chat_id):
    """Remove stored Delta API credentials and pause trading for the user."""
    user = get_user_by_chat_id(chat_id)
    if not user:
        return None
    now = _now_iso()
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE users
            SET api_key = NULL, api_secret_enc = NULL, is_active = 0, updated_at = ?
            WHERE id = ?
            """,
            (now, user["id"]),
        )
    return get_user_by_chat_id(chat_id)


def set_user_active(chat_id, active):
    user = ensure_user(chat_id)
    now = _now_iso()
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            "UPDATE users SET is_active = ?, updated_at = ? WHERE id = ?",
            (1 if active else 0, now, user["id"]),
        )
    return get_user_by_chat_id(chat_id)


def set_user_admin(chat_id, is_admin=True):
    user = ensure_user(chat_id)
    now = _now_iso()
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            "UPDATE users SET is_admin = ?, updated_at = ? WHERE id = ?",
            (1 if is_admin else 0, now, user["id"]),
        )
    return get_user_by_chat_id(chat_id)


def find_user(identifier):
    """Find user by numeric id, telegram_chat_id, or @username."""
    init_db()
    text = str(identifier).strip()
    clean_username = text.lstrip("@").lower()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_chat_id = ?",
            (text,),
        ).fetchone()
        if row is None and text.isdigit():
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (int(text),),
            ).fetchone()
        if row is None and clean_username:
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(telegram_username) = ?",
                (clean_username,),
            ).fetchone()
    return dict(row) if row else None


def list_users_with_stats(status_filter="all"):
    """Return users with subscription counts and trade P&L stats."""
    init_db()
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT
                u.*,
                (SELECT COUNT(*) FROM subscriptions s WHERE s.user_id = u.id AND s.is_active = 1) AS sub_count,
                (SELECT COUNT(*) FROM trades t WHERE t.user_id = u.id AND t.status = 'open') AS open_trades,
                (SELECT COUNT(*) FROM trades t WHERE t.user_id = u.id AND t.status = 'closed' AND t.pnl IS NOT NULL) AS closed_trades,
                (SELECT COUNT(*) FROM trades t WHERE t.user_id = u.id AND t.status = 'closed' AND t.pnl > 0) AS wins,
                (SELECT COUNT(*) FROM trades t WHERE t.user_id = u.id AND t.status = 'closed' AND t.pnl < 0) AS losses,
                COALESCE((SELECT SUM(t.pnl) FROM trades t WHERE t.user_id = u.id AND t.status = 'closed'), 0.0) AS total_pnl
            FROM users u
            ORDER BY u.id ASC
            """
        ).fetchall()

    results = []
    for row in rows:
        item = dict(row)
        has_key = bool(item.get("api_key") and item.get("api_secret_enc"))
        is_actively_trading = bool(item.get("is_active")) and has_key
        item["has_api_key"] = has_key
        item["is_actively_trading"] = is_actively_trading
        if status_filter == "active" and not is_actively_trading:
            continue
        if status_filter == "inactive" and is_actively_trading:
            continue
        results.append(item)
    return results


def upsert_subscription(
    user_id,
    symbol,
    strategy,
    timeframe,
    size,
    sl_pct=None,
    tp_pct=None,
    tick=None,
    side_mode="both",
    trail_sl_pct=None,
):
    """Create or update a user's strategy configuration for a symbol."""
    init_db()
    now = _now_iso()
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO subscriptions (
                user_id, symbol, strategy, timeframe, size, sl_pct, tp_pct,
                trail_sl_pct, side_mode, tick, is_active, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(user_id, symbol) DO UPDATE SET
                strategy = excluded.strategy,
                timeframe = excluded.timeframe,
                size = excluded.size,
                sl_pct = excluded.sl_pct,
                tp_pct = excluded.tp_pct,
                trail_sl_pct = excluded.trail_sl_pct,
                side_mode = excluded.side_mode,
                tick = COALESCE(excluded.tick, subscriptions.tick),
                is_active = 1,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                symbol,
                strategy,
                timeframe,
                int(size),
                sl_pct,
                tp_pct,
                trail_sl_pct,
                side_mode,
                tick,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE user_id = ? AND symbol = ?",
            (user_id, symbol),
        ).fetchone()
    return dict(row)


def remove_subscription(user_id, symbol):
    init_db()
    with _DB_LOCK, _connect() as conn:
        cur = conn.execute(
            "DELETE FROM subscriptions WHERE user_id = ? AND symbol = ?",
            (user_id, symbol),
        )
    return cur.rowcount > 0


def get_user_subscriptions(user_id, active_only=False):
    init_db()
    where = "WHERE user_id = ? AND is_active = 1" if active_only else "WHERE user_id = ?"
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM subscriptions {where} ORDER BY symbol ASC",
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_active_subscriptions():
    """Return all active subscriptions joined with user credentials and chat ID."""
    init_db()
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT
                s.*,
                u.telegram_chat_id,
                u.api_key,
                u.api_secret_enc
            FROM subscriptions s
            JOIN users u ON u.id = s.user_id
            WHERE s.is_active = 1
              AND u.is_active = 1
              AND u.api_key IS NOT NULL
              AND u.api_key != ''
              AND u.api_secret_enc IS NOT NULL
              AND u.api_secret_enc != ''
            ORDER BY s.symbol ASC, s.timeframe ASC, u.id ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_subscription_by_id(sub_id):
    """Return a single subscription joined with user credentials and active flags."""
    init_db()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute(
            """
            SELECT
                s.*,
                u.telegram_chat_id,
                u.api_key,
                u.api_secret_enc,
                u.is_active AS user_is_active
            FROM subscriptions s
            JOIN users u ON u.id = s.user_id
            WHERE s.id = ?
            """,
            (sub_id,),
        ).fetchone()
    return dict(row) if row else None


def get_open_subscriptions():
    """Return active subscriptions that currently track a non-zero open position."""
    init_db()
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            """
            SELECT
                s.*,
                u.telegram_chat_id,
                u.api_key,
                u.api_secret_enc
            FROM subscriptions s
            JOIN users u ON u.id = s.user_id
            WHERE s.is_active = 1
              AND u.is_active = 1
              AND s.last_position_size IS NOT NULL
              AND s.last_position_size != 0
              AND u.api_key IS NOT NULL
              AND u.api_key != ''
              AND u.api_secret_enc IS NOT NULL
              AND u.api_secret_enc != ''
            ORDER BY s.symbol ASC, u.id ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


_UNSET = object()


def update_subscription_state(
    sub_id,
    last_position_size=_UNSET,
    last_error=_UNSET,
    last_error_at=_UNSET,
):
    """Persist runtime position/error state for a subscription."""
    updates = []
    params = []
    if last_position_size is not _UNSET:
        updates.append("last_position_size = ?")
        params.append(last_position_size)
    if last_error is not _UNSET:
        updates.append("last_error = ?")
        params.append(last_error)
    if last_error_at is not _UNSET:
        updates.append("last_error_at = ?")
        params.append(float(last_error_at))
    if not updates:
        return
    params.append(sub_id)
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            f"UPDATE subscriptions SET {', '.join(updates)} WHERE id = ?",
            tuple(params),
        )


def get_open_trade(symbol, user_id=None):
    """Return the latest open trade dict for a symbol (and optional user_id), or None."""
    init_db()
    where = ["symbol = ?", "status = 'open'"]
    params = [symbol]
    if user_id is not None:
        where.append("user_id = ?")
        params.append(user_id)
    with _DB_LOCK, _connect() as conn:
        row = conn.execute(
            f"""
            SELECT * FROM trades
            WHERE {' AND '.join(where)}
            ORDER BY id DESC
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()
    return dict(row) if row else None


def get_open_trades(user_id=None):
    """Return currently open trade dicts ordered by oldest first."""
    init_db()
    where = ["status = 'open'"]
    params = []
    if user_id is not None:
        where.append("user_id = ?")
        params.append(user_id)
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM trades
            WHERE {' AND '.join(where)}
            ORDER BY id ASC
            """,
            tuple(params),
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
    user_id=0,
    entry_fee=0.0,
):
    """Record a newly opened trade; close any stale open row for the user+symbol first."""
    init_db()
    now = _now_iso()
    order_id_str = str(order_id) if order_id is not None else None
    entry_fee_val = float(entry_fee or 0.0)
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE trades
            SET status = 'closed', close_reason = 'superseded', closed_at = ?
            WHERE user_id = ? AND symbol = ? AND status = 'open'
            """,
            (now, user_id, symbol),
        )
        cur = conn.execute(
            """
            INSERT INTO trades (
                user_id, symbol, strategy, timeframe, side, size, contract_value,
                entry_price, entry_order_id, entry_fee, opened_at, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
            """,
            (
                user_id,
                symbol,
                strategy,
                timeframe,
                side,
                int(size),
                float(contract_value),
                float(entry_price),
                order_id_str,
                entry_fee_val,
                now,
            ),
        )
        return cur.lastrowid


def record_close(
    symbol,
    exit_price,
    close_reason="closed",
    order_id=None,
    user_id=None,
    exit_fee=0.0,
    entry_fee=None,
):
    """Close the latest open trade for symbol (and user_id) and compute fee-adjusted P&L."""
    init_db()
    now = _now_iso()
    exit_val = float(exit_price)
    order_id_str = str(order_id) if order_id is not None else None

    where = ["symbol = ?", "status = 'open'"]
    params = [symbol]
    if user_id is not None:
        where.append("user_id = ?")
        params.append(user_id)

    with _DB_LOCK, _connect() as conn:
        row = conn.execute(
            f"""
            SELECT * FROM trades
            WHERE {' AND '.join(where)}
            ORDER BY id DESC
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()
        if row is None:
            return None

        gross_pnl, _ = _compute_pnl(
            row["side"],
            row["size"],
            row["contract_value"],
            row["entry_price"],
            exit_val,
        )
        eff_entry_fee = float(entry_fee) if entry_fee is not None else float(row["entry_fee"] or 0.0)
        total_fee = eff_entry_fee + float(exit_fee or 0.0)
        pnl = gross_pnl - total_fee
        notional = float(row["entry_price"]) * float(row["size"]) * float(row["contract_value"])
        pnl_pct = (pnl / notional) * 100.0 if notional else 0.0
        conn.execute(
            """
            UPDATE trades
            SET exit_price = ?, exit_order_id = ?, close_reason = ?,
                entry_fee = ?, fee = ?, pnl = ?, pnl_pct = ?, status = 'closed', closed_at = ?
            WHERE id = ?
            """,
            (exit_val, order_id_str, close_reason, eff_entry_fee, total_fee, pnl, pnl_pct, now, row["id"]),
        )
        updated = dict(row)
        updated.update(
            {
                "exit_price": exit_val,
                "exit_order_id": order_id_str,
                "close_reason": close_reason,
                "entry_fee": eff_entry_fee,
                "fee": total_fee,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "status": "closed",
                "closed_at": now,
            }
        )
        return updated


def get_closed_trades(strategy=None, user_id=None):
    """Return all closed trades with valid realized P&L."""
    init_db()
    where_parts = ["status = 'closed'", "pnl IS NOT NULL"]
    params = []
    if strategy:
        where_parts.append("strategy = ?")
        params.append(strategy)
    if user_id is not None:
        where_parts.append("user_id = ?")
        params.append(user_id)

    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM trades
            WHERE {' AND '.join(where_parts)}
            ORDER BY id ASC
            """,
            tuple(params),
        ).fetchall()
    return [dict(row) for row in rows]


def count_opened_on(target_date, strategy=None, user_id=None):
    """Return number of trades opened on target_date in local time."""
    init_db()
    where_parts = []
    params = []
    if strategy:
        where_parts.append("strategy = ?")
        params.append(strategy)
    if user_id is not None:
        where_parts.append("user_id = ?")
        params.append(user_id)
    where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            f"SELECT opened_at FROM trades {where_clause}",
            tuple(params),
        ).fetchall()

    count = 0
    for row in rows:
        opened_dt = _parse_local_dt(row["opened_at"])
        if opened_dt is not None and opened_dt.date() == target_date:
            count += 1
    return count


def get_strategy_summary(strategy=None, user_id=None):
    """Return closed-trade counts, wins/losses, win rate, and net P&L by strategy."""
    init_db()
    where_parts = []
    params = []
    if strategy:
        where_parts.append("strategy = ?")
        params.append(strategy)
    if user_id is not None:
        where_parts.append("user_id = ?")
        params.append(user_id)
    where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    with _DB_LOCK, _connect() as conn:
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
            tuple(params),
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


def get_symbol_summary(strategy=None, user_id=None):
    """Return trade counts and P&L grouped by strategy and symbol."""
    init_db()
    where_parts = []
    params = []
    if strategy:
        where_parts.append("strategy = ?")
        params.append(strategy)
    if user_id is not None:
        where_parts.append("user_id = ?")
        params.append(user_id)
    where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    with _DB_LOCK, _connect() as conn:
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
            tuple(params),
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


def format_daily_report(report_date=None, strategy=None, open_prices=None, user_id=None):
    """Format a day-wise P&L report with monthly/all-time totals, counts, and open trades."""
    if report_date is None:
        target_date = datetime.now().astimezone().date()
    elif isinstance(report_date, str):
        target_date = date.fromisoformat(report_date)
    else:
        target_date = report_date

    target_month = (target_date.year, target_date.month)
    closed_trades = get_closed_trades(strategy=strategy, user_id=user_id)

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

    opened_today = count_opened_on(target_date, strategy=strategy, user_id=user_id)

    date_label = target_date.strftime("%-d %b")
    lines = [f"📊 Your {config.REPORT_NAME} P&L · {date_label}", ""]

    day_pnl = sum(t["pnl"] for t in day_trades)
    day_wins = sum(1 for t in day_trades if t["pnl"] > 0)
    day_losses = sum(1 for t in day_trades if t["pnl"] < 0)
    day_even = sum(1 for t in day_trades if t["pnl"] == 0)

    lines.append(f"{_pnl_dot(day_pnl)} P&L: {format_usd_inr(day_pnl)}")
    lines.append(f"🟢 Trades opened: {opened_today}")
    closed_summary = f"📦 Trades closed: {len(day_trades)} · {day_wins} won · {day_losses} lost"
    if day_even:
        closed_summary += f" · {day_even} even"
    lines.append(closed_summary)

    if day_trades:
        best = max(day_trades, key=lambda t: t["pnl"])
        worst = min(day_trades, key=lambda t: t["pnl"])
        lines.append(f"🏆 Best: {_trade_label(best)} {format_usd_inr(best['pnl'])}")
        lines.append(f"📉 Worst: {_trade_label(worst)} {format_usd_inr(worst['pnl'])}")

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
        lines.append("🪙 By coin: " + " · ".join(coin_parts))

        strat_parts = [
            f"{name} ({info['count']}) {format_usd_inr(info['pnl'])} ({info['wins']}W/{info['losses']}L)"
            for name, info in by_strategy.items()
        ]
        lines.append("⚙️ By strategy: " + " · ".join(strat_parts))

    month_pnl = sum(t["pnl"] for t in month_trades)
    all_pnl = sum(t["pnl"] for t in all_trades)
    lines.append("")
    lines.append(f"📅 This month: {format_usd_inr(month_pnl)} over {len(month_trades)} trades")
    lines.append(f"💰 All time: {format_usd_inr(all_pnl)} over {len(all_trades)} trades")

    open_trades = get_open_trades(user_id=user_id)
    if strategy:
        open_trades = [t for t in open_trades if t["strategy"] == strategy]

    lines.append("")
    if not open_trades:
        lines.append("⚪ Open trades: None")
    else:
        lines.append(f"📌 Open trades ({len(open_trades)}):")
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


def format_report(strategy=None, title="📈 STRATEGY P&L REPORT", user_id=None):
    """Format an all-time summary report of trade counts and P&L per strategy and symbol."""
    summaries = get_strategy_summary(strategy=strategy, user_id=user_id)
    if not summaries:
        return f"{title}\n⚪ No trades recorded yet."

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

    sym_rows = get_symbol_summary(strategy=strategy, user_id=user_id)
    if sym_rows:
        lines.append("")
        lines.append("🪙 By Symbol:")
        for row in sym_rows:
            lines.append(
                f"  • {row['strategy']} | {row['symbol']}: "
                f"Trades={row['closed_trades']} (W={row['wins']}/L={row['losses']}) | "
                f"PnL={format_usd_inr(row['total_pnl'])}"
            )

    if len(summaries) > 1:
        overall_wr = (total_wins / total_closed * 100.0) if total_closed else 0.0
        lines.append("")
        lines.append(
            f"💰 Total: Trades={total_closed} | W={total_wins} / L={total_losses} "
            f"({overall_wr:.1f}%) | Net PnL={format_usd_inr(grand_pnl)}"
        )

    return "\n".join(lines)


def format_users_list(status_filter="all"):
    """Format an admin summary list of all, active, or inactive users."""
    users = list_users_with_stats(status_filter=status_filter)
    titles = {
        "all": f"👥 All Users ({len(users)})",
        "active": f"🟢 Active Users ({len(users)})",
        "inactive": f"⏸️ Inactive Users ({len(users)})",
    }
    header = titles.get(status_filter, titles["all"])
    if not users:
        return f"{header}\n⚪ No users found."

    lines = [header, ""]
    for u in users:
        if u["is_actively_trading"]:
            badge = "🟢 Active"
        elif u["is_active"] and not u["has_api_key"]:
            badge = "🟡 No Key"
        else:
            badge = "⏸️ Paused"
        admin_tag = " 👑 ADMIN" if u.get("is_admin") else ""
        handle = f"@{u['telegram_username']}" if u.get("telegram_username") else (u.get("first_name") or "User")
        key_mask = crypto.mask_key(u.get("api_key"))
        lines.append(f"• #{u['id']} {handle} ({u['telegram_chat_id']}){admin_tag} | {badge}")
        lines.append(
            f"  🔑 {key_mask} | ⚙️ Subs: {u['sub_count']} | 📌 Open: {u['open_trades']} | "
            f"📦 Closed: {u['closed_trades']} ({u['wins']}W/{u['losses']}L) | "
            f"💰 {format_usd_inr(u['total_pnl'])}"
        )
    return "\n".join(lines)


def _matches_coin(symbol, coin_filter):
    if not coin_filter:
        return True
    target = coin_filter.strip().upper()
    return symbol.upper() == target or _coin_label(symbol).upper() == target


def format_admin_report(user_identifier=None, strategy=None, coin=None, open_prices=None):
    """Format a detailed admin report across all users, or filtered by user, strategy, or coin."""
    init_db()
    if user_identifier is not None:
        u = find_user(user_identifier)
        if not u:
            return f"❌ User not found: {user_identifier}"
        handle = f"@{u['telegram_username']}" if u.get("telegram_username") else (u.get("first_name") or "User")
        badge = "🟢 Active" if (u["is_active"] and u.get("api_key")) else ("🟡 No Key" if u["is_active"] else "⏸️ Paused")
        admin_tag = " 👑 ADMIN" if u.get("is_admin") else ""
        subs = get_user_subscriptions(u["id"])
        lines = [
            f"👤 Admin User Report: #{u['id']} {handle} ({u['telegram_chat_id']}){admin_tag}",
            f"Status: {badge} | 🔑 {crypto.mask_key(u.get('api_key'))} | ⚙️ Subscriptions: {len(subs)}",
            "",
            format_daily_report(open_prices=open_prices, user_id=u["id"]),
            "",
            format_report(title="📈 USER ALL-TIME SUMMARY", user_id=u["id"]),
        ]
        return "\n".join(lines)

    closed = [
        t for t in get_closed_trades(strategy=strategy)
        if _matches_coin(t["symbol"], coin)
    ]
    opened = [
        t for t in get_open_trades()
        if (not strategy or t["strategy"] == strategy) and _matches_coin(t["symbol"], coin)
    ]

    scope = "All Users"
    if strategy and coin:
        scope = f"Strategy: {strategy} | Coin: {coin.upper()}"
    elif strategy:
        scope = f"Strategy: {strategy}"
    elif coin:
        scope = f"Coin: {coin.upper()}"

    all_users = list_users_with_stats("all")
    active_count = sum(1 for u in all_users if u["is_actively_trading"])
    inactive_count = len(all_users) - active_count
    user_lookup = {u["id"]: u for u in all_users}

    total_closed = len(closed)
    wins = sum(1 for t in closed if t["pnl"] > 0)
    losses = sum(1 for t in closed if t["pnl"] < 0)
    win_rate = (wins / total_closed * 100.0) if total_closed else 0.0
    total_pnl = sum(t["pnl"] for t in closed)

    lines = [
        f"👑 ADMIN DETAILED REPORT ({scope})",
        f"👥 Users: {len(all_users)} total (🟢 {active_count} active · ⏸️ {inactive_count} inactive)",
        f"📦 Closed Trades: {total_closed} · {wins} won · {losses} lost ({win_rate:.1f}%) | 📌 Open: {len(opened)}",
        f"{_pnl_dot(total_pnl)} Net PnL: {format_usd_inr(total_pnl)}",
    ]

    if not closed and not opened:
        lines.append("\n⚪ No matching trades recorded yet.")
        return "\n".join(lines)

    by_strategy = {}
    by_coin = {}
    by_user = {}

    for t in closed:
        s_entry = by_strategy.setdefault(t["strategy"], {"closed": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        s_entry["closed"] += 1
        s_entry["pnl"] += t["pnl"]
        if t["pnl"] > 0:
            s_entry["wins"] += 1
        elif t["pnl"] < 0:
            s_entry["losses"] += 1

        c_key = _coin_label(t["symbol"])
        c_entry = by_coin.setdefault(c_key, {"closed": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        c_entry["closed"] += 1
        c_entry["pnl"] += t["pnl"]
        if t["pnl"] > 0:
            c_entry["wins"] += 1
        elif t["pnl"] < 0:
            c_entry["losses"] += 1

        u_entry = by_user.setdefault(t["user_id"], {"closed": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        u_entry["closed"] += 1
        u_entry["pnl"] += t["pnl"]
        if t["pnl"] > 0:
            u_entry["wins"] += 1
        elif t["pnl"] < 0:
            u_entry["losses"] += 1

    for t in opened:
        by_strategy.setdefault(t["strategy"], {"closed": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0})["open"] += 1
        by_coin.setdefault(_coin_label(t["symbol"]), {"closed": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0})["open"] += 1
        by_user.setdefault(t["user_id"], {"closed": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0})["open"] += 1

    if by_strategy:
        lines.append("")
        lines.append("⚙️ By Strategy:")
        for name, info in sorted(by_strategy.items(), key=lambda x: (-x[1]["pnl"], x[0])):
            wr = (info["wins"] / info["closed"] * 100.0) if info["closed"] else 0.0
            lines.append(
                f"  • {name}: Closed={info['closed']} (Open={info['open']}) | "
                f"{info['wins']}W/{info['losses']}L ({wr:.1f}%) | {format_usd_inr(info['pnl'])}"
            )

    if by_coin:
        lines.append("")
        lines.append("🪙 By Coin:")
        for cname, info in sorted(by_coin.items(), key=lambda x: (-x[1]["pnl"], x[0])):
            wr = (info["wins"] / info["closed"] * 100.0) if info["closed"] else 0.0
            lines.append(
                f"  • {cname}: Closed={info['closed']} (Open={info['open']}) | "
                f"{info['wins']}W/{info['losses']}L ({wr:.1f}%) | {format_usd_inr(info['pnl'])}"
            )

    if by_user:
        lines.append("")
        lines.append("👤 By User:")
        for uid, info in sorted(by_user.items(), key=lambda x: (-x[1]["pnl"], x[0])):
            u = user_lookup.get(uid)
            if u:
                label = f"#{uid} @{u['telegram_username']}" if u.get("telegram_username") else f"#{uid} ({u['telegram_chat_id']})"
            else:
                label = f"#{uid}"
            lines.append(
                f"  • {label}: Closed={info['closed']} (Open={info['open']}) | "
                f"{info['wins']}W/{info['losses']}L | {format_usd_inr(info['pnl'])}"
            )

    return "\n".join(lines)
