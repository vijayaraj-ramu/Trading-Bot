"""Load bot settings and per-symbol overrides from the selected environment file."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

ENV_FILES = {"live": ".env", "test": ".env.test"}
environment = os.getenv("BOT_ENV", "live")
if environment not in ENV_FILES:
    raise ValueError("BOT_ENV must be 'live' or 'test'.")

env_file = Path(__file__).with_name(ENV_FILES[environment])
if not env_file.is_file():
    raise FileNotFoundError(f"Missing configuration file: {env_file}")

settings = dotenv_values(env_file, interpolate=False)


@dataclass(frozen=True)
class SymbolConfig:
    """Resolved trading settings for a single symbol."""

    symbol: str
    strategy: str
    timeframe: str
    size: int
    sl_pct: float | None
    tp_pct: float | None
    tick: float | None
    side_mode: str = "both"
    trail_sl_pct: float | None = None


def read_bool(name):
    value = settings[name].lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false in {env_file.name}.")
    return value == "true"


def read_optional_str(name, default=None):
    if name not in settings:
        return default
    value = (settings[name] or "").strip()
    return value or None


def read_optional_int(name, default=None):
    if name not in settings:
        return default
    value = (settings[name] or "").strip()
    if not value:
        return None
    parsed = int(value)
    if parsed <= 0:
        raise ValueError(f"{name} must be positive in {env_file.name}.")
    return parsed


def read_optional_float(name, default=None):
    if name not in settings:
        return default
    value = (settings[name] or "").strip()
    if not value:
        return None
    parsed = float(value)
    if parsed <= 0:
        raise ValueError(f"{name} must be positive in {env_file.name}.")
    return parsed


def read_optional_pct(name, default=None):
    if name not in settings:
        return default
    raw = settings[name]
    if raw is None:
        return None
    value = raw.strip()
    if not value or value.lower() in {"none", "null"}:
        return None
    pct = float(value)
    if pct < 0:
        raise ValueError(f"{name} must be non-negative in {env_file.name}.")
    return pct if pct > 0 else None


def _symbol_prefix(symbol):
    return re.sub(r"[^A-Z0-9]", "_", symbol.upper())


def load_symbols():
    """Build per-symbol configurations from SYMBOLS (or fallback SYMBOL)."""
    raw_symbols = read_optional_str("SYMBOLS")
    if raw_symbols:
        names = [item.strip() for item in raw_symbols.split(",") if item.strip()]
    else:
        fallback_symbol = read_optional_str("SYMBOL")
        names = [fallback_symbol] if fallback_symbol else []

    if not names:
        raise ValueError(f"Set SYMBOLS or SYMBOL in {env_file.name}.")

    seen = set()
    configs = []
    for symbol in names:
        if symbol in seen:
            raise ValueError(f"Duplicate symbol {symbol!r} in {env_file.name}.")
        seen.add(symbol)

        prefix = _symbol_prefix(symbol)
        strategy = read_optional_str(f"{prefix}_STRATEGY", STRATEGY)
        timeframe = read_optional_str(f"{prefix}_TIMEFRAME", TIMEFRAME)
        size = read_optional_int(f"{prefix}_SIZE", SIZE)
        sl_pct = read_optional_pct(f"{prefix}_SL_PCT", SL_PCT)
        tp_pct = read_optional_pct(f"{prefix}_TP_PCT", TP_PCT)
        trail_sl_pct = read_optional_pct(f"{prefix}_TRAIL_SL_PCT", TRAIL_SL_PCT)
        side_mode = (read_optional_str(f"{prefix}_SIDE", SIDE_MODE) or "both").lower()
        if side_mode not in {"both", "long", "short"}:
            raise ValueError(f"{prefix}_SIDE must be both, long, or short in {env_file.name}.")
        tick = read_optional_float(f"{prefix}_TICK", TICK)

        if not strategy:
            raise ValueError(f"Missing {prefix}_STRATEGY (or default STRATEGY) in {env_file.name}.")
        if not timeframe:
            raise ValueError(f"Missing {prefix}_TIMEFRAME (or default TIMEFRAME) in {env_file.name}.")
        if size is None:
            raise ValueError(f"Missing {prefix}_SIZE (or default SIZE) in {env_file.name}.")

        configs.append(
            SymbolConfig(
                symbol=symbol,
                strategy=strategy,
                timeframe=timeframe,
                size=size,
                sl_pct=sl_pct,
                tp_pct=tp_pct,
                tick=tick,
                side_mode=side_mode,
                trail_sl_pct=trail_sl_pct,
            )
        )
    return configs


BASE_URL = settings["BASE_URL"]
API_KEY = settings["DELTA_API_KEY"] or ""
API_SECRET = settings["DELTA_API_SECRET"] or ""
TIMEFRAME = read_optional_str("TIMEFRAME")
SIZE = read_optional_int("SIZE")
SL_PCT = read_optional_pct("SL_PCT")
TP_PCT = read_optional_pct("TP_PCT")
TRAIL_SL_PCT = read_optional_pct("TRAIL_SL_PCT")
SIDE_MODE = (read_optional_str("SIDE_MODE", "both") or "both").lower()
TICK = read_optional_float("TICK")
DRY_RUN = read_bool("DRY_RUN")
STRATEGY = read_optional_str("STRATEGY")
SYMBOLS = load_symbols()
SYMBOL = SYMBOLS[0].symbol
