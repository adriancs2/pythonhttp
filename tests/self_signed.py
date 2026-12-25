"""Pure-Python throwaway self-signed EC P-256 certificate generator for TLS tests (zero dependencies)."""

from __future__ import annotations

import base64
import hashlib
import os
from datetime import datetime, timedelta, timezone

# NIST P-256 (secp256r1) parameters
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _point_add(p1: tuple[int, int] | None, p2: tuple[int, int] | None) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _scalar_mult(k: int, point: tuple[int, int]) -> tuple[int, int]:
    result: tuple[int, int] | None = None
    addend: tuple[int, int] | None = point
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    assert result is not None
    return result


def _der(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    n = len(body)
    if n < 128:
        length = bytes([n])
    elif n < 256:
        length = bytes([0x81, n])
    else:
        length = bytes([0x82, n >> 8, n & 0xFF])
    return bytes([tag]) + length + body


def _der_int(value: int) -> bytes:
    b = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return _der(0x02, b)


def _pem(label: str, der_bytes: bytes) -> str:
    b64 = base64.b64encode(der_bytes).decode("ascii")
    lines = "\n".join(b64[i : i + 64] for i in range(0, len(b64), 64))
    return f"-----BEGIN {label}-----\n{lines}\n-----END {label}-----\n"


def _ecdsa_sign_sha256(priv_d: int, data: bytes) -> bytes:
    z = int.from_bytes(hashlib.sha256(data).digest(), "big")
    while True:
        k = int.from_bytes(os.urandom(32), "big") % (_N - 1) + 1
        rx, _ = _scalar_mult(k, _G)
        r = rx % _N
        if r == 0:
            continue
        s = (pow(k, -1, _N) * (z + r * priv_d)) % _N
        if s == 0:
            continue
        return _der(0x30, _der_int(r), _der_int(s))


def generate_self_signed_pem(common_name: str = "localhost") -> tuple[str, str]:
    """Returns (cert_pem, key_pem) for a fresh EC P-256 self-signed X.509 v3 certificate."""
    d = int.from_bytes(os.urandom(32), "big") % (_N - 1) + 1
    qx, qy = _scalar_mult(d, _G)
    pub_uncompressed = b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")

    oid_ec_pub = bytes.fromhex("06072a8648ce3d0201")  # 1.2.840.10045.2.1
    oid_p256 = bytes.fromhex("06082a8648ce3d030107")  # 1.2.840.10045.3.1.7
    ecdsa_sha256 = bytes.fromhex("300a06082a8648ce3d040302")  # 1.2.840.10045.4.3.2
    oid_cn = bytes.fromhex("0603550403")  # 2.5.4.3

    # PKCS#8 EC private key
    ec_priv = _der(
        0x30,
        _der_int(1),
        _der(0x04, d.to_bytes(32, "big")),
        _der(0xA1, _der(0x03, b"\x00" + pub_uncompressed)),
    )
    pkcs8 = _der(0x30, _der_int(0), _der(0x30, oid_ec_pub, oid_p256), _der(0x04, ec_priv))
    key_pem = _pem("PRIVATE KEY", pkcs8)

    # X.509 v3 certificate
    spki = _der(0x30, _der(0x30, oid_ec_pub, oid_p256), _der(0x03, b"\x00" + pub_uncompressed))
    name = _der(0x30, _der(0x31, _der(0x30, oid_cn, _der(0x0C, common_name.encode("utf-8")))))
    now = datetime.now(timezone.utc)
    not_before = (now - timedelta(days=1)).strftime("%y%m%d%H%M%SZ").encode("ascii")
    not_after = (now + timedelta(days=1)).strftime("%y%m%d%H%M%SZ").encode("ascii")
    serial = int.from_bytes(b"\x01" + os.urandom(8), "big")

    tbs = _der(
        0x30,
        _der(0xA0, _der_int(2)),  # v3
        _der_int(serial),
        ecdsa_sha256,
        name,
        _der(0x30, _der(0x17, not_before), _der(0x17, not_after)),
        name,
        spki,
    )
    sig = _ecdsa_sign_sha256(d, tbs)
    cert_der = _der(0x30, tbs, ecdsa_sha256, _der(0x03, b"\x00" + sig))
    cert_pem = _pem("CERTIFICATE", cert_der)
    return cert_pem, key_pem
