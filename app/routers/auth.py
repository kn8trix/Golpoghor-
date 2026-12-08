"""Signup, login and logout routes."""

import secrets
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.auth import (
    authenticate,
    build_user,
    get_current_user,
    register,
    validate_password,
    validate_username,
)
from app.config import BASE_URL, TEMPLATES_DIR

router = APIRouter(prefix="/auth", tags=["auth"])
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# ---- Simple per-IP guards ----
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 300
MAX_SIGNUPS = 10
SIGNUP_WINDOW_SECONDS = 3600

_failed: dict[str, list[float]] = {}
_signups: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _recent(bucket: dict[str, list[float]], ip: str, window: float) -> int:
    now = time.monotonic()
    kept = [t for t in bucket.get(ip, []) if now - t < window]
    bucket[ip] = kept
    return len(kept)


def _start_session(request: Request, user: dict) -> None:
    """Rotate the session on login so a pre-auth cookie cannot be reused."""
    request.session.clear()
    request.session["user"] = user
    request.session["_sid"] = secrets.token_hex(16)


def _render(request: Request, template: str, status: int = 200, **ctx):
    return templates.TemplateResponse(
        template,
        {"request": request, "base_url": BASE_URL.rstrip("/"), **ctx},
        status_code=status,
    )


# ---------------- Signup ----------------


@router.get("/signup")
async def signup_page(request: Request):
    if get_current_user(request):
        return RedirectResponse("/", status_code=303)
    return _render(request, "signup.html")


@router.post("/signup")
async def signup_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
):
    ip = _client_ip(request)

    if _recent(_signups, ip, SIGNUP_WINDOW_SECONDS) >= MAX_SIGNUPS:
        return _render(
            request,
            "signup.html",
            status=429,
            username=username,
            error="Too many accounts created from this network. Try again later.",
        )

    error = validate_username(username) or validate_password(password, confirm)
    if error:
        return _render(request, "signup.html", status=400, username=username, error=error)

    try:
        user = await register(username.strip(), password)
    except ValueError as exc:
        return _render(request, "signup.html", status=400, username=username, error=str(exc))

    _signups.setdefault(ip, []).append(time.monotonic())
    _start_session(request, user)
    return RedirectResponse("/", status_code=303)


# ---------------- Login ----------------


@router.get("/login")
async def login_page(request: Request):
    if get_current_user(request):
        return RedirectResponse("/", status_code=303)
    return _render(request, "login.html")


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    ip = _client_ip(request)

    if _recent(_failed, ip, LOGIN_LOCKOUT_SECONDS) >= MAX_LOGIN_ATTEMPTS:
        return _render(
            request,
            "login.html",
            status=429,
            username=username,
            error="Too many failed attempts. Try again in a few minutes.",
        )

    user = await authenticate(username, password)
    if not user:
        _failed.setdefault(ip, []).append(time.monotonic())
        return _render(
            request,
            "login.html",
            status=401,
            username=username,
            error="Incorrect username or password.",
        )

    _failed.pop(ip, None)
    _start_session(request, user)
    return RedirectResponse("/", status_code=303)


@router.get("/callback")
async def callback(request: Request):
    """Kept so old Google callback links do not 404."""
    return RedirectResponse("/auth/login", status_code=303)


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)
