"""Private SQLite accounts and Argon2id password verification."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import stat
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, VerifyMismatchError

if TYPE_CHECKING:
    from app.config import Settings


class AuthUnavailable(Exception):
    """Authentication storage is unavailable."""


OWNER_ID_PATTERN = re.compile(r"[0-9a-f]{64}", re.ASCII)
_USERNAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}", re.ASCII)


def normalize_username(username: str) -> str:
    return unicodedata.normalize("NFKC", username).strip().casefold()


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    username: str
    email: str
    password_hash: str = field(repr=False)
    auth_version: int
    active: bool


def _account(row: sqlite3.Row | None) -> AuthUser | None:
    if row is None:
        return None
    return AuthUser(
        user_id=row["user_id"],
        username=row["username"],
        email=row["email"],
        password_hash=row["password_hash"],
        auth_version=row["auth_version"],
        active=bool(row["active"]),
    )


class UserStore:
    def __init__(self, config: Settings) -> None:
        self._path = Path(config.auth_db_path).absolute()
        self._password_min = config.auth_password_min_length
        self._password_max = config.auth_password_max_length
        self._hasher = PasswordHasher(
            time_cost=config.auth_argon2_time_cost,
            memory_cost=config.auth_argon2_memory_kib,
            parallelism=config.auth_argon2_parallelism,
        )
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(
                self._path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
            )
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise AuthUnavailable("Accounts database is unavailable")
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(32))
        except (OSError, Argon2Error):
            raise AuthUnavailable("Accounts database is unavailable") from None

        with self._database() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_users (
                    user_id TEXT PRIMARY KEY NOT NULL,
                    username TEXT NOT NULL UNIQUE,
                    email TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    auth_version INTEGER NOT NULL CHECK (auth_version > 0),
                    active INTEGER NOT NULL CHECK (active IN (0, 1))
                )
                """
            )

    @contextmanager
    def _database(self):
        try:
            db = sqlite3.connect(f"{self._path.as_uri()}?mode=rw", uri=True)
            try:
                db.row_factory = sqlite3.Row
                with db:
                    yield db
            finally:
                db.close()
        except sqlite3.Error:
            raise AuthUnavailable("Accounts database is unavailable") from None

    def _hash_password(self, password: str) -> str:
        if not self._password_min <= len(password) <= self._password_max:
            raise ValueError(
                f"Password must be {self._password_min} to {self._password_max} characters"
            )
        try:
            return self._hasher.hash(password)
        except UnicodeEncodeError:
            raise ValueError("Password contains invalid Unicode") from None
        except Argon2Error:
            raise AuthUnavailable("Password hashing is unavailable") from None

    def create(
        self, username: str, password: str, *, email: str = "", user_id: str | None = None
    ) -> AuthUser:
        username = normalize_username(username)
        if not _USERNAME_PATTERN.fullmatch(username):
            raise ValueError("Username must be 1 to 64 letters, digits, or ._- and start with a letter or digit")
        if user_id is None:
            user_id = secrets.token_hex(32)
        elif not OWNER_ID_PATTERN.fullmatch(user_id):
            raise ValueError("Owner ID must be 64 lowercase hexadecimal characters")
        email = email.strip()
        if len(email) > 254 or any(not character.isprintable() for character in email):
            raise ValueError("Invalid email")

        encoded = self._hash_password(password)
        with self._database() as db:
            try:
                db.execute(
                    """
                    INSERT INTO auth_users (user_id, username, email, password_hash, auth_version, active)
                    VALUES (?, ?, ?, ?, 1, 1)
                    """,
                    (user_id, username, email, encoded),
                )
            except sqlite3.IntegrityError:
                raise ValueError("Username or owner ID already exists") from None

        return AuthUser(user_id, username, email, encoded, 1, True)

    def authenticate(self, username: str, password: str) -> AuthUser | None:
        if len(password) > self._password_max:
            return None
        with self._database() as db:
            row = db.execute(
                "SELECT * FROM auth_users WHERE username = ?", (normalize_username(username),)
            ).fetchone()
        account = _account(row)
        encoded = account.password_hash if account and account.active else self._dummy_hash
        try:
            self._hasher.verify(encoded, password)
        except (VerifyMismatchError, UnicodeEncodeError):
            return None
        except (Argon2Error, ValueError):
            raise AuthUnavailable("Password verification is unavailable") from None
        return account if account and account.active else None

    def get(self, user_id: str) -> AuthUser | None:
        with self._database() as db:
            row = db.execute("SELECT * FROM auth_users WHERE user_id = ?", (user_id,)).fetchone()
        return _account(row)

    def set_password(self, username: str, password: str) -> AuthUser:
        username = normalize_username(username)
        encoded = self._hash_password(password)
        with self._database() as db:
            result = db.execute(
                """
                UPDATE auth_users SET password_hash = ?, auth_version = auth_version + 1
                WHERE username = ?
                """,
                (encoded, username),
            )
            if result.rowcount == 0:
                raise ValueError("Account does not exist")
            row = db.execute("SELECT * FROM auth_users WHERE username = ?", (username,)).fetchone()
            account = _account(row)
            assert account is not None
        return account
