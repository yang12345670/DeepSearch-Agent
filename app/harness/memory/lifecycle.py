"""Deterministic read-time eligibility; this module never rewrites history."""
from __future__ import annotations

import time
from app.harness.memory.category_registry import as_dict, dedupe, independent_task


def lifecycle_status(item, config, *, now=None):
    item = as_dict(item)
    now = time.time() if now is None else now
    status = item.get('status', 'candidate')
    if status in ('deleted', 'superseded', 'inactive', 'disputed'):
        return status, None
    if item.get('valid_to') is not None and item['valid_to'] <= now:
        return 'inactive', 'Explicit validity has expired'
    if item.get('valid_from') is not None and item['valid_from'] > now:
        return 'inactive', 'Validity has not begun'
    if item.get('user_locked') or item.get('origin') in ('user_edit', 'explicit_user'):
        return status, None
    if item.get('category') not in ('preferences', 'interests') or item.get('origin') != 'inferred':
        return status, None
    recent = [source for raw in item.get('evidence', []) if (source := as_dict(raw)).get('kind') == 'user'
              and 0 <= now-source.get('observed_at', 0) <= config.memory_inference_window_days*86400]
    recent = dedupe(recent)
    if not recent:
        return 'inactive', 'Inference evidence window expired'
    supporters = [source for source in recent if source.get('support') is not False]
    tasks = {independent_task(source) for source in supporters}
    tasks.discard(None)
    enough = (len(supporters) >= config.memory_inference_min_messages
              and len(tasks) >= config.memory_inference_min_tasks
              and len(supporters)/len(recent) >= config.memory_inference_support_ratio)
    if status == 'active' and not enough:
        return 'candidate', 'Time window no longer meets independent support policy'
    return status, None
