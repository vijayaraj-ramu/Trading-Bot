"""Symmetric encryption helpers for storing per-user API secrets."""

import os
from pathlib import Path

from cryptography.fernet import Fernet

import config as app_config
from . import config as tracker_config


def _load_or_create_key():
    env_key = os.getenv("ENCRYPTION_KEY") or app_config.read_optional_str("ENCRYPTION_KEY")
    if env_key:
        return env_key.encode()

    key_file = tracker_config.DB_PATH.parent / ".secret.key"
    if key_file.is_file():
        return key_file.read_text().strip().encode()

    key_file.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    key_file.write_bytes(key)
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass
    return key


def _fernet():
    return Fernet(_load_or_create_key())


def encrypt_secret(plaintext):
    """Encrypt an API secret string for database storage."""
    if not plaintext:
        return ""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_secret(ciphertext):
    """Decrypt a stored API secret string."""
    if not ciphertext:
        return ""
    return _fernet().decrypt(ciphertext.encode()).decode()


def mask_key(value):
    """Return a masked representation of an API key for display."""
    if not value:
        return "None"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"
