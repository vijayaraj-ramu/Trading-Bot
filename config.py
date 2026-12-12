"""Load bot settings from the selected environment file."""

import os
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


def read_bool(name):
    value = settings[name].lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false in {env_file.name}.")
    return value == "true"


BASE_URL = settings["BASE_URL"]
API_KEY = settings["DELTA_API_KEY"] or ""
API_SECRET = settings["DELTA_API_SECRET"] or ""
SYMBOL = settings["SYMBOL"]
TIMEFRAME = settings["TIMEFRAME"]
SIZE = int(settings["SIZE"])
SL_PCT = float(settings["SL_PCT"])
TP_PCT = float(settings["TP_PCT"])
TICK = float(settings["TICK"])
DRY_RUN = read_bool("DRY_RUN")
STRATEGY = settings["STRATEGY"]
