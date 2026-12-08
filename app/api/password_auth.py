"""Native login routes and per-application account/session services."""
from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import logging
import re
import secrets
from pathlib import Path

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, HTTPException, Request
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse

from app.api import captcha_image
from app.config import Settings
from app.runtime.storage.auth_sessions import (
    CAPTCHA_ID_PATTERN, AuthRateLimited, AuthSession, AuthSessionStore, AuthStaleAccount,
    AuthUnavailable, valid_captcha_binding,
)
from app.runtime.storage.auth_users import UserStore

COOKIE_NAME = "__Host-deepsearch_session"
CLIENT_IP_HEADER = "x-deepsearch-client-ip"
LOGIN_PATH = "/auth/login"
CAPTCHA_PATH = "/auth/captcha"
CAPTCHA_COOKIE = "__Host-deepsearch_captcha"
_CAPTCHA_CODE_PATTERN = re.compile(r"[A-Za-z0-9]{1,32}", re.ASCII)
LOGIN_ASSETS = frozenset({"/login", "/assets/login.css", "/assets/login.js"})
COOKIE_ATTRIBUTES = {"path": "/", "secure": True, "httponly": True, "samesite": "lax"}

logger = logging.getLogger(__name__)


class PasswordAuthError(HTTPException):
    def __init__(self, status_code: int, code: str, detail: str, headers: dict | None = None):
        super().__init__(status_code, detail, headers)
        self.code = code

    def response(self) -> JSONResponse:
        return JSONResponse(
            {"code": self.code, "detail": self.detail},
            status_code=self.status_code, headers=self.headers,
        )


def _unavailable() -> PasswordAuthError:
    return PasswordAuthError(503, "AUTH_UNAVAILABLE", "Authentication temporarily unavailable")


def _invalid_credentials() -> PasswordAuthError:
    return PasswordAuthError(401, "INVALID_CREDENTIALS", "Invalid username or password")


def session_expired() -> PasswordAuthError:
    return PasswordAuthError(401, "SESSION_EXPIRED", "Session expired or replaced")


def auth_required() -> PasswordAuthError:
    return PasswordAuthError(401, "AUTH_REQUIRED", "Authentication required")


def session_cookie(headers: Headers) -> str | None:
    values = headers.getlist("cookie")
    if len(values) > 1:
        raise session_expired()
    if not values:
        return None

    # Do not use a browser cookie dictionary here. Its duplicate handling can
    # silently choose one value from a malformed or ambiguous request.
    matches = []
    for part in values[0].split(";"):
        name, sep, value = part.strip().partition("=")
        if name.strip() == COOKIE_NAME:
            if not sep or not value or value != value.strip():
                raise session_expired()
            matches.append(value)
    if len(matches) > 1:
        raise session_expired()
    return matches[0] if matches else None


def _captcha_invalid() -> PasswordAuthError:
    return PasswordAuthError(400, "CAPTCHA_INVALID", "Invalid or expired CAPTCHA")


def _captcha_cookie(headers: Headers) -> str | None:
    values = headers.getlist("cookie")
    if len(values) > 1:
        raise _captcha_invalid()
    binding = None
    for part in values[0].split(";") if values else ():
        name, sep, value = part.lstrip(" \t").partition("=")
        if name.strip() == CAPTCHA_COOKIE:
            if binding is not None or name != CAPTCHA_COOKIE or not sep or not valid_captcha_binding(value):
                raise _captcha_invalid()
            binding = value
    return binding


def validate_login_headers(headers: Headers) -> str:
    if headers.getlist("x-deepsearch-login") != ["1"]:
        raise PasswordAuthError(403, "LOGIN_REJECTED", "Login request rejected")
    types = headers.getlist("content-type")
    if len(types) != 1 or "," in types[0] or types[0].partition(";")[0].strip().lower() != "application/json":
        raise PasswordAuthError(415, "INVALID_LOGIN", "Login requires application/json")

    values = headers.getlist(CLIENT_IP_HEADER)
    if len(values) == 1 and "%" not in values[0]:
        try:
            address = ipaddress.ip_address(values[0])
            return str(getattr(address, "ipv4_mapped", None) or address)
        except ValueError:
            pass
    raise auth_required()


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate fields")
    return result


def _credentials(body: bytes, password_max_length: int) -> tuple[str, str, str, str]:
    try:
        fields = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(fields, dict) or fields.keys() != {"username", "password", "captcha_id", "captcha_code"}:
            raise ValueError
        username, password = fields["username"], fields["password"]
        if not isinstance(username, str) or not isinstance(password, str):
            raise ValueError
        username.encode("utf-8")
        password.encode("utf-8")
        if not 1 <= len(username) <= 256 or not 1 <= len(password) <= password_max_length:
            raise ValueError
        challenge_id, code = fields["captcha_id"], fields["captcha_code"]
        if (
            not isinstance(challenge_id, str) or not CAPTCHA_ID_PATTERN.fullmatch(challenge_id)
            or not isinstance(code, str) or not _CAPTCHA_CODE_PATTERN.fullmatch(code)
        ):
            raise _captcha_invalid()
        return username, password, challenge_id, code
    except (ValueError, RecursionError):
        raise PasswordAuthError(400, "INVALID_LOGIN", "Invalid login request") from None


def _previous_captcha_id(body: bytes) -> str | None:
    try:
        fields = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_keys)
        if isinstance(fields, dict):
            if not fields:
                return None
            if fields.keys() == {"previous_id"}:
                previous_id = fields["previous_id"]
                if isinstance(previous_id, str) and CAPTCHA_ID_PATTERN.fullmatch(previous_id):
                    return previous_id
    except (ValueError, RecursionError):
        pass
    raise PasswordAuthError(400, "INVALID_CAPTCHA_REQUEST", "Invalid CAPTCHA request")


class PasswordAuthService:
    def __init__(self, config: Settings):
        self.config = config
        self.users = UserStore(config)
        self.sessions = AuthSessionStore(config)
        self._captcha_workers = CapacityLimiter(config.auth_captcha_render_concurrency)
        self._password_workers = CapacityLimiter(config.auth_password_max_concurrent)

    async def start(self) -> None:
        try:
            await self.sessions.ping()
        except AuthUnavailable:
            logger.warning("Native authentication session store unavailable at startup")

    async def close(self) -> None:
        await self.sessions.close()

    async def _account_is_current(self, user_id: str, auth_version: int) -> bool:
        user = await to_thread.run_sync(self.users.get, user_id)
        return user is not None and user.active and user.auth_version == auth_version

    async def authenticate(self, cookie: str) -> AuthSession:
        try:
            session = await self.sessions.authenticate(cookie)
            if session is not None and await self._account_is_current(session.user_id, session.auth_version):
                return session
        except AuthUnavailable:
            raise _unavailable() from None
        raise session_expired()

    def csrf_token(self, cookie: str) -> str:
        return self.sessions.csrf_token(cookie)

    def require_csrf(self, headers: Headers, cookie: str) -> None:
        values = headers.getlist("x-deepsearch-csrf")
        if len(values) != 1 or not hmac.compare_digest(
            values[0].encode("latin-1"), self.csrf_token(cookie).encode("ascii"),
        ):
            raise PasswordAuthError(403, "CSRF_REJECTED", "Request verification failed")

    def router(self, frontend_dir: Path) -> APIRouter:
        router = APIRouter(include_in_schema=False)

        @router.get("/login")
        async def login_page() -> FileResponse:
            return FileResponse(frontend_dir / "login.html")

        @router.post(CAPTCHA_PATH)
        async def captcha(request: Request) -> JSONResponse:
            previous_id = _previous_captcha_id(await request.body())
            binding = _captcha_cookie(request.headers)
            if binding is None:
                binding = secrets.token_urlsafe(32)
                previous_id = None
            try:
                await self.sessions.rate_limit_captcha(request.state.login_client_ip)
                length = self.config.auth_captcha_length
                code = captcha_image.generate_code(length)
                png = await to_thread.run_sync(
                    captcha_image.render_png, code, limiter=self._captcha_workers,
                )
                challenge_id = await self.sessions.issue_captcha(binding, code, previous_id)
            except AuthRateLimited as exc:
                raise PasswordAuthError(
                    429, "CAPTCHA_RATE_LIMITED", "Too many CAPTCHA requests",
                    {"Retry-After": str(exc.retry_after)},
                ) from None
            except AuthUnavailable:
                raise _unavailable() from None
            ttl = self.config.auth_captcha_ttl_seconds
            response = JSONResponse({
                "captchaId": challenge_id,
                "imageUrl": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
                "expiresIn": ttl,
                "length": length,
            })
            response.set_cookie(
                CAPTCHA_COOKIE, binding, max_age=max(600, ttl),
                **{**COOKIE_ATTRIBUTES, "samesite": "strict"},
            )
            return response

        @router.post(LOGIN_PATH)
        async def login(request: Request) -> JSONResponse:
            username, password, challenge_id, code = _credentials(
                await request.body(), self.config.auth_password_max_length,
            )
            try:
                await self.sessions.rate_limit(username, request.state.login_client_ip)
                binding = _captcha_cookie(request.headers)
                if binding is None or not await self.sessions.consume_captcha(challenge_id, binding, code):
                    raise _captcha_invalid()
                user = await to_thread.run_sync(
                    self.users.authenticate, username, password, limiter=self._password_workers,
                )
                if user is None or not await self._account_is_current(user.user_id, user.auth_version):
                    raise _invalid_credentials()
                issued = await self.sessions.issue(user)
            except AuthStaleAccount:
                raise _invalid_credentials() from None
            except AuthRateLimited as exc:
                raise PasswordAuthError(
                    429, "LOGIN_RATE_LIMITED", "Too many login attempts",
                    {"Retry-After": str(exc.retry_after)},
                ) from None
            except AuthUnavailable:
                raise _unavailable() from None
            response = JSONResponse({"ok": True, "redirectTo": "/"})
            response.set_cookie(
                COOKIE_NAME, issued.cookie,
                max_age=self.config.auth_session_ttl_seconds, **COOKIE_ATTRIBUTES,
            )
            return response

        @router.post("/auth/logout")
        async def logout(request: Request) -> JSONResponse:
            try:
                revoked = await self.sessions.revoke(request.state.auth_cookie)
            except AuthUnavailable:
                raise _unavailable() from None
            if not revoked:
                # An intervening login may have installed a newer credential.
                raise session_expired()
            response = JSONResponse({"ok": True, "redirectTo": "/login"})
            response.delete_cookie(COOKIE_NAME, **COOKIE_ATTRIBUTES)
            return response

        return router
