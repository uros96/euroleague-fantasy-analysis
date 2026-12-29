"""Single-password login, for a service reachable from the internet.

The password is in the ``ELF_PASSWORD`` variable. Without it there is no login and the service
listens locally only.
"""

import hashlib
import hmac
import os
import secrets
import sqlite3
import time

from .db import get_meta, set_meta

COOKIE = "elf_session"
LIFETIME = 60 * 24 * 3600
MAX_FAILURES = 5
WINDOW = 60.0
MIN_LENGTH = 12

_failures: list[float] = []


def password() -> str:
    """Configured password, or an empty string."""
    return os.environ.get("ELF_PASSWORD", "")


def check_config() -> None:
    """Refuse to run a public service without a strong password.

    Raises
    ------
    RuntimeError
        When ``ELF_HOST`` is set but the password is missing or too short.
    """
    if os.environ.get("ELF_HOST") and len(password()) < MIN_LENGTH:
        raise RuntimeError(f"ELF_HOST requires ELF_PASSWORD with at least {MIN_LENGTH} characters.")


def _sign(con: sqlite3.Connection, expires: str) -> str:
    secret = get_meta(con, "session_secret")
    if not secret:
        secret = secrets.token_hex(32)
        set_meta(con, "session_secret", secret)
    # The password is part of the key, so changing it logs out every device.
    return hmac.new(f"{secret}{password()}".encode(), expires.encode(), hashlib.sha256).hexdigest()


def new_session(con: sqlite3.Connection) -> str:
    """Signed cookie value."""
    expires = str(int(time.time()) + LIFETIME)
    return f"{expires}.{_sign(con, expires)}"


def valid_session(con: sqlite3.Connection, cookie: str) -> bool:
    """Whether the cookie is valid and has not expired."""
    expires, _, signature = cookie.partition(".")
    if not (expires.isascii() and expires.isdigit()) or not signature.isascii():
        return False
    return hmac.compare_digest(signature, _sign(con, expires)) and int(expires) > time.time()


def blocked() -> bool:
    """Too many wrong attempts in the last minute."""
    now = time.monotonic()
    _failures[:] = [t for t in _failures if now - t < WINDOW]
    return len(_failures) >= MAX_FAILURES


def check_password(attempt: str) -> bool:
    """Compare the password and record a failure."""
    ok = bool(password()) and hmac.compare_digest(attempt.encode(), password().encode())
    if not ok:
        _failures.append(time.monotonic())
    return ok
