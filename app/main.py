"""FastAPI startup for DeepSearch Agent."""

from __future__ import annotations

import logging
import json
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as chat_router
from app.api.preferences import router as preferences_router
from app.api.memory import router as memory_router
from app.api.tasks import router as task_router
from app.api.password_auth import PasswordAuthError, PasswordAuthService
from app.api.security import AccessMiddleware, Principal, require_principal
from app.config import settings
from app.runtime.retrieval.auto_index import auto_index_if_needed

logger = logging.getLogger(__name__)


def create_app(*, access_verifier=None) -> FastAPI:
    config = settings
    public = config.public_access_mode != "local"
    password_auth = PasswordAuthService(config) if config.auth_mode == "password" else None
    frontend_dir = Path(__file__).resolve().parents[1] / "frontend"
    logout_path = {
        "cloudflare": "/cdn-cgi/access/logout",
        "ngrok": "/ngrok/logout",
    }.get(config.public_access_mode, "")
    app = FastAPI(
        title="DeepSearch Agent", version="0.1.0",
        docs_url=None if public else "/docs",
        redoc_url=None if public else "/redoc",
        openapi_url=None if public else "/openapi.json",
    )
    if not public:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.cors_allow_origins,
            allow_credentials=config.cors_allow_credentials,
            allow_methods=config.cors_allow_methods,
            allow_headers=config.cors_allow_headers,
        )
    app.add_middleware(
        AccessMiddleware, config=config, verifier=access_verifier, password_auth=password_auth,
    )
    if password_auth is not None:
        app.include_router(password_auth.router(frontend_dir))

        @app.exception_handler(PasswordAuthError)
        async def password_auth_error(request: Request, exc: PasswordAuthError) -> Response:
            return exc.response()

        app.router.add_event_handler("startup", password_auth.start)
        app.router.add_event_handler("shutdown", password_auth.close)
    app.include_router(chat_router)
    app.include_router(preferences_router)
    app.include_router(memory_router)
    app.include_router(task_router)
    app.mount("/assets", StaticFiles(directory=frontend_dir / "assets"), name="frontend-assets")

    @app.get("/", include_in_schema=False)
    def frontend() -> FileResponse:
        """Serve only the UI document, never the project directory."""
        return FileResponse(frontend_dir / "index.html")

    @app.get("/auth/me", include_in_schema=False)
    def identity(request: Request, principal: Principal = Depends(require_principal)) -> dict:
        result = {
            "userId": principal.user_id, "email": principal.email,
            "publicAccess": principal.is_public,
            "logoutUrl": logout_path if principal.is_public else "",
        }
        if password_auth is not None:
            session = request.state.auth_session
            result.update(
                username=session.username,
                csrfToken=password_auth.csrf_token(request.state.auth_cookie),
                sessionExpiresAt=session.expires_at,
                authMode="password",
                logoutUrl="/auth/logout",
            )
        return result

    @app.get("/config.js", include_in_schema=False)
    def public_config(request: Request, principal: Principal = Depends(require_principal)) -> Response:
        """Expose the explicit browser whitelist; keep all credentials server-side."""
        browser_config = {
            "API_BASE": config.api_base_url,
            "memoryWikiEnabled": config.memory_wiki_enabled,
            "executionBackend": config.execution_backend,
            "taskPollMs": int(config.temporal_poll_seconds * 1000),
            **identity(request, principal),
        }
        return Response(
            content="window.DEEPSEARCH_CONFIG = Object.freeze(" + json.dumps(browser_config) + ");\n",
            media_type="application/javascript",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"},
        )

    @app.on_event("startup")
    async def _startup_tasks() -> None:
        from app.runtime.execution.service import TaskService
        from app.runtime.storage.task_store import TaskStore
        service = TaskService(TaskStore(config=config), config)
        app.state.task_service = service
        service.start()

    @app.on_event('shutdown')
    async def _shutdown_observability() -> None:
        import asyncio
        from app.runtime.observability import flush, close
        await asyncio.to_thread(flush, config, 2)
        close(config)

    @app.on_event("shutdown")
    async def _shutdown_tasks() -> None:
        service = getattr(app.state, 'task_service', None)
        if service is not None:
            await service.close()

    @app.on_event("startup")
    async def _startup_memory() -> None:
        if config.memory_wiki_enabled:
            from app.bootstrap import get_memory_worker
            # Migration is an explicit offline operation; startup only recovers
            # already committed Wiki operations and resumes persisted jobs.
            get_memory_worker().start()

    @app.on_event("shutdown")
    async def _shutdown_memory() -> None:
        if config.memory_wiki_enabled:
            from app.bootstrap import get_memory_worker
            get_memory_worker().stop()

    @app.on_event("startup")
    async def _startup_auto_index() -> None:
        """Auto-detect new/changed docs and rebuild index if needed."""
        if public or not config.startup_auto_index:
            logger.info("Startup index check disabled.")
            return
        logger.info("Checking for document changes...")
        auto_index_if_needed(config=config)
        logger.info("Startup index check complete.")

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.server_host,
        port=settings.server_port,
        reload=settings.server_reload,
        log_level=settings.log_level.lower(),
    )

