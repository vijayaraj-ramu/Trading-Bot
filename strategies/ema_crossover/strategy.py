"""Generate trade signals from closed candles."""

from . import config


def get_trend_pair(df):
    """Return (prev_trend, curr_trend) using 1 (fast > slow), -1 (fast < slow), or 0."""
    if len(df) < 2:
        return None, None

    fast = df["close"].ewm(span=config.FAST, adjust=False).mean()
    slow = df["close"].ewm(span=config.SLOW, adjust=False).mean()
    prev_trend = 1 if fast.iloc[-2] > slow.iloc[-2] else (-1 if fast.iloc[-2] < slow.iloc[-2] else 0)
    curr_trend = 1 if fast.iloc[-1] > slow.iloc[-1] else (-1 if fast.iloc[-1] < slow.iloc[-1] else 0)
    return prev_trend, curr_trend


def get_signal(df):
    prev_trend, curr_trend = get_trend_pair(df)
    if prev_trend is None:
        return None
    if prev_trend <= 0 and curr_trend == 1:
        return "buy"
    if prev_trend >= 0 and curr_trend == -1:
        return "sell"
    return None
