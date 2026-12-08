# -*- coding: utf-8 -*-
"""HTTP routes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from app.api.chat_service import RoutedChatService, present_history
from app.api.knowledge_uploads import publish_uploads, read_uploads, regular_documents, safe_basename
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
from app.api.security import Principal, require_principal
from app.runtime.storage import chat_store
from app.api.admission import admit_public_run, release_run, prepare_in_thread, public_mutation
from app.config import settings
from app.contracts import ModelProviderError, RunControlError
from app.runtime.retrieval.auto_index import rebuild_index
from app.runtime.user_space import config_for_user
from app.harness.memory.compaction import ContextOverflowError

logger = logging.getLogger(__name__)

router = APIRouter()


def _run_control_failure(error: RunControlError) -> tuple[int, dict[str, str]]:
    """Map known internal control signals; never publish arbitrary exception text."""
    reason = str(error)
    if reason == "Run deadline exceeded":
        status, code, message = 504, "run_deadline", "本次任务处理超时，请稍后重试或缩小问题范围。"
    elif reason == "Run cancelled":
        status, code, message = 409, "run_cancelled", "任务已取消。"
    elif reason in {"Run call budget exceeded", "Memory lookup round budget exceeded"}:
        status, code, message = 422, "run_budget", "本次任务已达到执行预算，请缩小问题范围后重试。"
    else:
        status, code, message = 503, "run_stopped", "本次任务已停止，请稍后重试。"
    return status, {"code": code, "message": message}


def _session_owner(principal: Principal) -> dict:
    return {
        "user_id": principal.user_id,
        "allow_legacy": not principal.is_public and principal.user_id == "default",
    }


def _validate_chat_input(req: ChatRequest, principal: Principal) -> None:
    if not principal.is_public:
        return
    if len(req.query) > settings.public_max_query_chars:
        raise HTTPException(413, "问题过长，请缩短后重试。")
    if req.session_id and (
        len(req.session_id) > settings.public_max_session_id_chars
        or re.fullmatch(r"[A-Za-z0-9_-]+", req.session_id) is None
    ):
        raise HTTPException(422, "Invalid session ID")


def _bind_chat_request(req: ChatRequest, principal: Principal) -> ChatRequest:
    session_id = req.session_id or uuid4().hex
    try:
        chat_store.ensure_session_owner(session_id, title=req.query[:30] or "New Chat", **_session_owner(principal))
    except chat_store.SessionOwnershipError:
        raise HTTPException(404, "Session not found") from None
    return req.model_copy(update={"user_id": principal.user_id, "session_id": session_id})


@router.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, request: Request, principal: Principal = Depends(require_principal)):
    if settings.execution_backend == 'temporal':
        from app.api.tasks import observe_chat, service_for
        return await observe_chat(req, principal, service_for(request))
    await _guard_durable_session(req, request, principal)
    return await asyncio.to_thread(_inline_chat, req, principal)


async def _guard_durable_session(req: ChatRequest, request: Request, principal: Principal) -> None:
    """Rolling the API back to inline must not overlap an open durable turn."""
    service = getattr(request.app.state, 'task_service', None)
    if service is None or not req.session_id:
        return
    from app.runtime.storage.task_store import TaskNotFound
    try:
        rows = await asyncio.to_thread(service.store.list_session, req.session_id, principal.user_id)
    except TaskNotFound:
        return  # Normal inline admission checks session ownership/existence.
    if any(row['execution_status'] in {'queued', 'running', 'waiting_retry', 'cancelling'} for row in rows):
        raise HTTPException(409, '当前会话还有未结束的任务，请先完成或停止该任务。')


def _inline_chat(req: ChatRequest, principal: Principal) -> ChatResponse:
    """Run the same request-local dispatch used by the SSE endpoint."""
    _validate_chat_input(req, principal)
    lease = admit_public_run(principal, config=settings)
    try:
        req = _bind_chat_request(req, principal)
        config = config_for_user(principal.user_id, config=settings)
        return RoutedChatService(config=config).run(req)
    except HTTPException:
        raise
    except ContextOverflowError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RunControlError as exc:
        status, detail = _run_control_failure(exc)
        logger.info("Chat stopped (code=%s)", detail["code"])
        raise HTTPException(status_code=status, detail=detail) from None
    except ModelProviderError as exc:
        logger.warning("Chat model unavailable (code=%s)", exc.code)
        raise HTTPException(status_code=exc.http_status,
                            detail={"code": exc.code, "message": str(exc)}) from None
    except Exception:
        logger.exception("Chat dispatch failed")
        raise HTTPException(status_code=500, detail="暂时无法完成请求，请稍后重试。") from None
    finally:
        release_run(lease)


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request, principal: Principal = Depends(require_principal)):
    """SSE status updates followed by a completed answer and full result metadata.

    Workflow execution is buffered: ``token`` contains the completed answer,
    not simulated incremental model output. Both endpoints run the same path.
    """
    if settings.execution_backend == 'temporal':
        from app.api.tasks import observe_chat, service_for
        return await observe_chat(req, principal, service_for(request), streaming=True)
    await _guard_durable_session(req, request, principal)
    _validate_chat_input(req, principal)
    def prepare():
        lease = admit_public_run(principal, config=settings)
        try:
            bound = _bind_chat_request(req, principal)
            return bound, config_for_user(principal.user_id, config=settings), lease
        except BaseException:
            release_run(lease)
            raise

    req, config, lease = await prepare_in_thread(prepare, lambda result: release_run(result[2]))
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
            service = RoutedChatService(config=config, progress_sink=lambda event, payload: publish((event, payload)))
            iterator = service.events(req, cancellation=cancelled)
            for event, payload in iterator:
                if cancelled.is_set():
                    break
                publish((event, payload))
        except ContextOverflowError as exc:
            if not cancelled.is_set():
                publish(("error", {"message": str(exc)}))
        except RunControlError as exc:
            if not cancelled.is_set():
                _, detail = _run_control_failure(exc)
                logger.info("Stream stopped (code=%s)", detail["code"])
                publish(("error", detail))
        except ModelProviderError as exc:
            if not cancelled.is_set():
                logger.warning("Stream model unavailable (code=%s)", exc.code)
                publish(("error", {"code": exc.code, "message": str(exc)}))
        except Exception:
            if not cancelled.is_set():
                logger.exception("Stream dispatch failed")
                publish(("error", {"message": "暂时无法完成请求，请稍后重试。"}))
        finally:
            try:
                if iterator is not None:
                    iterator.close()
            finally:
                release_run(lease)
                publish(None)

    try:
        # The worker owns the lease even if the response is never consumed.
        worker = loop.run_in_executor(None, produce)
    except BaseException:
        release_run(lease)
        raise

    async def event_generator():
        try:
            yield _sse("status", {"status": "processing", "buffered": True, "mode": req.mode})
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=config.public_sse_heartbeat_seconds)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if item is None:
                    break
                event, payload = item
                if event in {'intent', 'routing', 'execution'}:
                    yield _sse(event, payload)
                elif event == 'progress':
                    # Only compact allowlisted activity; never expose prompts,
                    # tool arguments or arbitrary event/exception attributes.
                    progress = {}
                    if isinstance(payload, dict):
                        if payload.get('phase') in {'running', 'tool', 'member', 'review', 'synthesis'}:
                            progress['phase'] = payload['phase']
                        if payload.get('status') in {'running', 'completed', 'failed'}:
                            progress['status'] = payload['status']
                        if payload.get('agent') in {'finance', 'documents', 'risk'}:
                            progress['agent'] = payload['agent']
                        if payload.get('tool') in {'analyze_financials', 'get_financials', 'calculate_metrics',
                                                  'rag', 'generate_pdf', 'search_research_archive',
                                                  'read_research_archive', 'read_session_history', 'read_tool_result'}:
                            progress['tool'] = payload['tool']
                    if 'phase' in progress and 'status' in progress:
                        yield _sse(event, progress)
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
            await asyncio.shield(worker)
        finally:
            # Cooperative cancellation prevents subsequent calls/commits. It
            # does not pretend to kill an already-running synchronous operation.
            cancelled.set()

    return _RunStreamingResponse(
        event_generator(), cancellation=cancelled,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class _RunStreamingResponse(StreamingResponse):
    def __init__(self, *args, cancellation, **kwargs):
        super().__init__(*args, **kwargs)
        self.cancellation = cancellation

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Includes disconnects while sending headers, before body iteration.
            self.cancellation.set()


@router.get("/artifacts/{filename}")
def download_artifact(filename: str, principal: Principal = Depends(require_principal)) -> FileResponse:
    """Serve generated PDF basenames only, including protection against symlinks."""
    if not safe_basename(filename) or Path(filename).suffix.lower() != ".pdf":
        raise HTTPException(status_code=404, detail="Artifact not found")
    config = config_for_user(principal.user_id, config=settings)
    root = Path(config.pdf_exports_dir)
    path = root / filename
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")
    return FileResponse(
        path, media_type="application/pdf", filename=filename,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )


def _sse(event: str, data: dict) -> str:
    """Format one SSE message."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ------------------------------------------------------------------
# Chat history (SQLite)
# ------------------------------------------------------------------

@router.get("/chat/sessions", response_model=SessionListResponse)
def get_sessions(principal: Principal = Depends(require_principal)) -> SessionListResponse:
    """List the caller's chat sessions, ordered by last active."""
    sessions = chat_store.list_sessions(**_session_owner(principal))
    return SessionListResponse(
        sessions=[SessionInfo(**s) for s in sessions],
    )


@router.get("/chat/history/{session_id}", response_model=ChatHistoryResponse)
def get_history(session_id: str, principal: Principal = Depends(require_principal)) -> ChatHistoryResponse:
    """Get all messages for a session."""
    try:
        messages = chat_store.get_messages(session_id, **_session_owner(principal))
    except chat_store.SessionOwnershipError:
        raise HTTPException(404, "Session not found") from None
    config = config_for_user(principal.user_id, config=settings)
    return ChatHistoryResponse(session_id=session_id, messages=present_history(messages, config=config))


@router.patch("/chat/sessions/{session_id}")
def rename_session(session_id: str, body: dict, principal: Principal = Depends(require_principal)) -> dict:
    """Rename a session."""
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        return {"success": False, "error": "title is required"}
    if principal.is_public and len(title.strip()) > settings.public_max_session_title_chars:
        raise HTTPException(422, "Session title too long")
    try:
        with public_mutation(principal, config=settings):
            chat_store.update_session(session_id, title=title.strip(), **_session_owner(principal))
    except chat_store.SessionOwnershipError:
        raise HTTPException(404, "Session not found") from None
    return {"success": True, "session_id": session_id}


@router.delete("/chat/sessions/{session_id}")
def delete_session(session_id: str, principal: Principal = Depends(require_principal)) -> dict:
    """Delete a session and all its messages."""
    try:
        with public_mutation(principal, config=settings):
            ok = chat_store.delete_session(session_id, **_session_owner(principal))
    except chat_store.SessionOwnershipError:
        raise HTTPException(404, "Session not found") from None
    return {"success": ok, "session_id": session_id}


# ------------------------------------------------------------------
# Knowledge base management
# ------------------------------------------------------------------

@router.post("/knowledge/upload", response_model=UploadResponse)
async def upload_knowledge(
    files: list[UploadFile] = File(...), principal: Principal = Depends(require_principal),
) -> UploadResponse:
    """Upload Markdown documents to the caller's knowledge base."""
    config = config_for_user(principal.user_id, config=settings)
    documents, skipped = await read_uploads(files, config, bounded=principal.is_public)
    if not documents:
        return UploadResponse(
            success=False,
            message=f"No supported files uploaded. Skipped: {', '.join(skipped) or 'none'}. "
                    "Currently supported: .md",
        )

    lease = await prepare_in_thread(
        lambda: admit_public_run(principal, config=settings), release_run,
    )

    def publish_and_rebuild() -> int:
        try:
            with publish_uploads(
                Path(config.docs_dir), documents,
                storage_limit=config.public_user_storage_bytes if principal.is_public else None,
                replace_existing=not principal.is_public,
            ):
                return rebuild_index(config=config)
        finally:
            release_run(lease)

    try:
        worker = asyncio.get_running_loop().run_in_executor(None, publish_and_rebuild)
    except BaseException:
        release_run(lease)
        raise
    # Shield prevents cancellation from discarding a queued operation and its
    # lease. The worker always releases capacity when it actually finishes.
    chunks_count = await asyncio.shield(worker)
    msg = f"Uploaded {len(documents)} file(s), indexed {chunks_count} chunks."
    if skipped:
        msg += f" Skipped unsupported: {', '.join(skipped)}."

    return UploadResponse(
        success=True,
        message=msg,
        files_saved=list(documents),
        chunks_indexed=chunks_count,
    )


@router.get("/knowledge/list", response_model=KnowledgeListResponse)
def list_knowledge(principal: Principal = Depends(require_principal)) -> KnowledgeListResponse:
    """List regular files in the caller's knowledge base."""
    config = config_for_user(principal.user_id, config=settings)
    docs_dir = Path(config.docs_dir)
    items: list[KnowledgeFile] = []
    for p, stat in sorted(regular_documents(docs_dir)):
        items.append(
            KnowledgeFile(
                filename=str(p.relative_to(docs_dir)),
                size=stat.st_size,
                modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                .strftime("%Y-%m-%d %H:%M"),
            )
        )

    return KnowledgeListResponse(files=items, total=len(items))
