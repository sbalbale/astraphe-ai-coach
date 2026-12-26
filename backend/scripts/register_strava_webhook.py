"""Re-register the Strava push subscription to match backend/.env.

The callback is {APP_BASE_URL}{API_PREFIX}/sync/strava/webhook/{STRAVA_WEBHOOK_PATH_SECRET}
(or the legacy secret-less path when no secret is set). The values in backend/.env must
match the *deployed* backend: Strava verifies the new callback against it.

Strava allows one subscription per app, so the old one has to be deleted before the new
one is registered. The script first checks that the deployed backend answers the
verification request on the new callback, and stops if it doesn't. Strava can still reject
the registration after the delete (callback domain not allowed for the app, a transient
5xx); then the script tries to re-register the old callback and says which state it left.

Afterwards, copy the printed STRAVA_WEBHOOK_SUBSCRIPTION_ID to the deployed env and
redeploy: until then the backend drops events from the new subscription (the startup
backfill on that redeploy picks up the gap).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import httpx

PUSH_SUBS_URL = "https://www.strava.com/api/v3/push_subscriptions"
SECRET_PLACEHOLDER = "<STRAVA_WEBHOOK_PATH_SECRET>"
MARKER = "/sync/strava/webhook/"

env_path = Path(__file__).resolve().parents[1] / ".env"
text = ""  # backend/.env, read by main() (not at import, so tests can import this module)


def get(key: str, *, required: bool = True) -> str:
    m = re.search(rf'^{key}="([^"]*)"', text, re.M)
    if not m:
        m = re.search(rf"^{key}=([^\s#]+)", text, re.M)
    if not m:
        if required:
            print(f"Missing {key} in .env", file=sys.stderr)
            sys.exit(1)
        return ""
    return m.group(1).strip()


def shown(url: str | None, path_secret: str) -> str:
    """``url`` with its secret path segment hidden; never print the secret."""
    url = url or ""
    idx = url.find(MARKER)
    if idx == -1:
        return url
    start = idx + len(MARKER)
    end = len(url)
    for sep in ("/", "?", "#"):
        pos = url.find(sep, start)
        if pos != -1:
            end = min(end, pos)
    if start == end:
        return url
    label = SECRET_PLACEHOLDER if path_secret and url[start:end] == path_secret else "<redacted>"
    return url[:start] + label + url[end:]


def preflight(client: httpx.Client, callback: str, verify: str, path_secret: str) -> bool:
    """True when the deployed backend answers Strava's verification on ``callback``."""
    try:
        r = client.get(
            callback,
            params={"hub.mode": "subscribe", "hub.verify_token": verify, "hub.challenge": "preflight"},
        )
    except httpx.HTTPError as e:
        print(f"Preflight to {shown(callback, path_secret)} failed: {type(e).__name__}", file=sys.stderr)
        return False
    if r.status_code != 200:
        print(f"Preflight to {shown(callback, path_secret)} got status {r.status_code}", file=sys.stderr)
        return False
    try:
        ok = r.json().get("hub.challenge") == "preflight"
    except ValueError:
        ok = False
    if not ok:
        print(f"Preflight to {shown(callback, path_secret)} did not echo the challenge", file=sys.stderr)
    return ok


def _register(client: httpx.Client, callback: str, cid: str, secret: str, verify: str) -> httpx.Response:
    return client.post(
        PUSH_SUBS_URL,
        data={"client_id": cid, "client_secret": secret, "callback_url": callback, "verify_token": verify},
    )


def replace_subscription(
    client: httpx.Client,
    subs: list[dict],
    callback: str,
    cid: str,
    secret: str,
    verify: str,
    path_secret: str,
):
    """Delete ``subs`` and register ``callback``; returns the new subscription id.

    Strava allows one subscription per app, so this can't be atomic. If registering the new
    callback fails after the delete, it tries to re-register the old callback and exits 1
    either way, saying whether the old subscription was restored or nothing is registered.
    Only status codes and redacted URLs are printed.
    """
    old_callbacks = [s.get("callback_url") for s in subs if s.get("callback_url")]
    deleted: list[str] = []
    for s in subs:
        sid = s["id"]
        del_r = client.delete(f"{PUSH_SUBS_URL}/{sid}", params={"client_id": cid, "client_secret": secret})
        print(f"Deleted subscription {sid}: {del_r.status_code}")
        if del_r.status_code < 400 and s.get("callback_url"):
            deleted.append(s["callback_url"])

    print(f"\nRegistering: {shown(callback, path_secret)}")
    try:
        post_r = _register(client, callback, cid, secret, verify)
        status = post_r.status_code
    except httpx.HTTPError as e:
        post_r, status = None, type(e).__name__
    if post_r is not None and post_r.status_code < 400:
        new_id = post_r.json().get("id")
        print(f"Registered subscription id={new_id}")
        return new_id

    print(f"Register failed: status {status}", file=sys.stderr)
    if not deleted:
        if old_callbacks:
            print(
                "The old subscription was not deleted, so it is still registered. Nothing changed; "
                "fix the cause and re-run.",
                file=sys.stderr,
            )
        else:
            print("STATE: no Strava subscription is registered. Fix the cause and re-run.", file=sys.stderr)
        sys.exit(1)

    old = deleted[0]
    print(f"Trying to restore the old subscription: {shown(old, path_secret)}", file=sys.stderr)
    try:
        restore_r = _register(client, old, cid, secret, verify)
        restore_status = restore_r.status_code
    except httpx.HTTPError as e:
        restore_r, restore_status = None, type(e).__name__
    if restore_r is not None and restore_r.status_code < 400:
        try:
            restored_id = restore_r.json().get("id")
        except ValueError:
            restored_id = None
        print(
            f"STATE: restored the old subscription (id={restored_id}) at {shown(old, path_secret)}. "
            "The new callback is NOT registered. If the id changed, update STRAVA_WEBHOOK_SUBSCRIPTION_ID "
            "in the deployed env. Fix the cause (e.g. the Strava app's callback domain) and re-run.",
            file=sys.stderr,
        )
    else:
        # Expected when the deployed backend no longer serves the old callback (e.g. the
        # path secret is already set, so the legacy route is a 404).
        print(
            f"Restore failed: status {restore_status}.\n"
            "STATE: NO Strava subscription is registered; no webhook events will arrive. "
            "Fix the cause and re-run this script.",
            file=sys.stderr,
        )
    sys.exit(1)


def main() -> None:
    global text
    text = env_path.read_text(encoding="utf-8")
    cid = get("STRAVA_CLIENT_ID")
    secret = get("STRAVA_CLIENT_SECRET")
    verify = get("STRAVA_WEBHOOK_VERIFY_TOKEN")
    if not verify:
        print("STRAVA_WEBHOOK_VERIFY_TOKEN is empty; the backend rejects verification without it", file=sys.stderr)
        sys.exit(1)
    path_secret = get("STRAVA_WEBHOOK_PATH_SECRET", required=False)
    if not path_secret:
        print(
            "WARNING: STRAVA_WEBHOOK_PATH_SECRET is not set; registering the legacy secret-less callback.\n"
            'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"',
            file=sys.stderr,
        )
    base = get("APP_BASE_URL").rstrip("/")
    prefix = (get("API_PREFIX", required=False) or "/v1").rstrip("/")
    callback = f"{base}{prefix}/sync/strava/webhook"
    if path_secret:
        callback = f"{callback}/{path_secret}"

    with httpx.Client(timeout=30.0) as client:
        list_r = client.get(PUSH_SUBS_URL, params={"client_id": cid, "client_secret": secret})
        if list_r.status_code >= 400:
            # Not raise_for_status(): its message includes the URL, client_secret and all.
            print(f"Listing subscriptions failed: status {list_r.status_code}", file=sys.stderr)
            sys.exit(1)
        subs = list_r.json()
        print("Existing subscriptions:")
        for s in subs:
            print(f"  id={s['id']} callback={shown(s.get('callback_url'), path_secret)}")

        for s in subs:
            if s.get("callback_url") == callback:
                print(f"\nAlready registered: {shown(callback, path_secret)} (id={s['id']})")
                print(f"STRAVA_WEBHOOK_SUBSCRIPTION_ID={s['id']}")
                return

        # Strava verifies via GET hub.challenge, so the deployed backend must already serve
        # this callback (same STRAVA_WEBHOOK_PATH_SECRET and verify token) before we delete
        # the only subscription the app is allowed.
        print(f"\nChecking the backend answers on {shown(callback, path_secret)} ...")
        if not preflight(client, callback, verify, path_secret):
            print(
                "Not deleting anything. Deploy the backend with the same STRAVA_WEBHOOK_PATH_SECRET "
                "and STRAVA_WEBHOOK_VERIFY_TOKEN as backend/.env, then re-run.",
                file=sys.stderr,
            )
            sys.exit(1)

        new_id = replace_subscription(client, subs, callback, cid, secret, verify, path_secret)
        if new_id is not None:
            env_text = text
            if re.search(r"^STRAVA_WEBHOOK_SUBSCRIPTION_ID=", env_text, re.M):
                env_text = re.sub(
                    r"^STRAVA_WEBHOOK_SUBSCRIPTION_ID=.*$",
                    f"STRAVA_WEBHOOK_SUBSCRIPTION_ID={new_id}",
                    env_text,
                    count=1,
                    flags=re.M,
                )
            else:
                env_text = env_text.rstrip() + f"\nSTRAVA_WEBHOOK_SUBSCRIPTION_ID={new_id}\n"
            env_path.write_text(env_text, encoding="utf-8")
            print(f"Updated {env_path.name}: STRAVA_WEBHOOK_SUBSCRIPTION_ID={new_id}")
            print(
                "Now set STRAVA_WEBHOOK_SUBSCRIPTION_ID in the deployed env and redeploy; "
                "until then the backend drops this subscription's events."
            )


if __name__ == "__main__":
    main()
