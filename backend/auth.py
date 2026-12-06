"""Argon2id account credentials and server-side sessions."""

import hashlib
import os
import secrets
import unicodedata
from functools import cached_property

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from pymysql import IntegrityError


SESSION_COOKIE = "video_session"
SESSION_MAX_AGE = int(os.getenv("SESSION_MAX_AGE_SECONDS", str(7 * 24 * 60 * 60)))
_PASSWORD_MINIMUM = 12
_PASSWORD_MAXIMUM = 256
_DEFAULT_QUOTA = 20 * 1024**3
_PUBLIC_COLUMNS = "id, email, role, quota_bytes"


class InvalidAccount(ValueError):
    """Account registration or bootstrap received invalid settings."""


class AccountExists(ValueError):
    """The normalized account email is already in use."""


def _email(value):
    if not isinstance(value, str):
        raise InvalidAccount("Địa chỉ email không hợp lệ.")
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    local, separator, domain = normalized.partition("@")
    if (
        not separator or not local or not domain or "@" in domain or "." not in domain
        or any(char.isspace() or unicodedata.category(char).startswith("C") for char in normalized)
        or len(normalized.encode("utf-8")) > 254
    ):
        raise InvalidAccount("Địa chỉ email không hợp lệ.")
    return normalized


def _check_password(password):
    if not isinstance(password, str) or not _PASSWORD_MINIMUM <= len(password) <= _PASSWORD_MAXIMUM:
        raise InvalidAccount(f"Mật khẩu cần có từ {_PASSWORD_MINIMUM} đến {_PASSWORD_MAXIMUM} ký tự.")


def _token_hash(token):
    if not isinstance(token, str) or len(token) != 43:
        return None
    try:
        encoded = token.encode("ascii")
    except UnicodeEncodeError:
        return None
    return hashlib.sha256(encoded).digest()


class Auth:
    def __init__(self, store):
        self.store = store
        self.passwords = PasswordHasher()
        self.quota_bytes = int(os.getenv("UPLOAD_QUOTA_BYTES", str(_DEFAULT_QUOTA)))
        if self.quota_bytes <= 0 or SESSION_MAX_AGE <= 0:
            raise ValueError("UPLOAD_QUOTA_BYTES và SESSION_MAX_AGE_SECONDS phải lớn hơn 0.")

    @cached_property
    def _unregistered_password_hash(self):
        return self.passwords.hash(secrets.token_urlsafe(32))

    def _create_user(self, db, address, password_hash, role):
        try:
            cursor = db.execute(
                "INSERT INTO users(email, password_hash, role, quota_bytes) VALUES (%s, %s, %s, %s)",
                (address, password_hash, role, self.quota_bytes),
            )
        except IntegrityError as error:
            if error.args[0] == 1062:
                return None
            raise
        return db.execute(
            f"SELECT {_PUBLIC_COLUMNS} FROM users WHERE id = %s", (cursor.lastrowid,)
        ).fetchone()

    def register(self, email, password):
        address = _email(email)
        _check_password(password)
        password_hash = self.passwords.hash(password)
        with self.store.connect() as db:
            user = self._create_user(db, address, password_hash, "user")
            if user is None:
                raise AccountExists("Địa chỉ email đã được đăng ký.")
            return user

    def bootstrap_admin(self):
        email = os.getenv("ADMIN_EMAIL")
        password = os.getenv("ADMIN_PASSWORD")
        if not email and not password:
            return None
        if not email or not password:
            raise InvalidAccount("Cần thiết lập cả ADMIN_EMAIL và ADMIN_PASSWORD.")
        try:
            address = _email(email)
            _check_password(password)
        except InvalidAccount as error:
            raise InvalidAccount(f"Cấu hình tài khoản quản trị không hợp lệ. {error}") from error

        with self.store.connect() as db:
            user = db.execute(
                f"SELECT {_PUBLIC_COLUMNS} FROM users WHERE email = %s", (address,)
            ).fetchone()
            if user is None:
                user = self._create_user(db, address, self.passwords.hash(password), "admin")
                if user is None:
                    user = db.execute(
                        f"SELECT {_PUBLIC_COLUMNS} FROM users WHERE email = %s", (address,)
                    ).fetchone()
            if user is None or user["role"] != "admin":
                raise InvalidAccount("ADMIN_EMAIL đã thuộc về một tài khoản thường.")
            return user

    def login(self, email, password):
        try:
            address = _email(email)
            _check_password(password)
        except InvalidAccount:
            return None

        with self.store.connect() as db:
            user = db.execute(
                f"SELECT {_PUBLIC_COLUMNS}, password_hash FROM users WHERE email = %s", (address,)
            ).fetchone()
        if user is None:
            password_hash = self._unregistered_password_hash
        else:
            password_hash = user.pop("password_hash")
        try:
            valid = self.passwords.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return None
        if not valid or user is None:
            return None

        token = secrets.token_urlsafe(32)
        replacement = self.passwords.hash(password) if self.passwords.check_needs_rehash(password_hash) else None
        with self.store.connect() as db:
            if replacement:
                db.execute(
                    "UPDATE users SET password_hash = %s WHERE id = %s AND password_hash = %s",
                    (replacement, user["id"], password_hash),
                )
            db.execute("DELETE FROM sessions WHERE expires_at <= NOW(6)")
            db.execute(
                """INSERT INTO sessions(token_hash, user_id, expires_at)
                   VALUES (%s, %s, TIMESTAMPADD(SECOND, %s, NOW(6)))""",
                (_token_hash(token), user["id"], SESSION_MAX_AGE),
            )
        return user, token

    def authenticate(self, token):
        digest = _token_hash(token)
        if digest is None:
            return None
        with self.store.connect() as db:
            return db.execute(
                """SELECT u.id, u.email, u.role, u.quota_bytes
                   FROM sessions s JOIN users u ON u.id = s.user_id
                   WHERE s.token_hash = %s AND s.expires_at > NOW(6)""",
                (digest,),
            ).fetchone()

    def logout(self, token):
        digest = _token_hash(token)
        if digest is not None:
            with self.store.connect() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = %s", (digest,))
