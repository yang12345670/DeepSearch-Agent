"""Activities own application I/O; Workflow imports none of these dependencies."""
from __future__ import annotations
import asyncio
from dataclasses import asdict
import threading

from temporalio import activity
from temporalio.exceptions import ApplicationError


class ResearchActivities:
    def __init__(self, store, config, *, execute=None, finalize=None):
        self.store, self.config = store, config
        self._execute, self._finalize = execute, finalize

    @activity.defn(name='deepsearch_task_status')
    async def status(self, command: dict) -> dict:
        row = await asyncio.to_thread(self.store.set_status, command['task_id'], command['status'],
                                      error_code=command.get('error_code'))
        from app.harness.tracing import complete_task
        complete_task(self.config, command['task_id'], row['execution_status'],
                      generation=row['generation'], error_code=command.get('error_code'))
        return {'generation': row['generation'], 'status': row['execution_status']}

    @activity.defn(name='deepsearch_task_execute')
    async def execute(self, task_id: str) -> dict:
        cancelled = threading.Event()

        def run():
            from app.harness.durable import run_durable_task
            from app.api.chat_service import _ProgressSink
            from app.runtime.user_space import config_for_user
            from app.runtime.execution.configuration import compatible_snapshot, restore_workflow_snapshot
            row = self.store.get(task_id)
            if row['execution_status'] == 'completed':
                from app.harness.tracing import complete_task
                complete_task(self.config, task_id, 'completed', self.store.snapshot(task_id, 'result'))
                return
            config = config_for_user(row['user_id'], config=self.config)
            config = restore_workflow_snapshot(row['config_snapshot'], config)
            if not compatible_snapshot(row['config_snapshot'], config):
                raise ApplicationError('Task code or settings changed; restore the task version before continuing.',
                                       type='configuration_changed', non_retryable=True)
            # One retry owner: Temporal schedules interrupted capability attempts.
            config = config.model_copy(update={'llm_max_retries': 0})
            sink = _ProgressSink(lambda event, payload: self.store.append_event(task_id, event, payload))
            executor = self._execute or run_durable_task
            return executor(task_id, self.store, cancelled, config, event_sink=sink)

        future = asyncio.create_task(asyncio.to_thread(run))
        try:
            while not future.done():
                activity.heartbeat({'task_id': task_id})
                row = await asyncio.to_thread(self.store.get, task_id)
                if row['execution_status'] in {'cancelling', 'cancelled'}:
                    cancelled.set()
                await asyncio.wait({future}, timeout=self.config.temporal_heartbeat_interval_seconds)
            await future
            row = await asyncio.to_thread(self.store.get, task_id)
            return {'task_id': task_id, 'generation': row['generation']}
        except asyncio.CancelledError:
            cancelled.set()
            # Don't release the activity while its capability is still publishing.
            # Process kill is recovered by task flock + persisted effect receipts.
            try:
                await asyncio.shield(future)
            except BaseException:
                pass
            raise
        except BaseException as exc:
            if isinstance(exc, ApplicationError):
                raise
            from app.contracts import ModelProviderError, RunControlError
            name = type(exc).__name__
            if cancelled.is_set() or name == 'TaskCancelled':
                raise ApplicationError('Task cancelled', type='task_cancelled', non_retryable=True) from None
            if name == 'TaskBudgetExceeded' or (isinstance(exc, RunControlError) and 'budget' in str(exc).lower()):
                raise ApplicationError('Task budget exhausted', type='budget_exhausted', non_retryable=True) from None
            if name in {'TaskNotFound', 'SessionOwnershipError'}:
                raise ApplicationError('Task no longer available', type='task_deleted', non_retryable=True) from None
            if name in {'TaskStale', 'ReplayMismatch', 'DurableReplayError'}:
                raise ApplicationError('Saved task version does not match', type='invalid_snapshot', non_retryable=True) from None
            if name == 'DurableCallError':
                raise ApplicationError('Capability temporarily unavailable', type=exc.code,
                                       non_retryable=not exc.retryable) from None
            if isinstance(exc, ModelProviderError):
                raise ApplicationError('Model request unavailable', type=exc.code, non_retryable=not exc.retryable) from None
            # A safe type code is enough to operate the retry UI; no provider body,
            # prompt, path, or credential is propagated into Temporal history.
            raise ApplicationError('Task attempt interrupted', type='activity_unavailable') from None

    @activity.defn(name='deepsearch_task_finalize')
    async def finalize(self, task_id: str) -> dict:
        def commit():
            from app.contracts import AgentResult, RunRequest
            from app.harness.memory import MemoryManager
            from app.runtime.user_space import config_for_user
            from app.harness.tracing import complete_task, observe_task
            row = self.store.get(task_id)
            if row['execution_status'] == 'completed':
                complete_task(self.config, task_id, 'completed', self.store.snapshot(task_id, 'result'))
                return {'task_id': task_id, 'status': 'completed'}
            self.store.assert_live(task_id, row['generation'])
            data = self.store.snapshot(task_id, 'result')
            if not isinstance(data, dict):
                raise ApplicationError('Task has no prepared result', type='invalid_snapshot', non_retryable=True)
            with observe_task(self.config, task_id, 'memory.commit',
                              metadata={'generation': row['generation'], 'phase': 'finalize'}) as span:
                if self._finalize:
                    self._finalize(task_id, row, data)
                else:
                    config = config_for_user(row['user_id'], config=self.config)
                    memory = MemoryManager(config=config)
                    original = memory.store
                    generation = row['generation']
                    store = self.store
                    class CommitStore:
                        def __getattr__(self, name):
                            return getattr(original, name)
                        def commit_turn(self, *args, **kwargs):
                            receipt = original.commit_turn(*args, **kwargs, task_generation=generation, db_path=store.db_path)
                            span.set_output(receipt)
                            return receipt
                    memory.store = CommitStore()
                    memory.complete_turn(RunRequest(**row['request']), AgentResult(**data), task_id)
            complete_task(self.config, task_id, 'completed', data, phase='committed')
            return {'task_id': task_id, 'status': 'completed'}
        future = asyncio.create_task(asyncio.to_thread(commit))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(future)
            except BaseException:
                pass
            raise
        except ApplicationError:
            raise
        except Exception as exc:
            if type(exc).__name__ in {'TaskCancelled', 'TaskStale', 'SessionOwnershipError', 'TaskNotFound'}:
                raise ApplicationError('Task cancelled or removed', type='task_cancelled', non_retryable=True) from None
            raise ApplicationError('Finalization unavailable', type='finalization_unavailable') from None
