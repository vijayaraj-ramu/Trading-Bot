"""Telegram notification settings loaded from the active environment file."""

import config

BOT_TOKEN = config.read_optional_str("TELEGRAM_BOT_TOKEN") or ""
CHAT_ID = config.read_optional_str("TELEGRAM_CHAT_ID") or ""

_raw_enabled = config.read_optional_str("TELEGRAM_ENABLED")
if _raw_enabled is None:
    ENABLED = True
elif _raw_enabled.lower() in {"true", "false"}:
    ENABLED = _raw_enabled.lower() == "true"
else:
    raise ValueError(f"TELEGRAM_ENABLED must be true or false in {config.env_file.name}.")
