"""Password hashing with scrypt (standard library).

Format: scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>
"""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass

DEFAULT_N, DEFAULT_R, DEFAULT_P = 2**15, 8, 1  # about 32 MiB and ~100 ms per check
DKLEN = 32


@dataclass(frozen=True)
class PasswordHash:
    n: int
    r: int
    p: int
    salt: bytes
    digest: bytes


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, maxmem=2 * 128 * n * r * p + 2**20, dklen=DKLEN
    )


def hash_password(password: str, *, n: int = DEFAULT_N, r: int = DEFAULT_R, p: int = DEFAULT_P) -> str:
    if not password:
        raise ValueError("empty password")
    salt = secrets.token_bytes(16)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(_derive(password, salt, n, r, p))}"


def parse_hash(text: str) -> PasswordHash:
    parts = text.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("APP_PASSWORD_HASH must look like scrypt$n$r$p$salt$hash (python -m app.cli hash-password)")
    try:
        n, r, p = (int(x) for x in parts[1:4])
        salt, digest = _unb64(parts[4]), _unb64(parts[5])
    except ValueError:
        raise ValueError("APP_PASSWORD_HASH is malformed") from None
    if n < 2 or n & (n - 1) or r < 1 or p < 1 or len(salt) < 8 or len(digest) != DKLEN:
        raise ValueError("APP_PASSWORD_HASH has invalid parameters")
    return PasswordHash(n, r, p, salt, digest)


def verify_password(password: str, stored: str) -> bool:
    h = parse_hash(stored)
    return hmac.compare_digest(_derive(password, h.salt, h.n, h.r, h.p), h.digest)
