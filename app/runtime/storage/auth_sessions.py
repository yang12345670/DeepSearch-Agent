"""Redis sessions for native login and atomic login-attempt limits."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import TYPE_CHECKING

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.runtime.storage.auth_users import (
    OWNER_ID_PATTERN,
    AuthUnavailable as AuthUnavailable,
    AuthUser,
    normalize_username,
)

if TYPE_CHECKING:
    from app.config import Settings


# The last character of an unpadded base64url encoding of 32 bytes has two zero pad bits.
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", re.ASCII)
CAPTCHA_ID_PATTERN = re.compile(r"[0-9a-f]{32}", re.ASCII)
_CSRF_CONTEXT = b"deepsearch:csrf:v1"

# Keep a password verification that raced a reset from superseding a newer version.
_ISSUE = """
local value = redis.call('GET', KEYS[1])
if value and cjson.decode(value).auth_version > tonumber(ARGV[1]) then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""

_REVOKE = """
local value = redis.call('GET', KEYS[1])
if not value then return 0 end
local session = cjson.decode(value)
local digest = session.token_digest
if type(digest) ~= 'string' or #digest ~= #ARGV[1] then return 0 end
local difference = 0
for i = 1, #digest do
    difference = bit.bor(difference, bit.bxor(digest:byte(i), ARGV[1]:byte(i)))
end
if difference ~= 0 then return 0 end
return redis.call('DEL', KEYS[1])
"""

# Admit an attempt against all three limits atomically. A rejected attempt
# neither extends the window nor consumes capacity in another bucket.
_RATE_LIMIT = """
local retry_after = 0
local counts = {}
for i, key in ipairs(KEYS) do
    counts[i] = tonumber(redis.call('GET', key) or '0')
    if counts[i] >= tonumber(ARGV[i]) then
        local ttl = redis.call('PTTL', key)
        if ttl < 0 then return redis.error_reply('Login window unavailable') end
        retry_after = math.max(retry_after, math.ceil(ttl / 1000), 1)
    end
end
if retry_after > 0 then return retry_after end
for i, key in ipairs(KEYS) do
    if counts[i] == 0 then
        redis.call('SET', key, 1, 'EX', ARGV[#KEYS + 1])
    else
        redis.call('INCR', key)
    end
end
return 0
"""


_CAPTCHA_MATCH = """
local function matches(value, digest, offset)
    local difference = 0
    for i = 1, #digest do
        difference = bit.bor(difference, bit.bxor(value:byte(offset + i), digest:byte(i)))
    end
    return difference == 0
end
local function lookup(key, binding)
    local value = redis.call('GET', key)
    if value and #value == 64 and matches(value, binding, 0) then return value end
end
"""

_ISSUE_CAPTCHA = _CAPTCHA_MATCH + """
local issued = redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2], 'NX')
if issued and KEYS[2] and lookup(KEYS[2], ARGV[3]) then
    redis.call('DEL', KEYS[2])
end
return issued and 1 or 0
"""

_CONSUME_CAPTCHA = _CAPTCHA_MATCH + """
local value = lookup(KEYS[1], ARGV[1])
if not value then return 0 end
redis.call('DEL', KEYS[1])
return matches(value, ARGV[2], 32) and 1 or 0
"""


def valid_captcha_binding(value: str) -> bool:
    return _TOKEN_PATTERN.fullmatch(value) is not None


class AuthStaleAccount(Exception):
    """An account changed after its password was verified."""


class AuthRateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Too many login attempts")
        self.retry_after = retry_after


@dataclass(frozen=True)
class AuthSession:
    user_id: str
    username: str
    email: str
    auth_version: int
    token_digest: str
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class IssuedSession:
    cookie: str = field(repr=False)
    session: AuthSession


def _cookie_parts(cookie: str | None) -> tuple[str, bytes] | None:
    if not cookie or len(cookie) != 108:
        return None
    owner, separator, token = cookie.partition(".")
    if not separator or not OWNER_ID_PATTERN.fullmatch(owner) or not _TOKEN_PATTERN.fullmatch(token):
        return None
    return owner, base64.urlsafe_b64decode(token + "=")


class AuthSessionStore:
    def __init__(self, config: Settings, client: Redis | None = None) -> None:
        self._redis = client if client is not None else Redis.from_url(
            config.auth_redis_url,
            socket_timeout=config.auth_redis_timeout_seconds,
            socket_connect_timeout=config.auth_redis_timeout_seconds,
            max_connections=config.auth_redis_max_connections,
            retry=Retry(NoBackoff(), 0),
        )
        self._prefix = config.auth_redis_key_prefix
        self._ttl = config.auth_session_ttl_seconds
        self._window = config.auth_login_window_seconds
        self._account_limit = config.auth_login_account_attempts
        self._ip_limit = config.auth_login_ip_attempts
        self._global_limit = config.auth_login_global_attempts

        self._captcha_secret = config.ngrok_origin_secret.encode("utf-8")
        self._captcha_ttl = config.auth_captcha_ttl_seconds
        self._captcha_window = config.auth_captcha_window_seconds
        self._captcha_ip_limit = config.auth_captcha_ip_attempts
        self._captcha_global_limit = config.auth_captcha_global_attempts

    def _captcha_key(self, challenge_id: str) -> str:
        return f"{self._prefix}:captcha:challenge:{challenge_id}"

    def _captcha_binding(self, binding: str) -> bytes:
        return hmac.digest(self._captcha_secret, b"deepsearch:captcha:binding:v1:" + binding.encode("ascii"), "sha256")

    def _captcha_answer(self, challenge_id: str, code: str) -> bytes:
        payload = f"deepsearch:captcha:answer:v1:{challenge_id}:{code.upper()}"
        return hmac.digest(self._captcha_secret, payload.encode("ascii"), "sha256")

    async def rate_limit_captcha(self, client_ip: str) -> None:
        address = hashlib.sha256(client_ip.encode("ascii")).hexdigest()
        try:
            retry_after = await self._redis.eval(
                _RATE_LIMIT, 2,
                f"{self._prefix}:captcha:ip:{address}",
                f"{self._prefix}:captcha:global",
                self._captcha_ip_limit, self._captcha_global_limit, self._captcha_window,
            )
        except (RedisError, OSError):
            raise AuthUnavailable("CAPTCHA storage is unavailable") from None
        if retry_after:
            raise AuthRateLimited(retry_after)

    async def issue_captcha(self, binding: str, code: str, previous_id: str | None) -> str:
        challenge_id = secrets.token_hex(16)
        keys = [self._captcha_key(challenge_id)]
        if previous_id is not None:
            keys.append(self._captcha_key(previous_id))
        binding_digest = self._captcha_binding(binding)
        value = binding_digest + self._captcha_answer(challenge_id, code)
        try:
            if await self._redis.eval(
                _ISSUE_CAPTCHA, len(keys), *keys, value, self._captcha_ttl, binding_digest,
            ):
                return challenge_id
        except (RedisError, OSError):
            raise AuthUnavailable("CAPTCHA storage is unavailable") from None
        raise AuthUnavailable("CAPTCHA storage is unavailable")

    async def consume_captcha(self, challenge_id: str, binding: str, code: str) -> bool:
        try:
            return bool(await self._redis.eval(
                _CONSUME_CAPTCHA, 1, self._captcha_key(challenge_id),
                self._captcha_binding(binding), self._captcha_answer(challenge_id, code),
            ))
        except (RedisError, OSError):
            raise AuthUnavailable("CAPTCHA storage is unavailable") from None

    def _session_key(self, user_id: str) -> str:
        return f"{self._prefix}:session:{user_id}"

    async def ping(self) -> None:
        try:
            if not await self._redis.ping():
                raise AuthUnavailable("Session storage is unavailable")
        except (RedisError, OSError):
            raise AuthUnavailable("Session storage is unavailable") from None

    async def issue(self, user: AuthUser) -> IssuedSession:
        if not user.active or not OWNER_ID_PATTERN.fullmatch(user.user_id):
            raise ValueError("Account cannot receive a session")
        token = secrets.token_bytes(32)
        now = time.time()
        session = AuthSession(
            user_id=user.user_id,
            username=user.username,
            email=user.email,
            auth_version=user.auth_version,
            token_digest=hashlib.sha256(token).hexdigest(),
            created_at=now,
            expires_at=now + self._ttl,
        )
        try:
            issued = await self._redis.eval(
                _ISSUE, 1, self._session_key(user.user_id),
                user.auth_version, json.dumps(asdict(session)), self._ttl,
            )
            if not issued:
                raise AuthStaleAccount("Account changed during login")
        except (RedisError, OSError):
            raise AuthUnavailable("Session storage is unavailable") from None
        encoded = base64.urlsafe_b64encode(token).decode("ascii").rstrip("=")
        return IssuedSession(f"{user.user_id}.{encoded}", session)

    async def authenticate(self, cookie: str | None) -> AuthSession | None:
        parts = _cookie_parts(cookie)
        if parts is None:
            return None
        owner, token = parts
        try:
            value = await self._redis.get(self._session_key(owner))
            if value is None:
                return None
            session = AuthSession(**json.loads(value))
            if (
                session.user_id == owner
                and session.expires_at > time.time()
                and hmac.compare_digest(session.token_digest, hashlib.sha256(token).hexdigest())
            ):
                return session
        except (RedisError, OSError, TypeError, ValueError):
            raise AuthUnavailable("Session storage is unavailable") from None
        return None

    async def revoke(self, cookie: str | None) -> bool:
        parts = _cookie_parts(cookie)
        if parts is None:
            return False
        owner, token = parts
        try:
            return bool(await self._redis.eval(
                _REVOKE, 1, self._session_key(owner), hashlib.sha256(token).hexdigest()
            ))
        except (RedisError, OSError):
            raise AuthUnavailable("Session storage is unavailable") from None

    async def rate_limit(self, username: str, client_ip: str) -> None:
        account = hashlib.sha256(normalize_username(username).encode("utf-8")).hexdigest()
        address = hashlib.sha256(client_ip.encode("ascii")).hexdigest()
        try:
            retry_after = await self._redis.eval(
                _RATE_LIMIT,
                3,
                f"{self._prefix}:login:account:{account}",
                f"{self._prefix}:login:ip:{address}",
                f"{self._prefix}:login:global",
                self._account_limit,
                self._ip_limit,
                self._global_limit,
                self._window,
            )
        except (RedisError, OSError):
            raise AuthUnavailable("Login attempt storage is unavailable") from None
        if retry_after:
            raise AuthRateLimited(retry_after)

    def csrf_token(self, cookie: str) -> str:
        parts = _cookie_parts(cookie)
        if parts is None:
            raise ValueError("Invalid session cookie")
        return hmac.new(parts[1], _CSRF_CONTEXT, hashlib.sha256).hexdigest()

    async def close(self) -> None:
        await self._redis.aclose(close_connection_pool=True)
