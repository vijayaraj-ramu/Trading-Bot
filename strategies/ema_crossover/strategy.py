"""Generate trade signals from closed candles."""

from . import config


def get_signal(df):
    if len(df) < 2:
        return None

    fast = df["close"].ewm(span=config.FAST, adjust=False).mean()
    slow = df["close"].ewm(span=config.SLOW, adjust=False).mean()
    if fast.iloc[-2] <= slow.iloc[-2] and fast.iloc[-1] > slow.iloc[-1]:
        return "buy"
    if fast.iloc[-2] >= slow.iloc[-2] and fast.iloc[-1] < slow.iloc[-1]:
        return "sell"
    return None
