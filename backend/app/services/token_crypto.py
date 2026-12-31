"""Fernet helpers for encrypting OAuth/session token blobs at rest.

Applies to every provider's ``oauth_tokens.access_token`` / ``refresh_token``
(WHOOP, Strava, intervals.icu, Garmin) — not just one integration. Plaintext
legacy rows (no Fernet prefix) are accepted on decrypt so existing
connections keep working after the key is introduced or rotated, unless
``OAUTH_TOKEN_REJECT_PLAINTEXT`` is on (then they read as undecryptable).
``scripts/reencrypt_tokens.py`` encrypts those rows and moves rows on retired
keys to the primary key.

Two decrypt entry points, deliberately different failure behavior:

- ``decrypt_token`` is the raw primitive — a value that fails to decrypt
  under every configured key raises ``InvalidToken``. Callers using it directly
  must handle that themselves.
- ``decrypt_oauth_row`` (what every provider's read path actually calls)
  fails closed instead: an undecryptable field is set to ``None`` rather
  than raising or returning ciphertext, so a bad/rotated key can't
  propagate ciphertext into a caller that would use it as a bearer token —
  it's treated the same as "no token", which every caller already handles
  as "needs reconnect".

Key rotation: ``OAUTH_TOKEN_ENCRYPTION_KEY`` is the primary key (all new writes).
``OAUTH_TOKEN_ENCRYPTION_KEYS_OLD`` is an optional comma-separated list of retired
keys that are still tried on decrypt (``MultiFernet``), so rotating the primary
doesn't disconnect everyone. See docs/DEPLOYMENT.md "Rotating the token key".
"""
from __future__ import annotations

import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.config import settings

logger = logging.getLogger(__name__)

# Fernet ciphertext is url-safe base64 and always starts with this prefix.
_FERNET_PREFIX = "gAAAAA"

# oauth_tokens columns that hold secrets and should be encrypted at rest.
_OAUTH_SECRET_FIELDS = ("access_token", "refresh_token")


def _parse_key(raw: str, name: str) -> Fernet | None:
    try:
        return Fernet(raw.encode("utf-8"))
    except Exception as exc:
        logger.error("Invalid %s: %s", name, exc)
        return None


def _old_key_strings() -> list[str]:
    primary = (settings.OAUTH_TOKEN_ENCRYPTION_KEY or "").strip()
    return [
        k.strip()
        for k in (settings.OAUTH_TOKEN_ENCRYPTION_KEYS_OLD or "").split(",")
        if k.strip() and k.strip() != primary
    ]


def invalid_old_key_count() -> int:
    """How many OAUTH_TOKEN_ENCRYPTION_KEYS_OLD entries aren't valid Fernet keys
    (production refuses to start when this is non-zero, see app/main.py)."""
    return sum(1 for k in _old_key_strings() if _parse_key(k, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD entry") is None)


@lru_cache(maxsize=1)
def _fernet() -> Fernet | MultiFernet | None:
    """
    The token cipher: the primary key alone, or a ``MultiFernet`` (encrypt with the
    primary, decrypt with any) when old keys are configured. None when no valid
    primary key is set. An invalid old key is logged and skipped, so a typo there
    never turns encryption off; production startup rejects it (app/main.py).
    """
    raw = (settings.OAUTH_TOKEN_ENCRYPTION_KEY or "").strip()
    if not raw:
        return None
    primary = _parse_key(raw, "OAUTH_TOKEN_ENCRYPTION_KEY")
    if primary is None:
        return None
    old_keys = [
        k for k in (_parse_key(r, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD entry") for r in _old_key_strings()) if k
    ]
    if not old_keys:
        return primary
    return MultiFernet([primary, *old_keys])


def encrypt_token(plaintext: str) -> str:
    """Encrypt ``plaintext`` when a key is configured; otherwise return as-is."""
    f = _fernet()
    if f is None:
        return plaintext
    return f.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def is_encrypted(stored: str) -> bool:
    """True when ``stored`` looks like a Fernet token (not a legacy plaintext value)."""
    return bool(stored) and stored.startswith(_FERNET_PREFIX)


def primary_fernet() -> Fernet | None:
    """The primary key alone (no retired keys), or None when no valid key is set.
    Used by scripts/reencrypt_tokens.py to tell rows already on the primary key apart
    from rows still on a retired one."""
    raw = (settings.OAUTH_TOKEN_ENCRYPTION_KEY or "").strip()
    return _parse_key(raw, "OAUTH_TOKEN_ENCRYPTION_KEY") if raw else None


def decrypt_token(stored: str) -> str:
    """
    Decrypt a Fernet blob, or return plaintext legacy values unchanged.

    With ``OAUTH_TOKEN_REJECT_PLAINTEXT`` on (and a key configured), a plaintext value
    raises ``InvalidToken`` instead, so callers treat it like an undecryptable token.
    """
    if not stored:
        return stored
    f = _fernet()
    if f is None:
        return stored
    if not is_encrypted(stored):
        if settings.OAUTH_TOKEN_REJECT_PLAINTEXT:
            logger.warning("Rejected plaintext stored token (OAUTH_TOKEN_REJECT_PLAINTEXT is on)")
            raise InvalidToken
        return stored
    try:
        return f.decrypt(stored.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        logger.warning("Fernet decrypt failed for stored token blob")
        raise


def encrypt_oauth_fields(payload: dict) -> dict:
    """
    Return a shallow copy of an ``oauth_tokens`` write payload with
    ``access_token``/``refresh_token`` encrypted, if present and non-empty.

    Safe to call on any ``oauth_tokens`` insert/update/upsert payload, even
    one that doesn't touch either field (e.g. an ``expires_at``-only update)
    — those pass through unchanged.
    """
    out = dict(payload)
    for field in _OAUTH_SECRET_FIELDS:
        value = out.get(field)
        if isinstance(value, str) and value:
            out[field] = encrypt_token(value)
    return out


def decrypt_oauth_row(row: dict | None) -> dict | None:
    """
    Return a shallow copy of an ``oauth_tokens`` row (or list-style dict) with
    ``access_token``/``refresh_token`` decrypted, if present.

    A field that fails to decrypt under the current key is set to ``None``
    rather than raising or returning ciphertext — callers already treat a
    missing token as "not connected / needs reconnect", which is the correct
    behavior for an undecryptable value too.
    """
    if row is None:
        return None
    out = dict(row)
    for field in _OAUTH_SECRET_FIELDS:
        value = out.get(field)
        if isinstance(value, str) and value:
            try:
                out[field] = decrypt_token(value)
            except InvalidToken:  # expected: decrypt_token already logged; treat as missing
                out[field] = None
    return out
