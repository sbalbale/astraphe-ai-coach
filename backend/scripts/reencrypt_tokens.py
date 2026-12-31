"""Encrypt plaintext provider tokens and move old-key tokens to the primary key.

Walks every ``oauth_tokens`` row (all providers: WHOOP, Strava, intervals.icu, Garmin)
and looks at ``access_token`` and ``refresh_token``:

- plaintext (no Fernet prefix)            -> encrypted with OAUTH_TOKEN_ENCRYPTION_KEY
- Fernet, decrypts with the primary key   -> left alone
- Fernet, decrypts only with a retired key
  (OAUTH_TOKEN_ENCRYPTION_KEYS_OLD)        -> re-encrypted with the primary key
- Fernet, decrypts with no configured key -> left alone and reported

Idempotent: a second run finds nothing to do. Each write is compare-and-set on the old
value (the whole value, or a long unique prefix of a long one, to keep the request URL
short), so a token refreshed by the API while the script runs is never overwritten (that
row is reported as skipped; the API already wrote it encrypted with the primary key). A
row whose write fails is reported and the run continues. Token values are never printed,
only row ids and counts.

Usage (needs the production env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY and the same
OAUTH_TOKEN_ENCRYPTION_KEY / OAUTH_TOKEN_ENCRYPTION_KEYS_OLD the API runs with):
  cd backend && .venv/bin/python scripts/reencrypt_tokens.py           # dry run: report only
  cd backend && .venv/bin/python scripts/reencrypt_tokens.py --apply   # rewrite rows
  cd backend && .venv/bin/python scripts/reencrypt_tokens.py --check   # exit 1 if any value is
                                                     # plaintext, on a retired key, or undecryptable

Run --check (exit 0) before turning on OAUTH_TOKEN_REJECT_PLAINTEXT or removing a key
from OAUTH_TOKEN_ENCRYPTION_KEYS_OLD. See docs/DEPLOYMENT.md.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Any

# Ensure backend is on PYTHONPATH when run as scripts/reencrypt_tokens.py
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.fernet import Fernet, InvalidToken  # noqa: E402

from app.services import token_crypto  # noqa: E402

FIELDS = ("access_token", "refresh_token")
PAGE_SIZE = 500

# Classification of one stored value.
EMPTY = "empty"
CURRENT = "current"  # Fernet under the primary key
PLAINTEXT = "plaintext"
OLD_KEY = "old_key"  # Fernet under a retired key only
UNDECRYPTABLE = "undecryptable"


def classify(value: Any, primary: Fernet, any_key: Any) -> tuple[str, str | None]:
    """Return (kind, plaintext). plaintext is set for PLAINTEXT and OLD_KEY (the value to
    re-encrypt), None otherwise."""
    if not isinstance(value, str) or not value:
        return EMPTY, None
    if not token_crypto.is_encrypted(value):
        return PLAINTEXT, value
    try:
        primary.decrypt(value.encode("utf-8"))
        return CURRENT, None
    except InvalidToken:
        pass
    try:
        return OLD_KEY, any_key.decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return UNDECRYPTABLE, None


def _iter_rows(db: Any):
    """Every row, paged by id (keyset), so rows deleted or added mid-scan don't shift
    later rows out of view."""
    last_id = None
    while True:
        q = db.table("oauth_tokens").select("id,provider,access_token,refresh_token")
        if last_id is not None:
            q = q.gt("id", last_id)
        res = q.order("id").limit(PAGE_SIZE).execute()
        rows = getattr(res, "data", None) or []
        yield from rows
        if len(rows) < PAGE_SIZE:
            return
        last_id = rows[-1]["id"]


# Values longer than this are matched on a prefix in the compare-and-set filter: the
# filter goes into the PATCH URL, and a multi-KB Garmin session blob would exceed the
# gateway's request-line limit. 128 chars of a Fernet token include its timestamp and
# random IV, so a re-encrypted or refreshed value never shares the prefix.
_CAS_FULL_MAX = 512
_CAS_PREFIX = 128


def _match_unchanged(q: Any, field: str, value: str) -> Any:
    if len(value) <= _CAS_FULL_MAX:
        return q.eq(field, value)
    prefix = value[:_CAS_PREFIX]
    # PostgREST `like` uses * as the wildcard and passes the rest to SQL LIKE, where \
    # escapes % and _. A literal * can't be escaped, so stop the prefix before one.
    prefix = prefix.split("*", 1)[0]
    if len(prefix) < 32:
        return q.eq(field, value)
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return q.like(field, escaped + "*")


def run(db: Any, *, apply: bool, log=print) -> Counter:
    """Scan (and with apply=True, rewrite) oauth_tokens. Returns counts keyed by
    "<field>:<kind>" plus "rows_updated" and "rows_skipped_changed"."""
    primary = token_crypto.primary_fernet()
    any_key = token_crypto._fernet()
    if primary is None or any_key is None:
        raise SystemExit("OAUTH_TOKEN_ENCRYPTION_KEY is unset or invalid; nothing to encrypt with.")

    counts: Counter = Counter()
    for row in _iter_rows(db):
        update: dict[str, str] = {}
        for field in FIELDS:
            old = row.get(field)
            kind, plain = classify(old, primary, any_key)
            counts[f"{field}:{kind}"] += 1
            if kind in (PLAINTEXT, OLD_KEY):
                update[field] = primary.encrypt(plain.encode("utf-8")).decode("utf-8")
            elif kind == UNDECRYPTABLE:
                log(f"row {row.get('id')} ({row.get('provider')}): {field} decrypts with no configured key")
        if not update:
            continue
        if not apply:
            log(f"row {row.get('id')} ({row.get('provider')}): would rewrite {', '.join(sorted(update))}")
            continue
        # Compare-and-set: only write if the stored values are still the ones we read.
        q = db.table("oauth_tokens").update(update).eq("id", row["id"])
        for field in update:
            q = _match_unchanged(q, field, row[field])
        try:
            res = q.execute()
        except Exception as exc:  # one bad row must not stop the run; never log values
            counts["rows_failed"] += 1
            log(f"row {row.get('id')} ({row.get('provider')}): write failed ({type(exc).__name__}), re-run to retry")
            continue
        if getattr(res, "data", None):
            counts["rows_updated"] += 1
        else:
            counts["rows_skipped_changed"] += 1
            log(f"row {row.get('id')} ({row.get('provider')}): changed while running, skipped (re-run to recheck)")
    return counts


def needs_work(counts: Counter) -> int:
    """Values that are plaintext, on a retired key, or undecryptable (what --check fails
    on). Undecryptable counts too, so a missing or mistyped retired key isn't hidden."""
    bad = (f":{PLAINTEXT}", f":{OLD_KEY}", f":{UNDECRYPTABLE}")
    return sum(n for key, n in counts.items() if key.endswith(bad))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="rewrite plaintext and old-key values")
    mode.add_argument("--check", action="store_true", help="exit 1 if any value is plaintext or on a retired key")
    args = parser.parse_args(argv)

    from app.dependencies import get_admin_db

    counts = run(get_admin_db(), apply=args.apply)
    for key in sorted(counts):
        print(f"{key}: {counts[key]}")
    if args.apply:
        # Report what is left after the writes (rows skipped as changed, or new plaintext).
        remaining = needs_work(run(get_admin_db(), apply=False, log=lambda _msg: None))
        print(f"remaining plaintext/old-key/undecryptable values: {remaining}")
        return 1 if remaining else 0
    if args.check:
        remaining = needs_work(counts)
        if remaining:
            print(
                f"FAIL: {remaining} value(s) are plaintext, on a retired key, or undecryptable. "
                "Run --apply; undecryptable values need the right key in OAUTH_TOKEN_ENCRYPTION_KEYS_OLD, "
                "or those rows are lost and the users must reconnect (see docs/DEPLOYMENT.md)."
            )
        else:
            print("OK: every token is encrypted with the primary key")
        return 1 if remaining else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
