"""Bounded Jev/Typesafe HTTP transport, independent of routing policy."""

from __future__ import annotations

import httpx

from app.config import settings


class TypesafeClient:
    """Send an already assembled classification payload without retries."""

    def __init__(self, config=settings) -> None:
        self.config = config

    @property
    def available(self) -> bool:
        return bool(self.config.typesafe_api_key.strip())

    def classify(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise TypeError("Classification payload must be an object")
        # Do not follow redirects carrying the credential or retry a decision.
        with httpx.Client(
            timeout=self.config.typesafe_timeout_seconds,
            follow_redirects=False,
        ) as client:
            response = client.post(
                self.config.typesafe_api_url,
                headers={"Authorization": f"Bearer {self.config.typesafe_api_key}"},
                json=payload,
            )
            response.raise_for_status()
            result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Classification response must be an object")
        return result
