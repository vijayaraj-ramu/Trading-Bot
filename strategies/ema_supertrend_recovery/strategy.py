"""Combined EMA Crossover + SuperTrend Recovery consensus strategy.

Enters only when both indicators agree on direction (both bullish -> 'buy',
both bearish -> 'sell'), and emits 'close_long' or 'close_short' if either
indicator flips out of agreement.
"""

from strategies.ema_crossover.strategy import get_trend_pair as get_ema_trend_pair
from strategies.supertrend_recovery.strategy import get_trend_and_band as get_st_trend_and_band


def _consensus(ema_trend, st_trend):
    if ema_trend == 1 and st_trend == 1:
        return "buy"
    if ema_trend == -1 and st_trend == -1:
        return "sell"
    return None


def get_signal_and_stop(df):
    """Return (signal, st_band) where signal is 'buy'/'sell'/'close_long'/'close_short'/None."""
    prev_ema, curr_ema = get_ema_trend_pair(df)
    prev_st, curr_st, st_band = get_st_trend_and_band(df)
    if prev_ema is None or prev_st is None:
        return None, None

    prev_state = _consensus(prev_ema, prev_st)
    curr_state = _consensus(curr_ema, curr_st)

    signal = None
    if curr_state == "buy" and prev_state != "buy":
        signal = "buy"
    elif curr_state == "sell" and prev_state != "sell":
        signal = "sell"
    elif prev_state == "buy" and curr_state is None:
        signal = "close_long"
    elif prev_state == "sell" and curr_state is None:
        signal = "close_short"
    return signal, st_band


def get_signal(df):
    """Return 'buy', 'sell', 'close_long', 'close_short', or None."""
    signal, _ = get_signal_and_stop(df)
    return signal
