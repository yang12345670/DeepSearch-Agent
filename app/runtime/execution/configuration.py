"""Private local task snapshots; Temporal history receives only task IDs and limits."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path


def code_version() -> str:
    root = Path(__file__).resolve().parents[3]
    digest = hashlib.sha256()
    files = [*root.glob('app/**/*.py'), *root.glob('skills/*.md'), *root.glob('sandbox_worker/**/*.py')]
    for file in sorted(files):
        digest.update(str(file.relative_to(root)).encode())
        digest.update(file.read_bytes())
    return digest.hexdigest()


def settings_snapshot(config) -> dict:
    # repr=False is the typed configuration's credential boundary. Exclude
    # auth/edge/transport infrastructure too; it is not research input.
    excluded = ('auth_', 'ngrok_', 'cloudflare_', 'public_', 'server_', 'temporal_', 'opik_', 'rsi_')
    from app.runtime.storage.workflow_store import pin_team_workflow
    config = pin_team_workflow(config)
    values = config.model_dump(mode='json')
    values = {name: value for name, value in values.items()
              if type(config).model_fields[name].repr and not name.startswith(excluded)
              and name not in {'execution_backend', 'log_level', 'log_format', 'api_base_url'}}
    return {'settings': values, 'code_version': code_version(), 'workflow_limits': workflow_limits(config),
            'temporal_max_manual_resumes': config.temporal_max_manual_resumes}


def compatible_snapshot(snapshot, config) -> bool:
    current = settings_snapshot(restore_workflow_snapshot(snapshot, config))
    return all(snapshot.get(key) == current[key] for key in ('settings', 'code_version'))


def restore_workflow_snapshot(snapshot, config):
    """Active graph changes affect new submissions only, never an old replay."""
    from app.contracts.team_workflow import TeamWorkflow
    saved = snapshot.get('settings', {})
    if not saved.get('team_workflow_spec'):
        return config
    spec = TeamWorkflow.model_validate(saved['team_workflow_spec'])
    return config.model_copy(update={
        'team_workflow_spec': spec.model_dump(),
        'team_workflow_version': saved.get('team_workflow_version', 'baseline'),
    })


def workflow_limits(config) -> dict:
    return {'attempts': config.temporal_activity_max_attempts,
            'retry_initial': config.temporal_retry_initial_seconds,
            'retry_max': config.temporal_retry_max_seconds,
            'retry_backoff': config.temporal_retry_backoff,
            'activity_timeout': config.harness_run_timeout_seconds + config.temporal_activity_grace_seconds,
            'heartbeat_timeout': config.temporal_heartbeat_timeout_seconds,
            'metadata_timeout': config.temporal_metadata_timeout_seconds,
            'max_resumes': config.temporal_max_manual_resumes,
            'wait_retry': config.temporal_wait_retry_seconds}
