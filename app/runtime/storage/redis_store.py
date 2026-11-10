"""Redis session persistence. Context selection remains a Harness policy."""

from __future__ import annotations

import json

from app.config import settings


_APPEND_WINDOW = """
redis.call('RPUSH', KEYS[1], ARGV[1])
local count = redis.call('LLEN', KEYS[1])
if count > tonumber(ARGV[2]) then
    local evict = count - tonumber(ARGV[3])
    local removed = redis.call('LRANGE', KEYS[1], 0, evict - 1)
    redis.call('LTRIM', KEYS[1], evict, -1)
    return removed
end
return {}
"""


class RedisSessionStore:
    def __init__(self, client=None, key_prefix: str | None = None):
        self.key_prefix = settings.short_term_key_prefix if key_prefix is None else key_prefix
        if client is None:
            import redis
            client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
            client.ping()
        self.client = client

    def _key(self, session_id: str, kind: str) -> str:
        return f"{self.key_prefix}:{session_id}:{kind}"

    def append_message(self, session_id: str, payload: dict, maximum: int, keep: int) -> list[dict]:
        removed = self.client.eval(
            _APPEND_WINDOW, 1, self._key(session_id, "messages"),
            json.dumps(payload, ensure_ascii=False), maximum, keep,
        )
        return self._decode_items(removed)

    @staticmethod
    def _decode_items(items) -> list[dict]:
        decoded = []
        for raw in items:
            try:
                item = json.loads(raw)
                if isinstance(item, dict):
                    decoded.append(item)
            except (ValueError, TypeError):
                continue
        return decoded

    def messages(self, session_id: str) -> list[dict]:
        return self._decode_items(self.client.lrange(self._key(session_id, "messages"), 0, -1))

    def append_trace(self, session_id: str, payload: dict, maximum: int) -> None:
        key = self._key(session_id, "traces")
        with self.client.pipeline(transaction=True) as pipeline:
            pipeline.rpush(key, json.dumps(payload, ensure_ascii=False))
            pipeline.ltrim(key, -maximum, -1)
            pipeline.execute()

    def traces(self, session_id: str) -> list[dict]:
        return self._decode_items(self.client.lrange(self._key(session_id, "traces"), 0, -1))

    def set_task_state(self, session_id: str, state: dict) -> None:
        self.client.set(self._key(session_id, "task_state"), json.dumps(state, ensure_ascii=False))

    def task_state(self, session_id: str) -> dict | None:
        raw = self.client.get(self._key(session_id, "task_state"))
        state = json.loads(raw) if raw else None
        return state if isinstance(state, dict) else None
