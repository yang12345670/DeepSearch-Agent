"""Shared admission for public operations that consume compute or persist data."""
from contextlib import contextmanager
import asyncio
import logging

from fastapi import HTTPException

from app.config import settings
from app.runtime.storage.request_limits import AdmissionDenied, RunAdmission

logger = logging.getLogger(__name__)


def admit_public_run(principal, *, config=settings):
    if not principal.is_public:
        return None
    try:
        return RunAdmission(config=config).admit(principal.user_id)
    except AdmissionDenied as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.retry_after)}) from None
    except OSError:
        logger.exception("Public request budget unavailable")
        raise HTTPException(503, "服务暂时不可用，请稍后重试。") from None


def release_run(lease):
    if lease is not None:
        lease.release()


@contextmanager
def public_mutation(principal, *, config=settings):
    lease = admit_public_run(principal, config=config)
    try:
        yield
    finally:
        release_run(lease)


async def prepare_in_thread(prepare, release_on_cancel):
    """Keep blocking admission off the loop; clean up a late result if abandoned."""
    future = asyncio.get_running_loop().run_in_executor(None, prepare)
    try:
        return await asyncio.shield(future)
    except BaseException:
        def discard(done):
            try:
                result = done.result()
            except BaseException:
                return
            release_on_cancel(result)
        future.add_done_callback(discard)
        raise
