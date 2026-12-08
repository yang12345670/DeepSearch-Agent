"""Run the independent research Worker; restart to resume open tasks."""
from __future__ import annotations
import asyncio
import signal
from datetime import timedelta


async def serve():
    from temporalio.client import Client
    from temporalio.worker import Worker
    from app.config import settings
    from app.runtime.storage.task_store import TaskStore
    from app.runtime.execution.activities import ResearchActivities
    from app.runtime.execution.workflow import ResearchTaskV1
    client = await Client.connect(settings.temporal_address, namespace=settings.temporal_namespace)
    operations = ResearchActivities(TaskStore(config=settings), settings)
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    try:
        async with Worker(client, task_queue=settings.temporal_task_queue, workflows=[ResearchTaskV1],
            activities=[operations.execute, operations.finalize, operations.status],
            max_concurrent_activities=settings.temporal_worker_concurrency,
            max_heartbeat_throttle_interval=timedelta(seconds=settings.temporal_heartbeat_interval_seconds),
            graceful_shutdown_timeout=timedelta(seconds=settings.temporal_activity_grace_seconds)):
            print('Temporal research Worker ready.', flush=True)
            await stop.wait()
    finally:
        from app.runtime.observability import flush, close
        await asyncio.to_thread(flush, settings, 2)
        close(settings)


if __name__ == '__main__':
    asyncio.run(serve())
