"""Password hashing with hashlib.scrypt and a per-user salt.

The stored value is ``scrypt$n$r$p$salt$hash`` with URL-safe base64 for the
salt and digest. Verification uses ``hmac.compare_digest``. The plaintext
password is never stored or logged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

# Interactive login cost. n=2**14 uses about 16 MiB and stays acceptable on
# a serverless request. Tests use the same parameters so a stored hash from
# the CLI verifies in the app.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SALT_BYTES = 16
MIN_PASSWORD_LENGTH = 8
MIN_SIGNUP_PASSWORD_LENGTH = 10
MIN_RESET_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 200


def normalize_email(raw: str) -> str:
    email = raw.strip().lower()
    if not email or "@" not in email or len(email) > 320:
        raise ValueError("email is required")
    local, _, domain = email.partition("@")
    if not local or not domain or "." not in domain or " " in email:
        raise ValueError("email is required")
    return email


def validate_password(password: str) -> str:
    if not isinstance(password, str):
        raise ValueError("password is required")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"password must be at most {MAX_PASSWORD_LENGTH} characters")
    return password


def validate_signup_password(password: str, confirmation: str) -> str:
    """Password rules for a new shop: at least 10 characters, and the confirmation matches."""
    secret = validate_password(password)
    if len(secret) < MIN_SIGNUP_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_SIGNUP_PASSWORD_LENGTH} characters")
    if secret != confirmation:
        raise ValueError("passwords do not match")
    return secret


def validate_reset_password(password: str, confirmation: str) -> str:
    """Password rules for a reset: at least 12 characters, and the confirmation matches."""
    secret = validate_password(password)
    if len(secret) < MIN_RESET_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_RESET_PASSWORD_LENGTH} characters")
    if secret != confirmation:
        raise ValueError("passwords do not match")
    return secret


def hash_password(password: str) -> str:
    secret = validate_password(password)
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return "$".join(
        (
            "scrypt",
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            _b64(salt),
            _b64(digest),
        )
    )


def verify_password(password: str, stored: str) -> bool:
    parsed = _parse(stored)
    if parsed is None:
        return False
    n, r, p, salt, expected = parsed
    try:
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


def _parse(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = _unb64(parts[4])
        digest = _unb64(parts[5])
    except (ValueError, TypeError):
        return None
    if n < 2 or r < 1 or p < 1 or not salt or not digest:
        return None
    return n, r, p, salt, digest


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + padding)
