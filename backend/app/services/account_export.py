"""
"Download my data": one zip with everything Astraphe AI holds about an account (access
and portability rights; Washington MHMDA also needs the list of third parties health
data was shared with).

Layout of the zip:
  README.txt               what's in it
  manifest.json            when, which tables (row counts), files, anything left out
  account.json             sign-in identity from Supabase Auth (email, dates, tier)
  data/<table>.json        one JSON array per athlete-scoped table
  files/activity-streams/  recorded workout streams (gzip JSON, as stored)
  files/coach-uploads/     photos attached to coach chats
  recipients.json          third parties that receive or send this account's data

write_export writes to any file object, seekable or not. The app's emailed export
(account_export_jobs.py) writes it to a temp file and stores it for a download link; the
deprecated GET /v1/account/export streams it to the client while it is built, so the
first bytes go out long before a large account finishes. Rows are read page by page with the service role, always filtered
to this athlete (or this auth user for premium_requests).

Kept out on purpose: provider OAuth tokens, API keys and Garmin sessions (credentials,
not personal data, and dangerous in a file that gets emailed around), memory embedding
vectors (numbers derived from the memory text, which is included), and full push
tokens (the last 8 characters identify the device).

Keep _TABLES in step with supabase/migrations: every table with an athlete_id (or
user_id) column belongs here. backend/tests/test_account_export.py fails when a
migration adds one that isn't listed.
"""

from __future__ import annotations

import json
import logging
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

logger = logging.getLogger(__name__)

# Uncompressed bytes the export may hold. Past this, remaining files are listed in the
# manifest (with how to ask for them) instead of included. Tables are always included.
# Kept phone-sized: the file is downloaded to a phone, and the deprecated streaming GET
# is still used by clients that hold the whole download in memory.
MAX_EXPORT_BYTES = 512 * 1024 * 1024
# A single stored object larger than this is listed, not included (uploads are capped
# at 10 MB and stream files are far smaller, so this only trips on something odd).
MAX_OBJECT_BYTES = 100 * 1024 * 1024
_PAGE = 500
_RETRY_PAUSE_SECONDS = 1.0
_STORAGE_PAGE = 1000
_MAX_DEPTH = 4

STREAMS_BUCKET = "activity-streams"  # {athlete_id}/{workout_id}.json.gz
UPLOADS_BUCKET = "coach-uploads"  # coach/{user_id}/{conversation_id}/{file}

PRIVACY_CONTACT = "privacy@astrapheai.com"


@dataclass(frozen=True)
class TableSpec:
    name: str
    select: str = "*"
    key: str = "athlete_id"  # "athlete_id", "user_id", or "id" (the athletes row)
    page: int = _PAGE
    drop: tuple[str, ...] = ()
    transform: Callable[[dict], dict] | None = None


def _mask_push_token(row: dict) -> dict:
    tok = row.get("token")
    if isinstance(tok, str) and tok:
        row["token"] = f"…{tok[-8:]}"
    return row


# Every athlete-scoped table (supabase/migrations). messaging_events is the only public
# table left out: it holds (provider, message_id) dedupe keys with no athlete link.
_TABLES: tuple[TableSpec, ...] = (
    TableSpec("athletes", key="id"),
    TableSpec("athlete_consents"),
    TableSpec("athlete_anchor_history"),
    TableSpec("workouts"),
    TableSpec("activity_laps"),
    TableSpec("activity_streams", page=50),
    TableSpec("biometrics"),
    TableSpec("sleep_periods"),
    TableSpec("sleep_stage_segments"),
    TableSpec("heart_rate_series", page=100),
    TableSpec("hr_detection_dismissals"),
    TableSpec("weigh_ins"),
    TableSpec("tss_history"),
    TableSpec("training_plans"),
    TableSpec("athlete_analyses"),
    TableSpec("coach_conversations"),
    TableSpec("coach_messages", page=200),
    TableSpec(
        "coach_memories",
        # No embedding vector: derived numbers, and the text it came from is here.
        select="id,athlete_id,content,memory_type,entity_key,event_date,created_at,updated_at",
    ),
    TableSpec("coach_message_reports"),
    TableSpec("notification_log"),
    TableSpec("push_tokens", transform=_mask_push_token),
    TableSpec(
        "oauth_tokens",
        # Which services are connected, never the tokens/keys/sessions themselves.
        select="id,athlete_id,provider,external_user_id,expires_at,created_at,updated_at,last_synced_on",
    ),
    TableSpec("premium_requests", key="user_id"),
    TableSpec("history_import_jobs"),
    TableSpec("mcp_connection_settings", key="user_id"),
    TableSpec("subscriptions", key="user_id"),
    TableSpec("account_export_jobs", key="user_id"),
)

EXPORTED_TABLES = tuple(t.name for t in _TABLES)
EXCLUDED_TABLES = ("messaging_events",)

# Columns never written, whatever table they turn up in (defense in depth if a later
# migration adds a secret to a table exported with select="*").
_SECRET_COLUMNS = frozenset({
    "access_token", "refresh_token", "api_key", "password", "session", "session_data",
    "client_secret", "embedding",
})


# Third parties (WA MHMDA RCW 19.373.020(1)(a)(iv)/(b)(iii): the list of third parties
# consumer health data was shared with). "applies" is filled per account where the
# database tells us; True means it applies to every account.
def recipients_for(providers: set[str], has_push: bool, marketing_opt_in: bool) -> list[dict]:
    def _p(name: str) -> bool:
        return name in providers

    return [
        {
            "name": "WHOOP, Inc.",
            "role": "Connected service you linked (data source)",
            "data": "WHOOP sends us your recoveries, sleep, workouts and heart-rate data. "
                    "We send WHOOP only the OAuth credentials it issued (to fetch data or revoke access).",
            "applies": _p("whoop"),
        },
        {
            "name": "Garmin Ltd.",
            "role": "Connected service you linked (data source)",
            "data": "Garmin sends us your activities, daily health summaries, sleep and heart-rate data. "
                    "We send Garmin only what it needs to authorize and deliver that data.",
            "applies": _p("garmin"),
        },
        {
            "name": "Intervals.icu",
            "role": "Connected service you linked (data source)",
            "data": "Intervals.icu sends us your activities and wellness data using the API key you gave us.",
            "applies": _p("intervals_icu") or _p("intervals"),
        },
        {
            "name": "Strava, Inc.",
            "role": "Former connected service (disabled; Strava-sourced data is purged)",
            "data": "Strava sent us activities while connected. The connection is turned off.",
            "applies": _p("strava"),
        },
        {
            "name": "Stripe, Inc.",
            "role": "Payment processor for web subscriptions",
            "data": "Your email address, billing address and payment details (entered on Stripe's own page; "
                    "we never see your card number), and your subscription status.",
            "applies": _p("stripe"),
        },
        {
            "name": "Apple Inc. (App Store)",
            "role": "Sells and bills in-app subscriptions on iPhone (merchant of record)",
            "data": "Apple handles your payment and Apple ID itself. We receive only Apple's signed record of the "
                    "subscription (product, dates, price, status) tagged with your account id.",
            "applies": _p("apple_iap"),
        },
        {
            "name": "Resend (Resend, Inc.)",
            "role": "Email delivery service provider",
            "data": "Your email address and the content of service emails (sign-in codes, account notices)"
                    + ("; your email address on our marketing list, because you opted in." if marketing_opt_in else "."),
            "applies": True,
        },
        {
            "name": "Google Firebase Cloud Messaging",
            "role": "Push notification delivery service provider",
            "data": "Your device's push token and the text of each notification (which can mention your training or recovery).",
            "applies": has_push,
        },
        {
            "name": "Apple Push Notification service",
            "role": "Push notification delivery on iPhone",
            "data": "Your device's push token and the text of each notification.",
            "applies": has_push,
        },
        {
            "name": "Astraphe AI self-hosted AI model",
            "role": "AI coach running on servers the operator controls (not a third party)",
            "data": "Your messages, uploads and the health and training data the coach needs to answer. "
                    "No third-party AI provider receives it.",
            "applies": True,
        },
        {
            "name": "Public web search engines (through self-hosted SearXNG)",
            "role": "Web search the coach can run",
            "data": "The text of a search query the coach writes, with no name or email.",
            "applies": True,
        },
        {
            "name": "Cloudflare, Inc.",
            "role": "Network, TLS and access protection in front of the API",
            "data": "All traffic between the app and our servers passes through it in transit.",
            "applies": True,
        },
        {
            "name": "MCP clients you authorize (e.g. Claude)",
            "role": "AI apps you connect yourself through the OAuth consent screen",
            "data": "What you allowed when you connected it; that provider's terms apply. Revoke it in Settings.",
            "applies": "only if you connected one",
        },
    ]


_README = """Astraphe AI data export
=====================

Created {created} for account {email}.

data/<table>.json    One JSON array per table holding your data. Times are UTC (ISO 8601).
files/               Files stored for you: recorded workout streams (gzip JSON) and photos
                     you attached in coach chats.
account.json         Your sign-in identity (email, account dates, plan).
recipients.json      Third parties that receive or send your data, and what they get.
manifest.json        Row counts, file list, and anything left out.

Not included, on purpose: sign-in tokens, API keys and sessions for connected services
(credentials, not information about you), the numeric search vectors made from your coach
memories (the memory text is included), and your full device push tokens.

Questions, or something you expected is missing: {contact}
"""


class _Budget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def take(self, n: int) -> bool:
        if self.used + n > self.limit:
            return False
        self.used += n
        return True


def _json_default(o: Any) -> Any:
    if isinstance(o, (datetime,)):
        return o.isoformat()
    return str(o)


def _read_page(admin_db: Any, spec: TableSpec, owner: str, offset: int) -> Any:
    """One page, retried once after a short pause (a transient PostgREST error shouldn't
    cost a table)."""
    import time

    for attempt in (0, 1):
        try:
            return (
                admin_db.table(spec.name)
                .select(spec.select)
                .eq(spec.key, owner)
                .order("id")
                .range(offset, offset + spec.page - 1)
                .execute()
            )
        except Exception:  # noqa: BLE001
            if attempt:
                raise
            time.sleep(_RETRY_PAUSE_SECONDS)


def _iter_rows(admin_db: Any, spec: TableSpec, owner: str) -> Iterable[dict]:
    offset = 0
    while True:
        res = _read_page(admin_db, spec, owner, offset)
        rows = getattr(res, "data", None) or []
        for row in rows:
            yield row
        if len(rows) < spec.page:
            return
        offset += spec.page


def _clean(row: dict, spec: TableSpec) -> dict:
    row = {k: v for k, v in row.items() if k not in _SECRET_COLUMNS and k not in spec.drop}
    if spec.transform:
        row = spec.transform(row)
    return row


def _write_table(
    zf: zipfile.ZipFile, admin_db: Any, spec: TableSpec, owner: str, budget: _Budget, omitted: list
) -> int:
    """Stream one table as a JSON array. If reading fails partway (after a retry), the
    array is closed on the rows already written, so the file stays valid JSON, and the
    table is listed in the manifest's `omitted` as incomplete."""
    count = 0
    with zf.open(f"data/{spec.name}.json", "w", force_zip64=True) as out:
        out.write(b"[")
        try:
            for row in _iter_rows(admin_db, spec, owner):
                chunk = (b"," if count else b"") + b"\n" + json.dumps(
                    _clean(row, spec), ensure_ascii=False, default=_json_default
                ).encode("utf-8")
                out.write(chunk)
                budget.used += len(chunk)  # tables always go in; they still count
                count += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("export: reading %s failed after %d rows: %s", spec.name, count, e, exc_info=True)
            omitted.append({
                "table": spec.name,
                "rows_included": count,
                "reason": "couldn't be read completely; try again later",
            })
        out.write(b"\n]\n")
    return count


def _list_objects(bucket: Any, prefix: str, depth: int = 0) -> list[tuple[str, int | None]]:
    """(path, size) for every object under prefix; Storage lists one folder at a time."""
    out: list[tuple[str, int | None]] = []
    offset = 0
    while True:
        items = bucket.list(prefix, {"limit": _STORAGE_PAGE, "offset": offset}) or []
        for item in items:
            name = item.get("name")
            if not name:
                continue
            path = f"{prefix}/{name}"
            if item.get("id") is None:  # a folder
                if depth < _MAX_DEPTH:
                    out.extend(_list_objects(bucket, path, depth + 1))
            else:
                size = (item.get("metadata") or {}).get("size")
                out.append((path, size if isinstance(size, int) else None))
        if len(items) < _STORAGE_PAGE:
            return out
        offset += _STORAGE_PAGE


def _safe_member(bucket_id: str, path: str) -> str | None:
    segs = path.split("/")
    if any(s in ("", ".", "..") or "\\" in s for s in segs):
        return None
    return f"files/{bucket_id}/{path}"


def _write_files(
    zf: zipfile.ZipFile, admin_db: Any, bucket_id: str, prefix: str, budget: _Budget, omitted: list
) -> int:
    written = 0
    try:
        bucket = admin_db.storage.from_(bucket_id)
        objects = _list_objects(bucket, prefix)
    except Exception as e:  # noqa: BLE001
        logger.warning("export: listing %s failed: %s", bucket_id, e, exc_info=True)
        omitted.append({"bucket": bucket_id, "path": prefix, "reason": "storage unavailable; try again later"})
        return 0
    for path, size in objects:
        member = _safe_member(bucket_id, path)
        if member is None:
            continue
        if size is not None and (size > MAX_OBJECT_BYTES or budget.used + size > budget.limit):
            omitted.append({"bucket": bucket_id, "path": path, "reason": "too large for the download"})
            continue
        try:
            data = bucket.download(path)
        except Exception as e:  # noqa: BLE001
            logger.warning("export: download %s/%s failed: %s", bucket_id, path, e)
            omitted.append({"bucket": bucket_id, "path": path, "reason": "couldn't be read; try again later"})
            continue
        if len(data) > MAX_OBJECT_BYTES or not budget.take(len(data)):
            omitted.append({"bucket": bucket_id, "path": path, "reason": "too large for the download"})
            continue
        # Stored files are mostly gzip or images already: storing them saves CPU for nothing lost.
        zf.writestr(member, data, compress_type=zipfile.ZIP_STORED)
        written += 1
    return written


def _account_json(auth_user: Any) -> dict:
    app_meta = getattr(auth_user, "app_metadata", None) or {}
    return {
        "user_id": getattr(auth_user, "id", None),
        "email": getattr(auth_user, "email", None),
        "phone": getattr(auth_user, "phone", None) or None,
        "created_at": getattr(auth_user, "created_at", None),
        "email_confirmed_at": getattr(auth_user, "email_confirmed_at", None),
        "last_sign_in_at": getattr(auth_user, "last_sign_in_at", None),
        "plan": {k: app_meta.get(k) for k in ("tier", "trial_ends_at") if k in app_meta},
        "profile": getattr(auth_user, "user_metadata", None) or {},
    }


def write_export(
    fp: Any,
    admin_db: Any,
    athlete_id: str,
    auth_user: Any,
    *,
    max_bytes: int = MAX_EXPORT_BYTES,
) -> dict:
    """Write the export zip to ``fp`` (any object with write(); it need not seek, so the
    zip can stream to the client while it's built) and return the manifest, the last
    entry. On an error no central directory is written, so a zip cut short fails to
    open rather than looking complete. A table that can't be read is listed in the
    manifest's `omitted` (the rest of the export still goes out); see _write_table."""
    user_id = str(getattr(auth_user, "id", "") or "")
    if not athlete_id or not user_id or "/" in athlete_id or "/" in user_id:
        raise ValueError("bad account ids")
    created = datetime.now(timezone.utc).isoformat()
    budget = _Budget(max_bytes)
    omitted: list[dict] = []
    counts: dict[str, int] = {}
    zf = zipfile.ZipFile(fp, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True)
    try:
        account = _account_json(auth_user)
        zf.writestr(
            "README.txt",
            _README.format(created=created, email=account.get("email") or user_id, contact=PRIVACY_CONTACT),
        )
        zf.writestr("account.json", json.dumps(account, indent=2, default=_json_default))
        for spec in _TABLES:
            owner = user_id if spec.key == "user_id" else athlete_id
            counts[spec.name] = _write_table(zf, admin_db, spec, owner, budget, omitted)

        files = {
            STREAMS_BUCKET: _write_files(zf, admin_db, STREAMS_BUCKET, athlete_id, budget, omitted),
            UPLOADS_BUCKET: _write_files(zf, admin_db, UPLOADS_BUCKET, f"coach/{user_id}", budget, omitted),
        }

        providers, has_push, marketing = _recipient_facts(admin_db, athlete_id, counts)
        if counts.get("subscriptions"):
            providers = set(providers) | _subscription_recipients(admin_db, user_id)
        zf.writestr(
            "recipients.json",
            json.dumps({"recipients": recipients_for(providers, has_push, marketing)}, indent=2),
        )
        manifest = {
            "created_at": created,
            "format": "astraphe-export/1",
            "athlete_id": athlete_id,
            "tables": counts,
            "files": files,
            "omitted": omitted,
            "not_included": {
                "oauth_tokens": "access tokens, refresh tokens, API keys and sessions",
                "coach_memories": "embedding vectors",
                "push_tokens": "all but the last 8 characters of each token",
                "messaging_events": "delivery dedupe keys, not linked to your account",
            },
            "contact": PRIVACY_CONTACT,
        }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
    except BaseException:
        # Don't write a central directory: an export that failed partway must not open
        # as a complete-looking zip. (ZipFile.close returns at once with no fp.)
        zf.fp = None
        raise
    zf.close()
    return manifest


def _subscription_recipients(admin_db: Any, user_id: str) -> set[str]:
    """'stripe' and/or 'apple_iap' for the billing providers this account subscribed through."""
    try:
        res = admin_db.table("subscriptions").select("provider").eq("user_id", user_id).execute()
        names = {str(r.get("provider")) for r in (res.data or [])}
    except Exception:  # noqa: BLE001
        logger.warning("export: subscription providers read failed", exc_info=True)
        return {"stripe", "apple_iap"}
    return {{"stripe": "stripe", "apple": "apple_iap"}[n] for n in names if n in ("stripe", "apple")}


def _recipient_facts(admin_db: Any, athlete_id: str, counts: dict[str, int]) -> tuple[set[str], bool, bool]:
    """Which connections, push tokens and marketing opt-in this account has (re-read
    rather than kept from the export pass, which streams rows straight to disk)."""
    providers: set[str] = set()
    marketing = False
    try:
        res = admin_db.table("oauth_tokens").select("provider").eq("athlete_id", athlete_id).execute()
        providers = {str(r.get("provider")) for r in (res.data or []) if r.get("provider")}
    except Exception:  # noqa: BLE001
        logger.warning("export: provider list read failed", exc_info=True)
    try:
        res = admin_db.table("athletes").select("privacy_settings").eq("id", athlete_id).limit(1).execute()
        row = (res.data or [{}])[0] or {}
        marketing = bool((row.get("privacy_settings") or {}).get("marketing"))
    except Exception:  # noqa: BLE001
        logger.warning("export: privacy settings read failed", exc_info=True)
    return providers, counts.get("push_tokens", 0) > 0, marketing
