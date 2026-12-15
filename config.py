"""Load Telegram settings from .env (or OS environment) and define bot defaults."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

env_file = Path(__file__).with_name(".env")
settings = dotenv_values(env_file, interpolate=False) if env_file.is_file() else {}


def _read_enabled(name, default=True):
    raw = os.getenv(name)
    if raw is None:
        raw = settings.get(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false.")
    return val == "true"


TELEGRAM_ENABLED = _read_enabled("TELEGRAM_ENABLED", default=True)
TELEGRAM_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN") or settings.get("TELEGRAM_BOT_TOKEN") or ""
).strip()
if TELEGRAM_ENABLED and not TELEGRAM_BOT_TOKEN:
    raise ValueError("Missing TELEGRAM_BOT_TOKEN in .env or environment.")

SERVER_PUBLIC_IP = (
    os.getenv("SERVER_PUBLIC_IP") or settings.get("SERVER_PUBLIC_IP") or ""
).strip() or None

BASE_URL = "https://api.india.delta.exchange"
DAILY_REPORT = True
DAILY_REPORT_TIME = "23:59"


@dataclass(frozen=True)
class SymbolConfig:
    """Trading settings for a single user symbol subscription."""

    symbol: str
    strategy: str
    timeframe: str
    size: int
    sl_pct: float | None = None
    tp_pct: float | None = None
    tick: float | None = None
    side_mode: str = "both"
    trail_sl_pct: float | None = None
