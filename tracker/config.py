"""Storage and reporting settings for the local SQLite trade database."""

import os
from pathlib import Path

import config

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "trades.db"
_raw_path = os.getenv("DB_PATH") or config.read_optional_str("DB_PATH")
DB_PATH = Path(_raw_path).expanduser() if _raw_path else DEFAULT_DB_PATH

_raw_rate = os.getenv("USD_INR_RATE") or config.read_optional_str("USD_INR_RATE")
USD_INR_RATE = float(_raw_rate) if _raw_rate else 85.0

REPORT_NAME = os.getenv("REPORT_NAME") or config.read_optional_str("REPORT_NAME") or "Trading"
