"""Encryption for a public repo and a public site.

- State (history + Schwab login): AES-256-GCM with STATE_KEY, a random key only the workflows know.
- Site data: AES-256-GCM with a key derived from your passphrase (PBKDF2-SHA256), so the browser can
  decrypt it with Web Crypto after you type the passphrase. Anyone else sees random bytes.
"""
import base64
import hashlib
import json
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

PBKDF2_ITERATIONS = 310_000
_MAGIC = b"SB1"
STATE_MAGIC = _MAGIC


def _state_key(key_b64: str) -> bytes:
    """32 random bytes in base64, or any long random password (hashed to 32 bytes)."""
    try:
        key = base64.b64decode(key_b64, validate=True)
        if len(key) == 32:
            return key
    except ValueError:
        pass
    if len(key_b64) < 20:
        raise ValueError("STATE_KEY is too short: use a random password of 30+ characters")
    return hashlib.sha256(key_b64.encode()).digest()


def encrypt_state(obj: dict, key_b64: str) -> bytes:
    nonce = os.urandom(12)
    return _MAGIC + nonce + AESGCM(_state_key(key_b64)).encrypt(nonce, json.dumps(obj, separators=(",", ":")).encode(), None)


def decrypt_state(blob: bytes, key_b64: str) -> dict:
    if not blob.startswith(_MAGIC):
        raise ValueError("not a state file")
    nonce, ct = blob[3:15], blob[15:]
    return json.loads(AESGCM(_state_key(key_b64)).decrypt(nonce, ct, None))


def derive_site_key(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations).derive(passphrase.encode())


def encrypt_site(obj: dict, passphrase: str, salt: bytes | None = None, key: bytes | None = None) -> dict:
    """One JSON envelope the browser decrypts: {v, salt, iter, iv, ct} (base64)."""
    salt = salt or os.urandom(16)
    key = key or derive_site_key(passphrase, salt)
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(obj, separators=(",", ":"), default=str).encode(), None)
    b = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return {"v": 1, "salt": b(salt), "iter": PBKDF2_ITERATIONS, "iv": b(iv), "ct": b(ct)}


def decrypt_site(env: dict, passphrase: str) -> dict:
    d = lambda x: base64.b64decode(x)  # noqa: E731
    key = derive_site_key(passphrase, d(env["salt"]), env["iter"])
    return json.loads(AESGCM(key).decrypt(d(env["iv"]), d(env["ct"]), None))


_MAGIC_BYTES = b"SB2"


def encrypt_bytes(data: bytes, key_b64: str) -> bytes:
    """For large files (compressed snapshots): same key and cipher as the state."""
    nonce = os.urandom(12)
    return _MAGIC_BYTES + nonce + AESGCM(_state_key(key_b64)).encrypt(nonce, data, None)


def decrypt_bytes(blob: bytes, key_b64: str) -> bytes:
    if not blob.startswith(_MAGIC_BYTES):
        raise ValueError("not an encrypted data file")
    return AESGCM(_state_key(key_b64)).decrypt(blob[3:15], blob[15:], None)
