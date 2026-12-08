"""Pure task-level dashboard facts derived from persisted observation documents.

Completion measures final delivery, not successful process exit. Repair recovery
measures final delivery among tasks with an observed repair attempt; it does not
claim that a particular repair call succeeded. Unknown values remain unscored.
"""
from __future__ import annotations

_WORKFLOW_STATES = frozenset({'complete', 'partial', 'blocked', 'clarify'})
_REPAIR_EVENTS = frozenset({'repair.started', 'evidence.refinement_started',
                          'team.synthesis_repair_started'})
_REPAIR_STATES = frozenset({'started', 'complete', 'partial', 'unavailable',
                          'no_progress', 'budget_exhausted', 'failed'})
_COMPLETION_REASON = '任务级完整交付率：完整交付为100，部分交付或失败为0；取消、待澄清及未知不计入。'
_RECOVERY_REASON = '修复后完整交付率：有已观察修复尝试的任务按最终交付计分；不代表单次修复调用成功率。'


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _workflow_states(*values):
    return {value for value in values if isinstance(value, str) and value in _WORKFLOW_STATES}


def _task_outcome(document, metadata):
    status = metadata.get('status')
    if status == 'cancelled':
        return '取消'
    if isinstance(status, str) and status in {'failed', 'blocked'}:
        return '失败'
    if not isinstance(status, str) or status not in {'completed', 'complete'}:
        return '未知'
    states = _workflow_states(metadata.get('workflow_status'), metadata.get('acceptance_status'))
    if not states:
        output = _mapping(document.get('output'))
        acceptance = _mapping(output.get('acceptance'))
        states = _workflow_states(output.get('workflow_status'), acceptance.get('status'))
    # A known incomplete state wins when two same-level declarations conflict.
    if 'blocked' in states:
        return '失败'
    if 'partial' in states:
        return '部分交付'
    if 'clarify' in states:
        return '待澄清'
    return '完整交付' if 'complete' in states else '未知'


def _has_repair(document, spans):
    trace_id = document.get('id')
    for span in spans or ():
        span = _mapping(span)
        name = span.get('name')
        if (isinstance(trace_id, str) and trace_id and span.get('trace_id') == trace_id
                and isinstance(name, str) and name in _REPAIR_EVENTS
                and _mapping(span.get('metadata')).get('event') is True):
            return True
    acceptance = _mapping(_mapping(document.get('output')).get('acceptance'))
    repairs = acceptance.get('repairs')
    if isinstance(repairs, list):
        for repair in repairs:
            repair = _mapping(repair)
            attempt, status = repair.get('attempt'), repair.get('status')
            if (type(attempt) is int and attempt > 0 and isinstance(status, str)
                    and status in _REPAIR_STATES):
                return True
    return False


def dashboard_metrics(document, spans) -> dict:
    """Return safe metadata and optional 0/100 scores without I/O or mutation.

    Only ended research roots are eligible. Background memory work uses the same
    root name, so its explicit flag and reserved run-ID prefix are both excluded.
    Replayed repair events cannot multiply a task-level boolean denominator.
    """
    document = _mapping(document)
    metadata = _mapping(document.get('metadata'))
    run_id = metadata.get('run_id')
    if (document.get('name') != 'DeepSearch research' or not document.get('end_time')
            or metadata.get('scope') != 'run' or metadata.get('background') is True
            or (isinstance(run_id, str) and run_id.startswith('memory-job-'))):
        return {'metadata': {}, 'scores': []}
    outcome = _task_outcome(document, metadata)
    attempted = _has_repair(document, spans)
    eligible = outcome in {'完整交付', '部分交付', '失败'}
    repair_outcome = ('未观察到修复' if not attempted else '不计入统计' if not eligible
                      else '已恢复完整' if outcome == '完整交付' else '仍未完整')
    result = {'metadata': {'dashboard_version': 1, 'task_outcome': outcome, 'repair_attempted': attempted,
                           'repair_outcome': repair_outcome}, 'scores': []}
    if eligible:
        score = 100 if outcome == '完整交付' else 0
        result['scores'].append({'name': 'task_completion_pct', 'value': score, 'reason': _COMPLETION_REASON})
        if attempted:
            result['scores'].append({'name': 'repair_recovery_pct', 'value': score, 'reason': _RECOVERY_REASON})
    return result
