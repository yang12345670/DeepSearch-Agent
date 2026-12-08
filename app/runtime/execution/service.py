"""Durable admission/outbox delivery and observation; no business execution in API."""
from __future__ import annotations
import asyncio
from datetime import timedelta
import logging

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from app.runtime.execution.configuration import workflow_limits

logger = logging.getLogger(__name__)
TERMINAL = frozenset({'completed', 'failed', 'cancelled'})


class TaskService:
    def __init__(self, store, config):
        self.store, self.config = store, config
        self.client = None
        self._wake = asyncio.Event()
        self._loop_task = None
        self._reconcile_lock = asyncio.Lock()

    def start(self):
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._dispatch())

    async def close(self):
        if self._loop_task:
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
            self._loop_task = None

    def wake(self):
        self._wake.set()

    async def connect(self):
        if self.client is None:
            self.client = await asyncio.wait_for(Client.connect(
                self.config.temporal_address, namespace=self.config.temporal_namespace),
                timeout=self.config.temporal_metadata_timeout_seconds)
        return self.client

    async def _dispatch(self):
        while True:
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning('Temporal task outbox unavailable (%s)', type(exc).__name__)
                self.client = None
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.config.temporal_poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def reconcile(self):
        async with self._reconcile_lock:
            from app.runtime.execution.telemetry import reconcile as reconcile_telemetry
            await asyncio.to_thread(reconcile_telemetry, self.config, self.store)
            rows = await asyncio.to_thread(self.store.active_tasks)
            if not rows:
                return
            client = await self.connect()
            for row in rows:
                await self._deliver(client, row)

    async def _deliver(self, client, row):
        task_id = row['task_id']
        workflow_id = 'deepsearch-' + task_id
        timeout = timedelta(seconds=self.config.temporal_metadata_timeout_seconds)
        handle = client.get_workflow_handle(workflow_id)
        # A pending cancel is also started then cancelled: durable history is the
        # scheduling truth, including a lost start acknowledgement.
        if not row.get('submitted_at'):
            try:
                handle = await client.start_workflow('DeepSearchTaskV1',
                    {'task_id': task_id, 'limits': row['config_snapshot'].get('workflow_limits', workflow_limits(self.config))},
                    id=workflow_id, task_queue=self.config.temporal_task_queue,
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                    id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                    execution_timeout=timedelta(seconds=self.config.temporal_workflow_timeout_seconds),
                    rpc_timeout=timeout)
            except WorkflowAlreadyStartedError:
                handle = client.get_workflow_handle(workflow_id)
            description = await handle.describe(rpc_timeout=timeout)
            await asyncio.to_thread(self.store.mark_started, task_id, description.run_id)
        else:
            try:
                description = await handle.describe(rpc_timeout=timeout)
            except RPCError as exc:
                if exc.status == RPCStatusCode.NOT_FOUND:
                    # History loss must never silently create a replacement run.
                    current = await asyncio.to_thread(self.store.get, task_id)
                    terminal = 'cancelled' if current.get('cancel_requested') else 'failed'
                    await asyncio.to_thread(self.store.set_status, task_id, terminal, error_code='execution_history_missing')
                    return
                raise
        status = description.status
        if status != WorkflowExecutionStatus.RUNNING:
            if status == WorkflowExecutionStatus.COMPLETED:
                value = await handle.result(rpc_timeout=timeout)
                terminal = value.get('status', 'failed') if isinstance(value, dict) else 'failed'
                # The atomic chat receipt wins even after a late engine failure.
                current = await asyncio.to_thread(self.store.get, task_id)
                if current['execution_status'] != 'completed':
                    if current.get('cancel_requested'):
                        terminal = 'cancelled'
                    elif terminal == 'completed':
                        terminal = 'failed'  # No matching atomic business receipt.
                    await asyncio.to_thread(self.store.set_status, task_id,
                        terminal if terminal in TERMINAL else 'failed', error_code='execution_ended')
            else:
                current = await asyncio.to_thread(self.store.get, task_id)
                terminal = 'cancelled' if current.get('cancel_requested') or status == WorkflowExecutionStatus.CANCELED else 'failed'
                await asyncio.to_thread(self.store.set_status, task_id, terminal, error_code='execution_ended')
            return
        current = await asyncio.to_thread(self.store.get, task_id)
        if current['execution_status'] == 'cancelling':
            await handle.cancel(rpc_timeout=timeout)
        elif current.get('resume_requested'):
            await handle.signal('resume', {
                'expected_generation': current['generation'],
                'command_id': current['resume_command_id'],
            }, rpc_timeout=timeout)
            # Delivery is at-least-once. Keep the command until claim_attempt
            # clears it, because a signal arriving before waiting is consumed
            # must not be mistaken for successful continuation.
