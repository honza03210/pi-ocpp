"""Web accounts besides the one in /etc/ocpp-server.env (UI_USER / UI_PASSWORD).

Every account has full control, like the main one. Passwords are stored as
PBKDF2-SHA256 hashes. A Pi needs a noticeable part of a second per hash and the
page asks every 3 seconds, so a login that checked out is remembered in memory
for a few minutes (keyed by a hash of name and password, never the password).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

ITERATIONS = 120_000
CACHE_S = 300.0
NAME = re.compile(r"^[\w.@+-]{1,32}$")
MIN_PASSWORD = 8


def check_name(name) -> str:
    if not isinstance(name, str) or not NAME.match(name.strip()):
        raise ValueError("a name is 1-32 letters, digits or . @ + - _")
    return name.strip()


def check_password(password) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD or len(password) > 200:
        raise ValueError(f"a password needs at least {MIN_PASSWORD} characters")
    return password


def hash_password(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> tuple[bytes, bytes, int]:
    salt = salt or secrets.token_bytes(16)
    return salt, hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations), iterations


class Logins:
    """Checks a name and password against the stored accounts, with the cache."""

    def __init__(self):
        self._ok: dict[bytes, tuple[str, float]] = {}     # key -> (name, valid until)
        self._secret = secrets.token_bytes(32)            # this process only

    def _key(self, name: str, password: str) -> bytes:
        return hmac.new(self._secret, f"{name}\0{password}".encode(), hashlib.sha256).digest()

    def cached(self, name: str, password: str) -> bool:
        hit = self._ok.get(self._key(name, password))
        return hit is not None and hit[1] > time.monotonic()

    def remember(self, name: str, password: str) -> None:
        now = time.monotonic()
        self._ok = {k: v for k, v in self._ok.items() if v[1] > now}
        self._ok[self._key(name, password)] = (name, now + CACHE_S)

    def forget(self, name: str) -> None:
        """A password changed or the account was removed: check it afresh."""
        self._ok = {k: v for k, v in self._ok.items() if v[0] != name}

    @staticmethod
    def matches(row: dict | None, password: str) -> bool:
        if row is None:
            hash_password(password)      # about the same time for a name that doesn't exist
            return False
        _, digest, _ = hash_password(password, row["salt"], row["iterations"])
        return hmac.compare_digest(digest, row["hash"])
