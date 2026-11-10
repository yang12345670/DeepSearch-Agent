# -*- coding: utf-8 -*-
"""HTTP routes."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from app.bootstrap import reset_agent_pipeline
from app.api.chat_service import RoutedChatService, present_history
from app.api.schemas import (
    ChatHistoryResponse,
    ChatRequest,
    ChatResponse,
    KnowledgeFile,
    KnowledgeListResponse,
    SessionInfo,
    SessionListResponse,
    UploadResponse,
)
from app.runtime.storage import chat_store
from app.config import settings
from app.runtime.retrieval.auto_index import rebuild_index
from app.harness.memory.compaction import ContextOverflowError

logger = logging.getLogger(__name__)

router = APIRouter()

# Allowed file extensions per category (extensible for future multimodal support)
_ALLOWED_EXTENSIONS = {
    "document": {".md"},
    # Future: "image": {".png", ".jpg", ".jpeg", ".webp"},
    # Future: "pdf": {".pdf"},
}

_ALL_ALLOWED = set()
for _exts in _ALLOWED_EXTENSIONS.values():
    _ALL_ALLOWED |= _exts


@router.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    """Run the same request-local dispatch used by the SSE endpoint."""
    try:
        return RoutedChatService().run(req)
    except ContextOverflowError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception:
        logger.exception("Chat dispatch failed")
        raise HTTPException(status_code=500, detail="暂时无法完成请求，请稍后重试。") from None


@router.post("/chat/stream")
def chat_stream(req: ChatRequest):
    """SSE status updates followed by a completed answer and full result metadata.

    Workflow execution is buffered: ``token`` contains the completed answer,
    not simulated incremental model output. Both endpoints run the same path.
    """
    async def event_generator():
        # Consume one complete run on one worker. Iterating a synchronous
        # generator directly via StreamingResponse can switch workers at every
        # yield, and suspended session locks can exhaust that worker pool.
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        cancelled = threading.Event()

        def publish(item):
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    pass  # The client/server loop closed while sync I/O finished.

        def produce():
            iterator = None
            try:
                iterator = RoutedChatService().events(req, cancellation=cancelled)
                for event, payload in iterator:
                    if cancelled.is_set():
                        break
                    publish((event, payload))
            except ContextOverflowError as exc:
                if not cancelled.is_set():
                    publish(("error", {"message": str(exc)}))
            except Exception:
                if not cancelled.is_set():
                    logger.exception("Stream dispatch failed")
                    publish(("error", {"message": "暂时无法完成请求，请稍后重试。"}))
            finally:
                try:
                    if iterator is not None:
                        iterator.close()
                finally:
                    publish(None)

        worker = loop.run_in_executor(None, produce)
        try:
            yield _sse("status", {"status": "processing", "buffered": True, "mode": req.mode})
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, payload = item
                if event == "routing":
                    yield _sse("routing", payload)
                elif event in {"validation", "repair"}:
                    # Progress metadata is compact and cannot expose internal
                    # evidence, prompts, or the AgentResult.validation object.
                    progress = {}
                    if isinstance(payload, dict):
                        for key in ("phase", "status"):
                            if isinstance(payload.get(key), str):
                                progress[key] = payload[key]
                        if isinstance(payload.get("attempt"), int) and not isinstance(payload["attempt"], bool):
                            progress["attempt"] = payload["attempt"]
                        if isinstance(payload.get("targets"), list):
                            progress["targets"] = [target for target in payload["targets"] if isinstance(target, str)]
                    yield _sse(event, progress)
                elif event == "error":
                    yield _sse("error", payload)
                elif event == "result":
                    result = payload.model_dump()
                    yield _sse("evidence", {
                        "evidence_used": result["evidence_used"], "citations": result["citations"],
                    })
                    yield _sse("token", {"text": result["answer"]})
                    yield _sse("done", result)
            await worker
        finally:
            # Cooperative cancellation prevents subsequent calls/commits. It
            # does not pretend to kill an already-running synchronous operation.
            cancelled.set()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/artifacts/{filename}")
def download_artifact(filename: str) -> FileResponse:
    """Serve generated PDF basenames only, including protection against symlinks."""
    if Path(filename).name != filename or "\\" in filename or Path(filename).suffix.lower() != ".pdf":
        raise HTTPException(status_code=404, detail="Artifact not found")
    root = Path(settings.pdf_exports_dir).resolve()
    path = (root / filename).resolve()
    if path.parent != root or not path.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")
    return FileResponse(
        path, media_type="application/pdf", filename=filename,
        headers={"X-Content-Type-Options": "nosniff"},
    )


def _sse(event: str, data: dict) -> str:
    """Format one SSE message."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ------------------------------------------------------------------
# Chat history (SQLite)
# ------------------------------------------------------------------

@router.get("/chat/sessions", response_model=SessionListResponse)
def get_sessions() -> SessionListResponse:
    """List all chat sessions, ordered by last active."""
    sessions = chat_store.list_sessions()
    return SessionListResponse(
        sessions=[SessionInfo(**s) for s in sessions],
    )


@router.get("/chat/history/{session_id}", response_model=ChatHistoryResponse)
def get_history(session_id: str) -> ChatHistoryResponse:
    """Get all messages for a session."""
    messages = chat_store.get_messages(session_id)
    return ChatHistoryResponse(session_id=session_id, messages=present_history(messages))


@router.patch("/chat/sessions/{session_id}")
def rename_session(session_id: str, body: dict) -> dict:
    """Rename a session."""
    title = body.get("title", "").strip()
    if not title:
        return {"success": False, "error": "title is required"}
    chat_store.update_session(session_id, title=title)
    return {"success": True, "session_id": session_id}


@router.delete("/chat/sessions/{session_id}")
def delete_session(session_id: str) -> dict:
    """Delete a session and all its messages."""
    ok = chat_store.delete_session(session_id)
    return {"success": ok, "session_id": session_id}


# ------------------------------------------------------------------
# Knowledge base management
# ------------------------------------------------------------------

@router.post("/knowledge/upload", response_model=UploadResponse)
async def upload_knowledge(files: List[UploadFile] = File(...)) -> UploadResponse:
    """Upload files to the knowledge base, then rebuild the index.

    Currently supports: .md
    Designed to be extended for images, PDFs, etc.
    """
    docs_dir = Path(settings.docs_dir)
    docs_dir.mkdir(parents=True, exist_ok=True)

    saved: List[str] = []
    skipped: List[str] = []

    for f in files:
        filename = f.filename or "unknown"
        ext = Path(filename).suffix.lower()

        if ext not in _ALL_ALLOWED:
            skipped.append(filename)
            logger.warning("upload: skipped unsupported file type: %s", filename)
            continue

        # Save file to data/docs/
        dest = docs_dir / filename
        content = await f.read()
        dest.write_bytes(content)
        saved.append(filename)
        logger.info("upload: saved %s (%d bytes)", filename, len(content))

    if not saved:
        return UploadResponse(
            success=False,
            message=f"No supported files uploaded. Skipped: {', '.join(skipped) or 'none'}. "
                    f"Currently supported: {', '.join(sorted(_ALL_ALLOWED))}",
            files_saved=[],
            chunks_indexed=0,
        )

    # Rebuild index in a thread to avoid blocking the async event loop
    chunks_count = await asyncio.to_thread(rebuild_index)

    # Reset pipeline singleton so next /chat request picks up the new index
    reset_agent_pipeline()

    msg = f"Uploaded {len(saved)} file(s), indexed {chunks_count} chunks."
    if skipped:
        msg += f" Skipped unsupported: {', '.join(skipped)}."

    return UploadResponse(
        success=True,
        message=msg,
        files_saved=saved,
        chunks_indexed=chunks_count,
    )


@router.get("/knowledge/list", response_model=KnowledgeListResponse)
def list_knowledge() -> KnowledgeListResponse:
    """List all files currently in the knowledge base."""
    docs_dir = Path(settings.docs_dir)
    if not docs_dir.exists():
        return KnowledgeListResponse(files=[], total=0)

    items: List[KnowledgeFile] = []
    for p in sorted(docs_dir.rglob("*")):
        if not p.is_file():
            continue
        stat = p.stat()
        items.append(
            KnowledgeFile(
                filename=str(p.relative_to(docs_dir)),
                size=stat.st_size,
                modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                .strftime("%Y-%m-%d %H:%M"),
            )
        )

    return KnowledgeListResponse(files=items, total=len(items))
