"""Storage and reporting settings for the local SQLite trade database."""

import os
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "trades.db"
_raw_path = os.getenv("DB_PATH")
DB_PATH = Path(_raw_path).expanduser() if _raw_path else DEFAULT_DB_PATH

USD_INR_RATE = 85.0
REPORT_NAME = "Trading"
