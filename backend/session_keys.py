"""Secure per-conversation storage for dynamic multi-tenant TMS API keys.

Never writes plaintext API keys to SQLite or application logs:
- Always keeps a thread-safe in-memory mapping keyed by `conversation_id` for
  fast same-process eval turns (`/api/eval/conversations` -> `/messages`).
- Optionally encrypts/decrypts the key with Fernet into
  `Conversation.tms_api_key_encrypted` when `SESSION_ENCRYPTION_KEY` is set.
- Falls back to `TMS_API_KEY` env var when neither store holds a key.
"""

from __future__ import annotations

import os
import threading

_LOCK = threading.Lock()
_MEMORY_STORE: dict[str, str] = {}


def _get_fernet():
    """Return a Fernet instance when SESSION_ENCRYPTION_KEY is configured."""
    secret = os.getenv("SESSION_ENCRYPTION_KEY", "").strip()
    if not secret:
        return None
    from cryptography.fernet import Fernet

    return Fernet(secret.encode("utf-8"))


def store_session_key(conversation_id: str, api_key: str) -> str | None:
    """Cache `api_key` in memory and return an optional encrypted DB value."""
    cleaned = api_key.strip()
    with _LOCK:
        _MEMORY_STORE[conversation_id] = cleaned
    fernet = _get_fernet()
    if fernet is None:
        return None
    return fernet.encrypt(cleaned.encode("utf-8")).decode("utf-8")


def load_session_key(conversation_id: str, encrypted_value: str | None = None) -> str | None:
    """Retrieve the TMS API key for `conversation_id` without exposing plaintext in DB."""
    with _LOCK:
        cached = _MEMORY_STORE.get(conversation_id)
    if cached:
        return cached
    if encrypted_value:
        fernet = _get_fernet()
        if fernet is not None:
            decrypted = fernet.decrypt(encrypted_value.encode("utf-8")).decode("utf-8")
            with _LOCK:
                _MEMORY_STORE[conversation_id] = decrypted
            return decrypted
    env_key = os.getenv("TMS_API_KEY", "").strip()
    return env_key or None


def clear_session_key_cache() -> None:
    """Clear in-memory tenant key cache (useful in tests)."""
    with _LOCK:
        _MEMORY_STORE.clear()
