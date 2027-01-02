#!/usr/bin/env python3
"""List or revoke the Apple Development certificates that CI creates.

Each TestFlight run in .github/workflows/ios.yml archives on a fresh runner with
-allowProvisioningUpdates, so Xcode creates a new "Apple Development: Created via API"
certificate whose private key is gone when the runner ends. The account allows only a
handful, so after about ten runs archiving fails with "Your account has reached the maximum
number of certificates". The workflow snapshots the certificates before archiving and revokes
the new ones afterwards.

Usage (env: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_PATH):
    asc_dev_certs.py snapshot FILE   write the ids of the current development certificates
    asc_dev_certs.py revoke-new FILE revoke development certificates created via API that
                                     are not in FILE

Standard library plus the openssl CLI only, so it runs on a bare macOS runner.
"""
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = "https://api.appstoreconnect.apple.com/v1"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _der_to_raw(sig: bytes) -> bytes:
    """ECDSA DER signature (SEQUENCE of two INTEGERs) to the 64-byte r||s JWS form."""
    if sig[0] != 0x30:
        raise ValueError("not a DER signature")
    i = 2 if sig[1] < 0x80 else 2 + (sig[1] & 0x7F)
    out = b""
    for _ in range(2):
        if sig[i] != 0x02:
            raise ValueError("bad DER integer")
        n = sig[i + 1]
        val = sig[i + 2 : i + 2 + n].lstrip(b"\x00")
        out += val.rjust(32, b"\x00")
        i += 2 + n
    return out


def token() -> str:
    key_id, issuer, key_path = (os.environ[k] for k in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_PATH"))
    now = int(time.time())
    header = _b64(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}).encode())
    claims = _b64(json.dumps({"iss": issuer, "iat": now, "exp": now + 600, "aud": "appstoreconnect-v1"}).encode())
    signing_input = f"{header}.{claims}".encode()
    der = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", key_path], input=signing_input, capture_output=True, check=True
    ).stdout
    return f"{header}.{claims}.{_b64(_der_to_raw(der))}"


def call(method: str, path: str) -> dict:
    req = urllib.request.Request(API + path, method=method, headers={"Authorization": f"Bearer {token()}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
    return json.loads(body) if body else {}


def dev_certs() -> list[dict]:
    data = call("GET", "/certificates?filter[certificateType]=DEVELOPMENT&limit=200")["data"]
    return [{"id": c["id"], "name": c["attributes"].get("name") or ""} for c in data]


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("snapshot", "revoke-new"):
        print(__doc__, file=sys.stderr)
        return 2
    cmd, path = sys.argv[1], sys.argv[2]
    certs = dev_certs()
    if cmd == "snapshot":
        with open(path, "w") as f:
            json.dump([c["id"] for c in certs], f)
        print(f"{len(certs)} development certificate(s) before the archive")
        return 0
    try:
        with open(path) as f:
            before = set(json.load(f))
    except FileNotFoundError:
        # No snapshot means the run failed before archiving, so it created nothing.
        print("no snapshot; nothing to revoke")
        return 0
    new = [c for c in certs if c["id"] not in before and "Created via API" in c["name"]]
    failed = 0
    for c in new:
        try:
            call("DELETE", f"/certificates/{c['id']}")
            print(f"revoked {c['id']} ({c['name']})")
        except urllib.error.HTTPError as e:
            failed += 1
            print(f"::warning::could not revoke {c['id']}: HTTP {e.code}")
    if not new:
        print("no new development certificates")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
