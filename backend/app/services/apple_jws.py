"""Verify Apple's signed JWS payloads (StoreKit 2 transactions and renewal info, App Store
Server Notifications v2).

Each payload is a compact JWS (ES256) whose header carries an `x5c` chain of three
certificates: the signing leaf, Apple's WWDR intermediate and Apple Root CA - G3. This
does what Apple's own App Store Server Library does (SignedDataVerifier, without the
optional OCSP check):

- the last certificate must be byte-for-byte a trusted root (the bundled Apple Root CA -
  G3 in production; tests pass their own test CA),
- the leaf is signed by the intermediate and the intermediate by the root,
- the intermediate is a CA and carries Apple's WWDR marker OID, the leaf carries Apple's
  App Store receipt-signing marker OID,
- every certificate is valid at the payload's signedDate (as Apple's library does when
  online checks are off), and
- the ES256 signature over header.payload verifies with the leaf's key.

Only the cryptography package (already a dependency) is used.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding

ROOT_DIR = Path(__file__).with_name("apple_certs")
APPLE_ROOT_FILES = ("AppleRootCA-G3.cer",)
APPLE_ROOT_SHA256 = {
    "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179",
}
# Apple's marker extensions (Apple PKI CPS): WWDR intermediate, App Store receipt signing.
OID_WWDR_INTERMEDIATE = x509.ObjectIdentifier("1.2.840.113635.100.6.2.1")
OID_RECEIPT_SIGNING = x509.ObjectIdentifier("1.2.840.113635.100.6.11.1")
MAX_JWS_BYTES = 64 * 1024
_DER = Encoding.DER


class VerificationError(ValueError):
    """The payload is malformed or its signature/chain doesn't verify."""


@lru_cache(maxsize=1)
def apple_roots() -> tuple[x509.Certificate, ...]:
    roots = []
    for name in APPLE_ROOT_FILES:
        der = (ROOT_DIR / name).read_bytes()
        if hashlib.sha256(der).hexdigest() not in APPLE_ROOT_SHA256:
            raise RuntimeError(f"apple_certs/{name} isn't the expected Apple root certificate")
        roots.append(x509.load_der_x509_certificate(der))
    return tuple(roots)


def _b64url(part: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (ValueError, TypeError) as e:
        raise VerificationError("bad base64url") from e


def _json(part: str) -> dict:
    try:
        out = json.loads(_b64url(part))
    except (ValueError, UnicodeDecodeError) as e:
        raise VerificationError("bad JSON") from e
    if not isinstance(out, dict):
        raise VerificationError("not a JSON object")
    return out


def _has_ext(cert: x509.Certificate, oid: x509.ObjectIdentifier) -> bool:
    try:
        cert.extensions.get_extension_for_oid(oid)
        return True
    except x509.ExtensionNotFound:
        return False


def _is_ca(cert: x509.Certificate) -> bool:
    try:
        return bool(cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
    except x509.ExtensionNotFound:
        return False


def _valid_at(cert: x509.Certificate, when: datetime) -> bool:
    return cert.not_valid_before_utc <= when <= cert.not_valid_after_utc


def _signed_at(payload: dict) -> datetime:
    ms = payload.get("signedDate")
    if isinstance(ms, (int, float)) and ms > 0:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return datetime.now(timezone.utc)


def verify_chain(chain: list[x509.Certificate], roots: Iterable[x509.Certificate], when: datetime) -> None:
    if len(chain) != 3:
        raise VerificationError("x5c must hold leaf, intermediate and root")
    leaf, intermediate, root = chain
    trusted = {r.public_bytes(_DER) for r in roots}
    if root.public_bytes(_DER) not in trusted:
        raise VerificationError("chain doesn't end at a trusted Apple root")
    if not _is_ca(intermediate) or not _has_ext(intermediate, OID_WWDR_INTERMEDIATE):
        raise VerificationError("intermediate isn't Apple's WWDR CA")
    if not _has_ext(leaf, OID_RECEIPT_SIGNING):
        raise VerificationError("leaf isn't an App Store signing certificate")
    try:
        intermediate.verify_directly_issued_by(root)
        leaf.verify_directly_issued_by(intermediate)
    except (ValueError, TypeError, InvalidSignature) as e:
        raise VerificationError("certificate chain doesn't verify") from e
    for cert in chain:
        if not _valid_at(cert, when):
            raise VerificationError("certificate not valid at signedDate")


def verify_jws(token: str, roots: Optional[Iterable[x509.Certificate]] = None) -> dict:
    """The verified payload of an Apple-signed compact JWS, or VerificationError."""
    if not isinstance(token, str) or not token or len(token) > MAX_JWS_BYTES:
        raise VerificationError("missing or oversized JWS")
    parts = token.split(".")
    if len(parts) != 3:
        raise VerificationError("not a compact JWS")
    header = _json(parts[0])
    if header.get("alg") != "ES256":
        raise VerificationError("unexpected alg")
    x5c = header.get("x5c")
    if not isinstance(x5c, list) or not all(isinstance(c, str) for c in x5c):
        raise VerificationError("missing x5c")
    try:
        chain = [x509.load_der_x509_certificate(base64.b64decode(c, validate=True)) for c in x5c]
    except (ValueError, TypeError) as e:
        raise VerificationError("bad certificate in x5c") from e
    payload = _json(parts[1])
    verify_chain(chain, apple_roots() if roots is None else tuple(roots), _signed_at(payload))

    key = chain[0].public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise VerificationError("leaf key isn't P-256")
    sig = _b64url(parts[2])
    if len(sig) != 64:
        raise VerificationError("bad ES256 signature length")
    der_sig = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    try:
        key.verify(der_sig, f"{parts[0]}.{parts[1]}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as e:
        raise VerificationError("signature doesn't verify") from e
    return payload
