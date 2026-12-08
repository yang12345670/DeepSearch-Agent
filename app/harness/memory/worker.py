"""Application-lifetime worker for durable, guarded memory consolidation."""
from __future__ import annotations

import hashlib
import logging
import threading
from uuid import uuid4

from app.contracts import ModelProviderError
from app.runtime.storage.memory_jobs import MemoryPolicyChanged, MemorySourceInvalid

logger = logging.getLogger(__name__)


class _MeteredModel:
    """Collect token accounting without retaining prompts or model responses."""
    def __init__(self, model, previous=None):
        self.model = model
        self.usage = {key: (previous or {}).get(key, 0) for key in
                      ('model_calls', 'prompt_tokens', 'completion_tokens', 'total_tokens')}

    def __getattr__(self, name):
        return getattr(self.model, name)

    def generate_json(self, **kwargs):
        state = getattr(self.model, 'state', None)
        before = getattr(state, 'calls', None)
        try:
            return self.model.generate_json(**kwargs)
        finally:
            after = getattr(state, 'calls', None)
            calls = max(0, after-before) if isinstance(before,int) and isinstance(after,int) else 1
            self.usage['model_calls'] += calls
            client = getattr(self.model, 'client', self.model)
            raw = getattr(client, 'last_usage', {}) or {}
            if calls:
                for key in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
                    value = raw.get(key, 0)
                    if type(value) is int and value >= 0:
                        self.usage[key] += value


class MemoryWorker:
    def __init__(self, job_store, service, consolidator, model_factory, config):
        self.job_store = job_store
        self.service = service
        self.consolidator = consolidator
        self.model_factory = model_factory
        self.config = config
        self.worker_id = 'memory-' + str(uuid4())
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=self.worker_id, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=min(5, getattr(self.config, 'memory_worker_poll_seconds', 5)))

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.warning('Memory scheduling failed (%s)', type(exc).__name__)
            self._stop.wait(getattr(self.config, 'memory_worker_poll_seconds', 5))

    def _heartbeat(self, job, done):
        interval = max(0.1, getattr(self.config, 'memory_job_lease_seconds', 180) / 3)
        while not done.wait(interval):
            try:
                if not self.job_store.renew(job['id'], job['lease_token']):
                    return
            except Exception as exc:
                logger.warning('Memory lease renewal failed (%s)', type(exc).__name__)

    def run_once(self):
        if self._stop.is_set():
            return 0
        # One job at a time: unstarted claimed jobs must not lose their lease
        # while an earlier model request consumes its window.
        jobs = self.job_store.claim_due(self.worker_id, limit=1)
        for job in jobs:
            done = threading.Event()
            heartbeat = threading.Thread(target=self._heartbeat, args=(job, done), daemon=True)
            heartbeat.start()
            try:
                result = self.process(job)
                self.job_store.complete(job['id'], result, lease_token=job['lease_token'])
            except (MemorySourceInvalid, MemoryPolicyChanged) as exc:
                self.job_store.fail(job['id'], exc, lease_token=job['lease_token'], invalidated=True)
            except ModelProviderError as exc:
                self.job_store.fail(job['id'], exc, lease_token=job['lease_token'],
                                    terminal=not exc.retryable)
                logger.warning('Memory job %s (model error=%s)',
                               'deferred' if exc.retryable else 'failed', exc.code)
            except Exception as exc:
                self.job_store.fail(job['id'], exc, lease_token=job['lease_token'],
                                    terminal=type(exc).__name__ == 'ConsolidationBudgetExceeded')
                logger.warning('Memory job deferred (%s)', type(exc).__name__)
            finally:
                done.set()
                heartbeat.join(timeout=1)
        return len(jobs)

    @staticmethod
    def _plain(value):
        if hasattr(value, 'model_dump'):
            return value.model_dump(mode='json')
        return dict(value)

    def process(self, job):
        from app.harness import tracing
        from types import SimpleNamespace
        state = SimpleNamespace(run_id='memory-job-' + str(job['id']) + '-' + str(job.get('attempts', 0)))
        request = SimpleNamespace(session_id=job.get('session_id', ''), user_id=job.get('owner', ''),
                                  query='', mode='memory', use_rag=False)
        tracing.begin(state, self.config, request)
        try:
            with tracing.observe(state, 'memory.' + job['kind'], metadata={
                    'job_id': job['id'], 'source_run_ids': job.get('run_ids', []), 'background': True}) as span:
                result = self._process(job)
                span.set_output(result)
            tracing.finish(state, 'completed', result, source_run_ids=job.get('run_ids', []), background=True)
            return result
        except BaseException as exc:
            tracing.finish(state, 'failed', error_type=type(exc).__name__, background=True)
            raise

    def _process(self, job):
        if job['kind'] == 'source_cleanup':
            result = self.service.cleanup_source(job['owner'], job['session_id'])
            return {'cleanup': result}
        archive_ids = self.job_store.recover_archives(job)
        if job['kind'] == 'archive':
            return {'archive_ids': archive_ids, 'applied': 0}
        batch = self.job_store.build_batch(job)
        if batch.get('attribution_pages'):
            delegated = self.job_store.split_job(job, batch['evidence'], batch['attribution_pages'])
            return {'archive_ids': archive_ids, 'applied': 0, 'delegated': delegated,
                    'usage': (job.get('progress') or {}).get('usage', {})}
        if not batch['evidence'] or len(batch.get('disabled_categories', [])) == 6:
            return {'archive_ids': archive_ids, 'applied': 0, 'through_message_id': None if job['payload'].get('slice_root') else max(job['message_ids'], default=0)}
        progress = dict(job.get('progress') or {})
        if 'patches' not in progress:
            existing = [self._plain(item) for item in self.service.list_items(job['owner'])]
            # Factory returns an independent background gateway/RunState.
            # Consolidator decides whether a deterministic path needs no model.
            model = _MeteredModel(self.model_factory(), progress.get('usage'))
            try:
                from app.runtime.observability import current_run
                if getattr(model, 'state', None) is not None:
                    model.state.observation = current_run()
            except Exception:
                pass
            try:
                proposals = self.consolidator.propose(batch, existing, model)
            except ValueError as exc:
                if type(exc).__name__ != 'ConsolidationBudgetExceeded':
                    raise
                delegated = self.job_store.split_job(job, batch['evidence'])
                if not delegated:
                    raise
                return {'archive_ids': archive_ids, 'applied': 0, 'delegated': delegated, 'usage': dict(model.usage)}
            finally:
                progress['usage'] = dict(model.usage)
                self.job_store.checkpoint(job, progress)
            revisions = {item['id']: item['revision'] for item in existing}
            patches = []
            for index, proposal in enumerate(proposals):
                patch = self._plain(proposal)
                patch = self.job_store.prepare_patch_evidence(job['owner'], patch)
                if patch is None:
                    continue
                category = patch.get('category')
                if category in batch.get('disabled_categories', []):
                    continue
                if patch.get('op', '').lower() == 'no_change':
                    continue
                metadata = dict(patch.get('metadata') or {})
                metadata['op_id'] = 'job-' + hashlib.sha256(f"{job['id']}:{index}".encode()).hexdigest()
                patch['metadata'] = metadata
                # The captured policy must survive model latency and retries.
                patch['policy_epochs'] = {key: value for key, value in job['policy_epochs'].items() if key in ('*', category)}
                patch['_expected_revision'] = revisions.get(patch.get('item_id'))
                patches.append(patch)
            progress = {'patches': patches, 'applied': 0, 'usage': progress.get('usage', {})}
            # Persist once: retrying after partial application never asks a model
            # to invent a different patch under an already used operation ID.
            self.job_store.checkpoint(job, progress)
        for index in range(progress.get('applied', 0), len(progress['patches'])):
            if self._stop.is_set():
                raise InterruptedError('Worker stopped before next page')
            patch = dict(progress['patches'][index])
            revision = patch.pop('_expected_revision', None)
            # Guard briefly before invoking service; service repeats validation
            # under the same guard around its actual file replace.
            category = patch.get('category', 'background')
            patch['policy_epochs'] = {key: value for key, value in job['policy_epochs'].items() if key in ('*', category)}
            try:
                with self.job_store.commit_guard(job['owner'], patch.get('evidence', []), patch['policy_epochs']):
                    pass
                self.service.apply_patch(job['owner'], patch, expected_revision=revision, actor='auto')
            except MemoryPolicyChanged:
                # A global kill switch still invalidates the whole batch. An
                # unrelated category change must not discard unaffected output.
                global_epochs = {key: value for key, value in job['policy_epochs'].items() if key == '*'}
                with self.job_store.commit_guard(job['owner'], [{'session_id': job['session_id']}], global_epochs):
                    pass
                progress.setdefault('skipped_patches', []).append(index)
                progress.setdefault('skipped_categories', [])
                if category not in progress['skipped_categories']:
                    progress['skipped_categories'].append(category)
            progress['applied'] = index + 1
            self.job_store.checkpoint(job, progress)
        through = None if job['payload'].get('slice_root') else max(job['message_ids'], default=0)
        applied = progress['applied'] - len(progress.get('skipped_patches', []))
        self.job_store.add_activity(job['owner'], 'processed', details={'job_id': job['id'], 'applied': applied, 'through_message_id': through})
        return {'archive_ids': archive_ids, 'applied': applied, 'through_message_id': through, 'usage': progress.get('usage', {}), 'skipped_categories': progress.get('skipped_categories', [])}
