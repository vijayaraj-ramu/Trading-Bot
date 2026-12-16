"""Port of the TradingView Pine v6 SuperTrend Recovery [LuxAlgo] signals."""

import pandas as pd

from . import config


def _wilder_atr(high, low, close, period):
    """Compute Pine-compatible Wilder ATR (RMA of true range seeded with SMA)."""
    previous_close = close.shift()
    true_range = pd.concat(
        [high - low, (high - previous_close).abs(), (low - previous_close).abs()],
        axis=1,
    ).max(axis=1)

    seed = true_range.iloc[:period].mean()
    seeded_range = true_range.copy()
    seeded_range.iloc[:period - 1] = float("nan")
    seeded_range.iloc[period - 1] = seed
    return seeded_range.ewm(alpha=1 / period, adjust=False).mean()


def get_trend_history(df):
    """Return list of (previous_trend, trend, st_band) per bar from bar 0..N-1."""
    period = config.ATR_PERIOD
    if period < 1:
        raise ValueError("ATR_PERIOD must be at least 1.")
    if config.MULTIPLIER <= 0:
        raise ValueError("MULTIPLIER must be positive.")
    if not (0 < config.RECOVERY_ALPHA <= 100):
        raise ValueError("RECOVERY_ALPHA must be in (0, 100].")
    if config.RECOVERY_THRESHOLD < 0:
        raise ValueError("RECOVERY_THRESHOLD must be non-negative.")

    if len(df) < max(period, 2):
        return []

    high = pd.to_numeric(df["high"])
    low = pd.to_numeric(df["low"])
    close = pd.to_numeric(df["close"])

    atr = _wilder_atr(high, low, close, period)
    if pd.isna(atr.iloc[-1]):
        return []

    alpha = config.RECOVERY_ALPHA / 100.0
    src = (high + low) / 2.0
    upper_base = src + config.MULTIPLIER * atr
    lower_base = src - config.MULTIPLIER * atr
    deviation = config.RECOVERY_THRESHOLD * atr

    st_band = float("nan")
    switch_price = float("nan")
    trend = 1
    previous_trend = 1
    history = []

    for index in range(len(close)):
        previous_trend = trend
        current_close = float(close.iloc[index])
        current_atr = atr.iloc[index]

        if pd.isna(current_atr):
            if index == 0:
                switch_price = current_close
            history.append((None, None, None))
            continue

        current_upper = float(upper_base.iloc[index])
        current_lower = float(lower_base.iloc[index])
        current_deviation = float(deviation.iloc[index])

        # Pine comparisons against `na` evaluate to false.
        if pd.isna(switch_price):
            is_at_loss = False
        elif trend == 1:
            is_at_loss = (switch_price - current_close) > current_deviation
        else:
            is_at_loss = (current_close - switch_price) > current_deviation

        if pd.isna(st_band):
            prev_band = current_lower if trend == 1 else current_upper
        else:
            prev_band = st_band

        if trend == 1:
            target_band = (
                alpha * current_close + (1.0 - alpha) * prev_band
                if is_at_loss
                else current_lower
            )
            st_band = max(target_band, prev_band)
            if current_close < st_band:
                trend = -1
                st_band = current_upper
                switch_price = current_close
        else:
            target_band = (
                alpha * current_close + (1.0 - alpha) * prev_band
                if is_at_loss
                else current_upper
            )
            st_band = min(target_band, prev_band)
            if current_close > st_band:
                trend = 1
                st_band = current_lower
                switch_price = current_close

        if index == 0:
            switch_price = current_close

        band_val = None if pd.isna(st_band) else float(st_band)
        history.append((previous_trend, trend, band_val))

    return history


def get_trend_and_band(df):
    """Return (previous_trend, current_trend, st_band) or (None, None, None)."""
    history = get_trend_history(df)
    if not history:
        return None, None, None
    return history[-1]


def get_trend_pair(df):
    """Return (previous_trend, current_trend) as 1 (bullish) or -1 (bearish), or (None, None)."""
    previous_trend, trend, _ = get_trend_and_band(df)
    return previous_trend, trend


def get_signal(df):
    """Return 'buy', 'sell', or None based on the latest closed candle's trend flip."""
    previous_trend, trend = get_trend_pair(df)
    if previous_trend is None:
        return None
    if trend != previous_trend:
        return "buy" if trend == 1 else "sell"
    return None
