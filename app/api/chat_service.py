"""HTTP presentation adapter; execution and persistence belong to Harness."""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from urllib.parse import quote

from app.api.schemas import ChatResponse
from app.bootstrap import create_runner
from app.config import settings
from app.contracts import RunRequest


def _artifact(artifact):
    item = dict(artifact)
    item.pop("download_url", None)
    root = Path(settings.pdf_exports_dir).resolve()
    path = Path(item.get("file_path", "")).resolve()
    if path.parent == root and path.suffix.lower() == ".pdf":
        item["download_url"] = "/artifacts/" + quote(path.name, safe="")
    return item


def present_result(result):
    data = asdict(result)
    data["artifacts"] = [_artifact(item) for item in data["artifacts"]]
    return ChatResponse(**data)


def present_history(messages):
    """Keep the existing browser history format, deriving URLs at the API boundary."""
    result = []
    def replace(match):
        try:
            value = json.loads(match.group(1))
            if not isinstance(value, dict):
                return match.group(0)
            if isinstance(value.get("artifacts"), list):
                value["artifacts"] = [_artifact(item) for item in value["artifacts"] if isinstance(item, dict)]
            payload = json.dumps(value, ensure_ascii=False).replace("-->", "--\\u003e")
            return f"<!--CHAT_METADATA:{payload}-->"
        except (TypeError, ValueError):
            return match.group(0)
    for message in messages:
        item = dict(message)
        # Database-only scope is never exposed to the frontend as an authority.
        item.pop("scope_json", None)
        item["content"] = re.sub(r"<!--CHAT_METADATA:([\s\S]*?)-->", replace, item.get("content", ""))
        result.append(item)
    return result


class RoutedChatService:
    def __init__(self, *, runner=None):
        self.runner = create_runner() if runner is None else runner

    def events(self, request, *, cancellation=None):
        run_request = RunRequest(
            query=request.query, session_id=request.session_id or "default",
            user_id=request.user_id or "default", use_rag=request.use_rag, mode=request.mode,
        )
        yield from ((event, present_result(payload) if event == "result" else payload)
                    for event, payload in self.runner.events(run_request, cancellation=cancellation))

    def run(self, request):
        for event, payload in self.events(request):
            if event == "result":
                return payload
        raise RuntimeError("Chat run produced no result")
