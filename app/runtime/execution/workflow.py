"""Versioned deterministic task lifecycle; only compact IDs cross Temporal history."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError


@workflow.defn(name='DeepSearchTaskV1')
class ResearchTaskV1:
    def __init__(self):
        self.phase = 'queued'
        self.waiting_generation = 0
        self.resume_commands = set()
        self.resume_received = False

    @workflow.query
    def status(self) -> dict:
        return {'phase': self.phase, 'generation': self.waiting_generation}

    @workflow.signal
    def resume(self, command: dict) -> None:
        if (self.phase == 'waiting_retry' and command.get('expected_generation') == self.waiting_generation
                and isinstance(command.get('command_id'), str)
                and command['command_id'] not in self.resume_commands):
            self.resume_commands.add(command['command_id'])
            self.resume_received = True

    @workflow.run
    async def run(self, arguments: dict) -> dict:
        task_id, limits = arguments['task_id'], arguments['limits']
        retry = RetryPolicy(initial_interval=timedelta(seconds=limits['retry_initial']),
                            backoff_coefficient=limits['retry_backoff'],
                            maximum_interval=timedelta(seconds=limits['retry_max']),
                            maximum_attempts=limits['attempts'])
        meta = dict(start_to_close_timeout=timedelta(seconds=limits['metadata_timeout']),
                    retry_policy=RetryPolicy(maximum_attempts=limits['attempts']))

        async def project(status, code=None):
            self.phase = status
            return await workflow.execute_activity('deepsearch_task_status',
                {'task_id': task_id, 'status': status, 'error_code': code}, **meta)

        try:
            for continuation in range(limits['max_resumes'] + 1):
                self.phase = 'running'
                try:
                    await workflow.execute_activity('deepsearch_task_execute', task_id,
                        start_to_close_timeout=timedelta(seconds=limits['activity_timeout']),
                        heartbeat_timeout=timedelta(seconds=limits['heartbeat_timeout']),
                        retry_policy=retry,
                        cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED)
                    self.phase = 'finalizing'
                    outcome = await workflow.execute_activity('deepsearch_task_finalize', task_id,
                        **meta, cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED)
                    self.phase = 'completed'
                    return {'task_id': task_id, 'status': outcome['status']}
                except ActivityError as exc:
                    cause = exc.cause
                    code = cause.type if isinstance(cause, ApplicationError) else 'activity_unavailable'
                    if code == 'task_cancelled':
                        await project('cancelled')
                        return {'task_id': task_id, 'status': 'cancelled'}
                    if code in {'budget_exhausted', 'task_deleted', 'invalid_request', 'invalid_snapshot'}:
                        await project('failed', code)
                        return {'task_id': task_id, 'status': 'failed'}
                    if continuation >= limits['max_resumes']:
                        await project('failed', 'retry_exhausted')
                        return {'task_id': task_id, 'status': 'failed'}
                    waiting = await project('waiting_retry', code)
                    self.waiting_generation = waiting['generation']
                    self.resume_received = False
                    try:
                        await workflow.wait_condition(lambda: self.resume_received,
                                                      timeout=timedelta(seconds=limits['wait_retry']))
                    except asyncio.TimeoutError:
                        await project('failed', 'resume_expired')
                        return {'task_id': task_id, 'status': 'failed'}
            raise RuntimeError('Unreachable task continuation state')
        except asyncio.CancelledError:
            # WAIT_CANCELLATION_COMPLETED drains the active capability first.
            # This cleanup is a short, idempotent DB projection, never another analysis.
            await asyncio.shield(project('cancelled'))
            raise
