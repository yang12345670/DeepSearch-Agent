"""Final delivery checks. Domain rules stay authoritative; review is fallible.

This module cannot execute tools or grant new capabilities. Targeted repair is
owned by the dispatcher and bounded by the runner's existing run budget.
"""
from __future__ import annotations

import json

from app.config import settings
from app.contracts import RunControlError
from app.harness.context import count_tokens

_STATES = ('passed', 'failed', 'unverified')
_STATE_SCHEMA = {'type': 'string', 'enum': list(_STATES)}
REVIEW_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['coverage', 'support'],
    'properties': {
        'coverage': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['requirement', 'status', 'reason'],
            'properties': {'requirement': {'type': 'integer'}, 'status': _STATE_SCHEMA,
                           'reason': {'type': 'string'}}}},
        'support': {'type': 'object', 'additionalProperties': False,
                    'required': ['status', 'reason', 'needs_sources', 'evidence_ids'],
                    'properties': {'status': _STATE_SCHEMA, 'reason': {'type': 'string'},
                                   'needs_sources': {'type': 'boolean'},
                                   'evidence_ids': {'type': 'array', 'items': {'type': 'string'}}}},
    },
}


def check(identity, label, status, reason='', *, repairable=False, required=True, **extra):
    return dict(id=identity, label=label, status=status, reason=reason,
                repairable=repairable, required=required, **extra)


def report_for(result, checks):
    gaps = [c for c in checks if c.get('required', True) and c['status'] != 'passed']
    status = ('blocked' if not result.answer.strip() or result.workflow_status == 'blocked'
              else 'partial' if gaps else 'complete')
    return dict(status=status, checks=checks,
                completed=[c['label'] for c in checks if c.get('required', True) and c['status'] == 'passed'],
                gaps=gaps, repair_attempts=0, repairs=[])


class ResultAcceptance:
    def __init__(self, *, model, artifact_inspector=None, config=settings):
        self.model, self.artifact_inspector, self.config = model, artifact_inspector, config

    def evaluate(self, request, result, *, context=None):
        validation = result.validation or {}
        kind = validation.get('kind')
        if kind == 'clarify' or (result.routing or {}).get('status') == 'clarify':
            return dict(status='clarify', checks=[], completed=[], gaps=[], repair_attempts=0, repairs=[])
        checks = [check('answer', '回答内容', 'passed' if result.answer.strip() else 'failed',
                        '' if result.answer.strip() else '未生成可交付的回答。')]
        if kind not in {'skill', 'rag', 'react', 'chat'}:
            checks.append(check('validation', '执行结果检查', 'unverified', '该执行路径没有提供验收信息。'))
        for item in validation.get('checks', []):
            if not isinstance(item, dict) or not item.get('id') or item.get('status') not in _STATES:
                checks.append(check('validation:invalid', '执行结果检查', 'unverified', '执行检查格式不完整。'))
                continue
            checks.append(check(str(item['id']), str(item.get('label') or item['id']), item['status'],
                                str(item.get('reason') or ''), repairable=item.get('repairable') is True,
                                required=item.get('required', True) is not False,
                                **({'requirement': item['requirement']} if isinstance(item.get('requirement'), str) else {})))
        # Existing domain partial status is a floor, never lifted by a model vote.
        if result.workflow_status in {'partial', 'blocked'} and not any(
                c.get('required', True) and c['status'] != 'passed' for c in checks):
            checks.append(check('execution', '执行覆盖范围', 'unverified', '执行路径尚未完成请求的全部内容。'))
        self._artifacts(result, checks)
        if result.answer.strip():
            semantic = self._semantic(request, result, context)
            # A conversational turn can traverse RAG with no retrieved sources.
            # Keep that diagnostic, but only require retrieval when the final
            # review says the answer's claims actually need external evidence.
            if kind == 'rag' and any(c['id'] == 'semantic:support' and c['status'] == 'passed'
                                     and c.get('requires_sources') is False for c in semantic):
                for item in checks:
                    if item['id'].endswith('rag.evidence'):
                        item['required'], item['repairable'] = False, False
            checks.extend(semantic)
        return report_for(result, checks)

    def _artifacts(self, result, checks):
        valid = []
        failures = []
        for index, artifact in enumerate(result.artifacts):
            try:
                outcome = self.artifact_inspector.inspect(artifact) if self.artifact_inspector else {
                    'status': 'unverified', 'reason': '文件校验服务不可用。'}
            except Exception:
                outcome = {'status': 'unverified', 'reason': '文件校验未完成。'}
            state = outcome.get('status') if outcome.get('status') in _STATES else 'unverified'
            item = check(f'artifact:{index}', '导出文件', state, str(outcome.get('reason') or ''))
            checks.append(item)
            if state == 'passed':
                valid.append(artifact)
            else:
                failures.append({**item, 'artifact_type': artifact.get('type') if isinstance(artifact, dict) else None})
        # A repaired answer may omit an invalid download. That does not repair
        # the artifact. Preserve its failure until a valid replacement exists.
        replaced_types = {a.get('type') for a in valid}
        for old in result.validation.get('_artifact_failures', []):
            if old.get('artifact_type') not in replaced_types and old not in failures:
                failures.append(old)
                checks.append({k: v for k, v in old.items() if k != 'artifact_type'})
        result.validation['_artifact_failures'] = failures
        # Never expose a broken or outside-root download link as a deliverable.
        result.artifacts = valid
        for required in result.validation.get('requested_artifacts', []):
            if required not in replaced_types:
                checks.append(check(f'artifact:required:{required}', f'{required.upper()} 导出', 'failed',
                                    '请求的文件尚未生成或未通过文件校验。'))

    def _semantic(self, request, result, context):
        validation = result.validation or {}
        requirements = list(dict.fromkeys([request.query, *[
            v for v in validation.get('requirements', []) if isinstance(v, str) and v.strip()]]))
        payload = dict(query=request.query, requirements=dict(enumerate(requirements)), answer=result.answer,
                       scope=result.parameters or {}, previous_scope=getattr(context, 'previous_scope', None),
                       recent_conversation=(getattr(context, 'history', None) or [])[-2:],
                       artifacts=result.artifacts, evidence=[], evidence_omitted=False)
        budget = int(self.config.context_window_tokens * self.config.harness_acceptance_input_ratio)
        overhead = count_tokens(self.config.harness_acceptance_system_prompt + json.dumps(REVIEW_SCHEMA))

        def fits():
            return overhead + count_tokens(json.dumps(payload, ensure_ascii=False)) <= budget

        if not fits():
            return [check('semantic:review', '回答与证据核对', 'unverified', '完整回答超过本次验收的上下文预算，未截断后冒充已验证。')]
        originals = validation.get('evidence') or result.citations
        seen = set()
        for item in originals:
            if not isinstance(item, dict):
                continue
            text, source = item.get('text'), item.get('source') or item.get('source_url')
            if not isinstance(text, str) or not text.strip() or not isinstance(source, str) or not source.strip():
                continue
            if (source, text) in seen:
                continue
            seen.add((source, text))
            evidence = dict(id=f'E{len(payload["evidence"]) + 1}', source=source, text=text)
            payload['evidence'].append(evidence)
            if not fits():
                payload['evidence'].pop()
                payload['evidence_omitted'] = True
        try:
            review = self.model.generate_json(system_prompt=self.config.harness_acceptance_system_prompt,
                                              user_message=json.dumps(payload, ensure_ascii=False), schema=REVIEW_SCHEMA)
            return self._review_checks(review, requirements, payload['evidence'], validation.get('kind'))
        except RunControlError:
            state = getattr(self.model, 'state', None)
            if state is not None and state.cancelled.is_set():
                raise
            reason = '运行预算或时限已到，保留现有结果；最终核对未完成。'
        except Exception:
            reason = '最终核对未完成或返回格式无效，现有结果尚未通过验收。'
        return [check('semantic:review', '回答与证据核对', 'unverified', reason)]

    @staticmethod
    def _review_checks(review, requirements, evidence, kind):
        if not isinstance(review, dict) or not isinstance(review.get('coverage'), list):
            raise ValueError('Invalid review')
        rows = review['coverage']
        if any(not isinstance(r, dict) or type(r.get('requirement')) is not int for r in rows):
            raise ValueError('Invalid coverage')
        indexes = [r['requirement'] for r in rows]
        if sorted(indexes) != list(range(len(requirements))):
            raise ValueError('Incomplete coverage review')
        checks = []
        for row in sorted(rows, key=lambda r: r['requirement']):
            if row.get('status') not in _STATES or not isinstance(row.get('reason'), str):
                raise ValueError('Invalid coverage state')
            topic = requirements[row['requirement']]
            checks.append(check(f'semantic:coverage:{row["requirement"]}', topic, row['status'], row['reason'],
                                requirement=topic, repairable=kind == 'rag' and row['status'] == 'failed'))
        support = review.get('support')
        if not isinstance(support, dict) or support.get('status') not in _STATES or type(support.get('needs_sources')) is not bool:
            raise ValueError('Invalid support')
        refs = support.get('evidence_ids')
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs) or not isinstance(support.get('reason'), str):
            raise ValueError('Invalid evidence references')
        state, reason = support['status'], support['reason']
        known = {e['id'] for e in evidence}
        if state == 'passed' and (not set(refs).issubset(known) or (
                (support['needs_sources'] or kind == 'skill') and not refs)):
            state, reason = 'unverified', '未取得足以支持回答的原始证据，或核对引用了不存在的证据。'
        checks.append(check('semantic:support', '结论与原始证据', state, reason,
                            repairable=kind == 'rag' and state == 'failed',
                            requires_sources=support['needs_sources'] or kind == 'skill'))
        return checks


def finalize_result(result, report, repairs):
    report['repairs'] = repairs
    report['repair_attempts'] = len(repairs)
    result.acceptance, result.workflow_status = report, report['status']
    if report['status'] in {'partial', 'blocked'}:
        # Metadata is removed from model history, so a small textual caveat must
        # remain in the answer itself as well as in the UI's structured report.
        notes = list(dict.fromkeys(c.get('reason') or c['label'] for c in report['gaps']))
        if notes:
            summary = '；'.join(n.replace('\n', ' ')[:240] for n in notes[:3])
            if len(notes) > 3:
                summary += f'；另有 {len(notes) - 3} 项，见验收详情'
            result.answer += '\n\n> 验收未全部通过：' + summary + '。'
    return result
