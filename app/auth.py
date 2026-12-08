"""Account authentication: username + hashed password stored in SQLite."""

import asyncio
import base64
import hashlib
import hmac
import os
import re

from fastapi import HTTPException
from starlette.requests import Request

from app import db

# PBKDF2-HMAC-SHA256 (stdlib only, no extra dependency).
ITERATIONS = 300_000
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200

# Usernames that would be confusing as display names.
RESERVED_NAMES = {"admin", "root", "system", "golpoghor", "support", "moderator"}


# ---------------- Password hashing ----------------


def hash_password(password: str) -> str:
    """Return 'pbkdf2_sha256$iterations$salt$hash' for storage."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        ITERATIONS,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check of a password against a stored hash."""
    try:
        scheme, iterations, salt_b64, hash_b64 = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations)
        )
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


# ---------------- Validation ----------------


def validate_username(username: str) -> str | None:
    """Return an error message, or None when the username is acceptable."""
    if not isinstance(username, str):
        return "Enter a username."
    username = username.strip()
    if not username:
        return "Enter a username."
    if not USERNAME_RE.match(username):
        return "Usernames are 3–20 characters: letters, numbers, dot, dash or underscore."
    if username.lower() in RESERVED_NAMES:
        return "That username is reserved."
    return None


def validate_password(password: str, confirm: str | None = None) -> str | None:
    """Return an error message, or None when the password is acceptable."""
    if not isinstance(password, str) or not password:
        return "Enter a password."
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Passwords must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return "That password is too long."
    if confirm is not None and password != confirm:
        return "Passwords do not match."
    return None


# ---------------- Account operations ----------------


def _register_sync(username: str, password: str) -> dict:
    row = db.create_user(username, hash_password(password))
    return build_user(row)


async def register(username: str, password: str) -> dict:
    """Create an account and return its session record.

    Raises ValueError with a user-facing message if the username is taken.
    Hashing is CPU-heavy, so it runs off the event loop.
    """
    return await asyncio.to_thread(_register_sync, username, password)


def _authenticate_sync(username: str, password: str) -> dict | None:
    row = db.get_user(username)
    if not row:
        # Hash anyway so a missing account is not faster than a wrong password.
        verify_password(password, hash_password("placeholder"))
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return build_user(row)


async def authenticate(username: str, password: str) -> dict | None:
    """Return the session record for valid credentials, else None."""
    return await asyncio.to_thread(_authenticate_sync, username, password)


def build_user(row) -> dict:
    """Build the session user record from a database row."""
    name = str(row["username"])[:100]
    return {
        "sub": str(row["id"]),
        "name": name,
        "email": "",
        # No profile pictures — the mascot avatar is used instead.
        "picture": "",
    }


# ---------------- Session helpers ----------------


def get_current_user(request: Request) -> dict | None:
    """Return user dict from session, or None if not logged in."""
    return request.session.get("user")


def require_user(request: Request) -> dict:
    """Return user dict or raise 401."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    return user
