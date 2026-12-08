"""Bind verified public identity at the ASGI request boundary."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
from dataclasses import dataclass
from urllib.parse import urlsplit

import jwt
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.password_auth import (
    CAPTCHA_PATH, CLIENT_IP_HEADER, LOGIN_ASSETS, LOGIN_PATH, PasswordAuthError, PasswordAuthService,
    auth_required, session_cookie, validate_login_headers,
)
from app.config import Settings, settings

_REQUIRED_CLAIMS = ["iss", "aud", "exp", "sub"]
_NGROK_SECRET_HEADER = "x-deepsearch-proxy-secret"
_NGROK_SUBJECT_HEADER = "x-deepsearch-oauth-subject"
_NGROK_EMAIL_HEADER = "x-deepsearch-oauth-email"
_NGROK_BRIDGE_HEADERS = {name.encode("ascii") for name in (
    _NGROK_SECRET_HEADER, _NGROK_SUBJECT_HEADER, _NGROK_EMAIL_HEADER, CLIENT_IP_HEADER,
)}


@dataclass(frozen=True)
class Principal:
    user_id: str
    email: str = ""
    is_public: bool = False


def _owner_id(namespace: str, subject: str) -> str:
    encoded_identity = json.dumps([namespace, subject], ensure_ascii=True).encode("ascii")
    return hashlib.sha256(encoded_identity).hexdigest()


class InvalidAccessToken(Exception):
    """The assertion did not establish an authenticated user."""


class AccessKeysUnavailable(Exception):
    """The issuer's signing keys could not be obtained or parsed."""


class _AccessJWKClient(jwt.PyJWKClient):
    def get_signing_keys(self, refresh: bool = False) -> list[jwt.PyJWK]:
        try:
            keys = super().get_signing_keys(refresh)
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise AccessKeysUnavailable from exc
        signing_keys = [key for key in keys if key.algorithm_name == "RS256"]
        if not signing_keys:
            raise AccessKeysUnavailable
        return signing_keys


class AccessVerifier:
    def __init__(self, config: Settings):
        self._issuer = config.cloudflare_access_issuer
        self._audience = config.cloudflare_access_audience
        self._keys = _AccessJWKClient(
            f"{self._issuer}/cdn-cgi/access/certs",
            lifespan=config.access_jwks_cache_seconds,
            timeout=config.access_jwks_timeout_seconds,
            cooldown_duration=min(30, config.access_jwks_cache_seconds),
        )

    def verify(self, token: str) -> Principal:
        try:
            # Reject bad claims before potentially fetching keys. The signed
            # decode below rechecks every claim before the identity is used.
            assertion = jwt.decode_complete(
                token,
                issuer=self._issuer,
                audience=self._audience,
                options={
                    "verify_signature": False,
                    "verify_iss": True,
                    "verify_aud": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_sub": True,
                    "require": _REQUIRED_CLAIMS,
                },
            )
            header = assertion["header"]
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid.strip():
                raise InvalidAccessToken
            unverified = assertion["payload"]
            if not unverified["sub"].strip():
                raise InvalidAccessToken
            for field in ("exp", "iat", "nbf"):
                if field in unverified:
                    value = unverified[field]
                    if not (type(value) is int or type(value) is float and math.isfinite(value)):
                        raise InvalidAccessToken
            signing_key = self._keys.get_signing_key(kid)
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=["RS256"],
                issuer=self._issuer,
                audience=self._audience,
                options={"require": _REQUIRED_CLAIMS, "enforce_minimum_key_length": True},
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise InvalidAccessToken from exc

        email = claims.get("email")
        return Principal(_owner_id(self._issuer, claims["sub"]), email if isinstance(email, str) else "", True)


def require_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise HTTPException(status_code=401, detail="Authentication required")
    return principal


class AccessMiddleware:
    def __init__(
        self, app: ASGIApp, config: Settings = settings, verifier: AccessVerifier | None = None,
        password_auth: PasswordAuthService | None = None,
    ):
        self.app = app
        self.config = config
        self.verifier = verifier
        self.password_auth = password_auth
        self.allowed_hosts: set[str] = set()
        if config.public_access_mode == "cloudflare" and self.verifier is None:
            self.verifier = AccessVerifier(config)
        if config.public_access_mode != "local":
            origin = urlsplit(config.public_origin)
            self.allowed_hosts.add(origin.netloc)
            if origin.port is None:
                self.allowed_hosts.add(f"{origin.netloc}:443")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket" and self.config.public_access_mode != "local":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.config.public_access_mode == "local":
            scope.setdefault("state", {})["principal"] = Principal("default")
            await self.app(scope, receive, send)
            return

        async def send_without_caching(message):
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["Cache-Control"] = "no-store"
                response_headers["Cross-Origin-Resource-Policy"] = "same-origin"
                response_headers["X-Content-Type-Options"] = "nosniff"
            await send(message)

        try:
            headers = Headers(scope=scope)
            host = headers.getlist("host")
            if len(host) != 1 or host[0].lower() not in self.allowed_hosts:
                raise HTTPException(status_code=400, detail="Invalid Host")
            method = scope["method"]
            body_limit = self.config.public_max_body_bytes
            state = scope.setdefault("state", {})
            if self.password_auth is None:
                principal = await self._authenticate(headers)
                self._check_expected_owner(headers, principal)
                self._check_mutation_origin(method, headers)
                self._check_content_length(headers, body_limit)
                body = await self._read_body(receive, body_limit)
                state["principal"] = principal
            else:
                self._require_ngrok_proxy(headers)
                path = scope["path"]
                is_login_request = path in {LOGIN_PATH, CAPTCHA_PATH} and method == "POST"
                if is_login_request:
                    body_limit = min(body_limit, self.config.auth_login_max_body_bytes)
                self._check_content_length(headers, body_limit)
                self._check_mutation_origin(method, headers, required=True)
                if is_login_request:
                    state["login_client_ip"] = validate_login_headers(headers)
                elif not (method in {"GET", "HEAD"} and path in LOGIN_ASSETS):
                    cookie = session_cookie(headers)
                    if cookie is None:
                        if method == "GET" and path == "/":
                            response = RedirectResponse("/login", status_code=303)
                            await response(scope, receive, send_without_caching)
                            return
                        raise auth_required()
                    session = await self.password_auth.authenticate(cookie)
                    principal = Principal(session.user_id, session.email, True)
                    self._check_expected_owner(headers, principal)
                    if method not in {"GET", "HEAD", "OPTIONS"}:
                        self.password_auth.require_csrf(headers, cookie)
                    state.update(
                        principal=principal, auth_session=session, auth_cookie=cookie,
                    )
                body = await self._read_body(receive, body_limit)
        except PasswordAuthError as exc:
            await exc.response()(scope, receive, send_without_caching)
            return
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            await response(scope, receive, send_without_caching)
            return
        if body is None:
            return

        async def replay_body():
            nonlocal body
            if body is None:
                return await receive()
            message = {"type": "http.request", "body": body, "more_body": False}
            body = None
            return message

        if self.config.public_access_mode == "ngrok":
            scope["headers"] = [(name, value) for name, value in scope["headers"]
                                if name.lower() not in _NGROK_BRIDGE_HEADERS]
        await self.app(scope, replay_body, send_without_caching)

    async def _authenticate(self, headers: Headers) -> Principal:
        if self.config.public_access_mode == "ngrok":
            return self._authenticate_ngrok(headers)
        assertions = headers.getlist("cf-access-jwt-assertion")
        if len(assertions) != 1 or not assertions[0] or self.verifier is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        try:
            return await run_in_threadpool(self.verifier.verify, assertions[0])
        except InvalidAccessToken:
            raise HTTPException(status_code=401, detail="Authentication required") from None
        except AccessKeysUnavailable:
            raise HTTPException(status_code=503, detail="Authentication temporarily unavailable") from None

    @staticmethod
    def _ngrok_identity_header(headers: Headers, name: str, max_length: int) -> str:
        values = headers.getlist(name)
        if len(values) != 1 or not 1 <= len(values[0]) <= max_length:
            raise HTTPException(401, "Authentication required")
        value = values[0]
        # Commas can indicate duplicates combined by an upstream HTTP server.
        if any(not 33 <= ord(char) <= 126 or char == "," for char in value):
            raise HTTPException(401, "Authentication required")
        return value

    def _require_ngrok_proxy(self, headers: Headers) -> None:
        values = headers.getlist(_NGROK_SECRET_HEADER)
        if len(values) != 1 or not values[0] or not hmac.compare_digest(
            values[0].encode("latin-1"), self.config.ngrok_origin_secret.encode("ascii"),
        ):
            raise HTTPException(401, "Authentication required")
    def _authenticate_ngrok(self, headers: Headers) -> Principal:
        self._require_ngrok_proxy(headers)
        # The authenticated edge strips and then sets these values from Google OAuth.
        subject = self._ngrok_identity_header(headers, _NGROK_SUBJECT_HEADER, 256)
        email = self._ngrok_identity_header(headers, _NGROK_EMAIL_HEADER, 254).lower()
        if email not in self.config.ngrok_allowed_emails:
            raise HTTPException(403, "Account is not allowed")
        return Principal(_owner_id("ngrok-google", subject), email, True)

    @staticmethod
    def _check_expected_owner(headers: Headers, principal: Principal) -> None:
        expected_owner = headers.getlist("x-deepsearch-user")
        if expected_owner and expected_owner != [principal.user_id]:
            raise HTTPException(409, "Account changed; reload to continue", headers={"X-DeepSearch-Account-Changed": "true"})

    def _check_mutation_origin(self, method: str, headers: Headers, *, required: bool = False) -> None:
        if method in {"GET", "HEAD", "OPTIONS"}:
            return
        origins = headers.getlist("origin")
        if (origins or required) and origins != [self.config.public_origin]:
            raise HTTPException(status_code=403, detail="Cross-site request rejected")
        fetch_site = headers.getlist("sec-fetch-site")
        if fetch_site and (len(fetch_site) != 1 or fetch_site[0] not in {"same-origin", "same-site", "none"}):
            raise HTTPException(status_code=403, detail="Cross-site request rejected")

    def _check_content_length(self, headers: Headers, body_limit: int) -> None:
        values = headers.getlist("content-length")
        if not values:
            return
        if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        # Compare the decimal strings before conversion even for an extremely long header.
        size = values[0].lstrip("0") or "0"
        limit = str(body_limit)
        if (len(size), size) > (len(limit), limit):
            raise HTTPException(status_code=413, detail="Request body too large")

    async def _read_body(self, receive: Receive, body_limit: int) -> bytes | None:
        # Validate the full bounded body before allowing a route to modify state.
        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > body_limit:
                raise HTTPException(status_code=413, detail="Request body too large")
            body.extend(chunk)
            more_body = message.get("more_body", False)
        return bytes(body)
