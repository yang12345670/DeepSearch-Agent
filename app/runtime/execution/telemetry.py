"""Reconcile observation with durable business truth, including lost final ACKs."""
from __future__ import annotations


def reconcile(config, store):
    if not getattr(config, 'opik_enabled', False):
        return
    try:
        from app.runtime.observability import pending_runs, complete_task
        for trace in pending_runs(config):
            if not trace.get('durable'):
                continue
            identity = trace['run_id']
            try:
                row = store.get(identity)
            except Exception as exc:
                if type(exc).__name__ == 'TaskNotFound':
                    complete_task(config, identity, 'cancelled', metadata={'reason': 'task_removed'})
                continue
            status = row['execution_status']
            if trace['status'] == status:
                continue
            output = store.snapshot(identity, 'result') if status == 'completed' else None
            complete_task(config, identity, status, output=output, metadata={
                'generation': row['generation'], 'resume_count': row['resume_count'],
                'calls_used': row['calls_used'], 'error_code': row.get('error_code')})
    except Exception:
        # Observation never changes admission, workflow scheduling or cancellation.
        pass
