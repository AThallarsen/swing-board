"""Schwab tokens, kept inside the encrypted state (never in the repo or the logs)."""
import time

from . import config, storage

_ID = "schwab_tokens"


def load() -> dict | None:
    doc = storage.get("secrets", _ID)
    return {k: v for k, v in doc.items() if k not in {"id", "created_at", "updated_at", "_seq"}} if doc else None


def save(token_response: dict, *, refresh_issued_at: float | None = None) -> dict:
    now = time.time()
    previous = load() or {}
    record = {
        "access_token": token_response["access_token"],
        "refresh_token": token_response.get("refresh_token", previous.get("refresh_token")),
        "access_expires_at": now + int(token_response.get("expires_in", config.ACCESS_TOKEN_TTL)),
        # the 7-day clock starts at the login, not at each refresh
        "refresh_issued_at": refresh_issued_at if refresh_issued_at is not None else previous.get("refresh_issued_at", now),
    }
    storage.put("secrets", record, _ID)
    return record


def clear() -> None:
    storage.delete("secrets", _ID)
