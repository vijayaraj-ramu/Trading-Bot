"""Port of the TradingView Pine v4 Supertrend signals."""

import pandas as pd

from . import config


def get_trend_history(df):
    """Return list of (previous_trend, trend) per bar from bar 0..N-1."""
    period = config.ATR_PERIOD
    if len(df) < max(period, 2):
        return []

    high = pd.to_numeric(df["high"])
    low = pd.to_numeric(df["low"])
    close = pd.to_numeric(df["close"])
    previous_close = close.shift()
    true_range = pd.concat(
        [high - low, (high - previous_close).abs(), (low - previous_close).abs()],
        axis=1,
    ).max(axis=1)

    if config.USE_WILDER_ATR:
        # Pine's RMA starts with the SMA of the first period true ranges.
        seed = true_range.iloc[:period].mean()
        seeded_range = true_range.copy()
        seeded_range.iloc[:period - 1] = float("nan")
        seeded_range.iloc[period - 1] = seed
        atr = seeded_range.ewm(alpha=1 / period, adjust=False).mean()
    else:
        # Pine's tr variable requires a previous close.
        atr = true_range.where(previous_close.notna()).rolling(period).mean()

    midpoint = (high + low) / 2
    offset = atr * config.MULTIPLIER
    raw_up = midpoint - offset
    raw_down = midpoint + offset
    up = raw_up.iloc[0]
    down = raw_down.iloc[0]
    trend = 1
    history = [(1, 1)]

    for index in range(1, len(close)):
        current_up = raw_up.iloc[index]
        current_down = raw_down.iloc[index]
        previous_up = current_up if pd.isna(up) else up
        previous_down = current_down if pd.isna(down) else down
        prior_close = close.iloc[index - 1]
        up = max(current_up, previous_up) if prior_close > previous_up else current_up
        down = min(current_down, previous_down) if prior_close < previous_down else current_down

        previous_trend = trend
        current_close = close.iloc[index]
        if previous_trend == -1 and current_close > previous_down:
            trend = 1
        elif previous_trend == 1 and current_close < previous_up:
            trend = -1
        history.append((previous_trend, trend))

    return history


def get_signal(df):
    history = get_trend_history(df)
    if not history:
        return None
    previous_trend, trend = history[-1]
    if trend != previous_trend:
        return "buy" if trend == 1 else "sell"
    return None
