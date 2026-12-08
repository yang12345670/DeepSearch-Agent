"""Final delivery checks. Domain rules stay authoritative; review is fallible.

This module cannot execute tools or grant new capabilities. Targeted repair is
owned by the dispatcher and bounded by the runner's existing run budget.
"""
from __future__ import annotations

from copy import deepcopy
import json

from app.config import settings
from app.contracts import RunControlError
from app.harness.claim_review import CLAIM_REVIEW_PROMPT, add_claim_schema, answer_blocks, review_claims
from app.harness.context import count_tokens

_STATES = ('passed', 'failed', 'unverified')
_STATE_SCHEMA = {'type': 'string', 'enum': list(_STATES)}
_COVERAGE_REVIEW = (
    '\n\nReturn coverage as an object keyed by the exact string keys in requirements. '
    'Include every key, including "0" for the full original query. '
    'Each value contains only status and reason; the key identifies the requirement, '
    'so do not return an array or a separate integer index field.'
)
_COVERAGE_ROW_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['status', 'reason'],
    'properties': {'status': _STATE_SCHEMA, 'reason': {'type': 'string'}},
}
_PRE_EXPORT_REVIEW = (
    '\n\nThis is the pre-export content review. Check all substantive requirements and claims in the answer. '
    'Artifact delivery is checked separately by Runtime after this review. '
    'Do not treat the absence of a requested file at this stage as a coverage gap.'
)
REVIEW_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['coverage', 'support'],
    'properties': {
        'coverage': {'type': 'object', 'additionalProperties': False,
                     'properties': {}, 'required': []},
        'support': {'type': 'object', 'additionalProperties': False,
                    'required': ['status', 'reason', 'needs_sources', 'evidence_ids'],
                    'properties': {'status': _STATE_SCHEMA, 'reason': {'type': 'string'},
                                   'needs_sources': {'type': 'boolean'},
                                   'evidence_ids': {'type': 'array', 'items': {'type': 'string'}}}},
    },
}


def _review_schema(requirements, blocks=None, evidence=()):
    """Make every requested coverage verdict mandatory on the provider wire."""
    schema = deepcopy(REVIEW_SCHEMA)
    coverage = schema['properties']['coverage']
    coverage['properties'] = {str(index): deepcopy(_COVERAGE_ROW_SCHEMA)
                              for index in range(len(requirements))}
    coverage['required'] = list(coverage['properties'])
    if blocks is not None:
        add_claim_schema(schema, blocks, evidence)
    return schema


def _answer_citations(citations, evidence):
    """Keep delivered citation IDs distinct from deduplicated review addresses."""
    mapped = []
    for citation in citations:
        if not isinstance(citation, dict):
            continue
        identity = citation.get('id')
        source = citation.get('source') or citation.get('source_url')
        text = citation.get('text') or citation.get('snippet')
        if (type(identity) not in (int, str) or not str(identity).strip()
                or not isinstance(source, str) or not source.strip()):
            continue
        same_source = [item for item in evidence if item['source'] == source]
        exact = [item['id'] for item in same_source if item['text'] == text]
        matches = exact or [item['id'] for item in same_source
                           if isinstance(text, str) and text.strip() and text in item['text']]
        mapped.append({'id': str(identity), 'source': source, 'evidence_ids': matches})
    return mapped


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

    def evaluate(self, request, result, *, context=None, artifact_delivery_deferred=False):
        if artifact_delivery_deferred:
            return self._evaluate(result, review=lambda: self._semantic(
                request, result, context, artifact_delivery_deferred=True))
        return self._evaluate(result, review=lambda: self._semantic(request, result, context))

    def recheck_delivery(self, result, report, *, answer_changed):
        """Inspect final delivery and carry forward the assessed content's review."""
        semantic = [item for item in report['checks'] if item['id'].startswith('semantic:')]
        if answer_changed:
            # An evidence-only replacement cannot inherit confirmed coverage from
            # removed prose. The original failed or unverified checks still apply.
            semantic = [
                {**item, 'status': 'unverified', 'repairable': False,
                 'reason': '交付内容已更新，原核对通过项仍待确认。'} if item['status'] == 'passed' else item
                for item in semantic
            ]
        return self._evaluate(result, review=lambda: semantic)

    def _evaluate(self, result, *, review):
        validation = result.validation or {}
        state = getattr(self.model, 'state', None)
        progress = getattr(state, 'evidence_progress', lambda: [])()
        if progress:
            # Runtime coverage is authoritative even if an agent drops its
            # validation metadata or a later model claims the answer is done.
            result.validation['evidence_processing'] = progress
            checks = result.validation.setdefault('checks', [])
            keys = {'evidence-processing:' + p['result_id'] for p in progress}
            checks[:] = [c for c in checks if c.get('id') not in keys]
            for p in progress:
                done = p.get('status') == 'complete'
                reason = ('' if done else
                          f"证据 {p['result_id']} 已处理 {p.get('processed_segments', 0)}/{p.get('total_segments', 0)} 段；"
                          f"{p.get('message') or '处理尚未完成。'}")
                checks.append(check('evidence-processing:' + p['result_id'], '证据分批处理',
                                    'passed' if done else 'failed', reason))
            validation = result.validation
        pending = any(p.get('status') != 'complete' for p in progress)
        pending = pending or any(c.get('required', True) and c.get('status') != 'passed' and
                                 (str(c.get('id', '')).startswith('evidence-processing:') or
                                  c.get('id') == 'team:evidence-handoff')
                                 for c in validation.get('checks', []))
        if pending:
            result.artifacts = []
            result.workflow_status = 'partial'
            if not result.answer.strip():
                result.answer = '本次证据处理未完成，暂不能给出完整结论。'
        kind = validation.get('kind')
        if not pending and (kind == 'clarify' or (result.routing or {}).get('status') == 'clarify'):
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
        if result.answer.strip() and not pending:
            semantic = review()
            # A conversational turn can traverse RAG with no retrieved sources.
            # Keep that diagnostic, but only require retrieval when the final
            # review says the answer's claims actually need external evidence.
            if kind == 'rag' and any(c['id'] == 'semantic:support' and c['status'] == 'passed'
                                     and c.get('requires_sources') is False for c in semantic):
                for item in checks:
                    if item['id'].endswith('rag.evidence'):
                        item['required'], item['repairable'] = False, False
            checks.extend(semantic)
        if pending:
            for item in checks:
                item['repairable'] = False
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

    def _semantic(self, request, result, context, *, artifact_delivery_deferred=False):
        validation = result.validation or {}
        requirements = list(dict.fromkeys([request.query, *[
            v for v in validation.get('requirements', []) if isinstance(v, str) and v.strip()]]))
        payload = dict(query=request.query, requirements=dict(enumerate(requirements)), answer=result.answer,
                       scope=result.parameters or {}, previous_scope=getattr(context, 'previous_scope', None),
                       recent_conversation=(getattr(context, 'history', None) or [])[-2:],
                       artifacts=result.artifacts, evidence=[], evidence_omitted=False,
                       answer_citations=[])
        blocks = answer_blocks(result.answer)
        payload['answer_blocks'] = blocks
        schema = _review_schema(requirements, blocks)
        system_prompt = self.config.harness_acceptance_system_prompt + _COVERAGE_REVIEW + CLAIM_REVIEW_PROMPT
        if artifact_delivery_deferred:
            system_prompt += _PRE_EXPORT_REVIEW
            payload['artifact_delivery_deferred'] = True
        budget = int(self.config.context_window_tokens * self.config.harness_acceptance_input_ratio)
        def fits():
            return (count_tokens(system_prompt + json.dumps(schema))
                    + count_tokens(json.dumps(payload, ensure_ascii=False)) <= budget)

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
        payload['answer_citations'] = _answer_citations(result.citations, payload['evidence'])
        schema = _review_schema(requirements, blocks, payload['evidence'])
        if not fits():
            # Full originals, citation mapping AND the dynamic quote enum must
            # fit together. Never budget only the answer/source payload.
            result.artifacts = []
            return [check('semantic:evidence-budget', '回答与证据核对', 'unverified',
                          '完整证据超过本次验收的上下文预算，最终核对未完成；未交付完整 PDF。')]
        try:
            review = self.model.generate_json(system_prompt=system_prompt,
                                              user_message=json.dumps(payload, ensure_ascii=False), schema=schema)
            return self._review_checks(review, requirements, payload['evidence'], validation.get('kind'),
                                       blocks=blocks)
        except RunControlError:
            state = getattr(self.model, 'state', None)
            if state is not None and state.cancelled.is_set():
                raise
            reason = '运行预算或时限已到，保留现有结果；最终核对未完成。'
        except Exception:
            reason = '最终核对未完成或返回格式无效，现有结果尚未通过验收。'
        return [check('semantic:review', '回答与证据核对', 'unverified', reason)]

    @staticmethod
    def _review_checks(review, requirements, evidence, kind, *, blocks=None):
        if not isinstance(review, dict) or not isinstance(review.get('coverage'), (dict, list)):
            raise ValueError('Invalid review')
        rows = review['coverage']
        if isinstance(rows, dict):
            if set(rows) != {str(index) for index in range(len(requirements))}:
                raise ValueError('Incomplete coverage review')
            if any(not isinstance(row, dict) or set(row) != {'status', 'reason'} for row in rows.values()):
                raise ValueError('Invalid coverage')
            rows = [{'requirement': index, **rows[str(index)]} for index in range(len(requirements))]
        # Historical/internal reviewers may still use the list representation.
        # Real provider responses must pass the closed object wire schema first.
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
        integrity_valid = set(refs).issubset(known)
        if state == 'passed' and (support['needs_sources'] or kind == 'skill') and not refs:
            integrity_valid = False
        if not integrity_valid:
            reason = '；'.join(filter(None, [reason,
                '未取得足以支持回答的原始证据，或核对引用了不存在的证据。']))
        details = {}
        if blocks is not None:
            claim_state, claim_reason, claims, claim_integrity = review_claims(
                review.get('claim_review'), blocks, evidence,
                requires_sources=support['needs_sources'] or kind == 'skill')
            details['claim_reviews'] = claims
            integrity_valid = integrity_valid and claim_integrity
            # An invalid audit cannot authorize repair. With a complete valid
            # audit, a proved error remains repairable even if another semantic
            # dimension is unknown. Unknowns can never make an answer pass.
            states = (state, claim_state)
            state = ('failed' if 'failed' in states else 'unverified'
                     if 'unverified' in states else 'passed')
            reason = '；'.join(dict.fromkeys(filter(None, [reason, claim_reason])))
        if not integrity_valid:
            state = 'unverified'
        checks.append(check('semantic:support', '结论与原始证据', state, reason,
                            repairable=kind == 'rag' and state == 'failed',
                            requires_sources=support['needs_sources'] or kind == 'skill', **details))
        return checks


def finalize_result(result, report, repairs):
    report['repairs'] = repairs
    report['repair_attempts'] = len(repairs)
    result.acceptance, result.workflow_status = report, report['status']
    if report['status'] in {'partial', 'blocked'}:
        # Metadata is removed from model history, so a small textual caveat must
        # remain in the answer itself as well as in the UI's structured report.
        notes = list(dict.fromkeys((c.get('reason') or c['label']).rstrip('。；; \n') for c in report['gaps']))
        # A domain failure and the root coverage gate may explain the same gap.
        # Prefer the fuller explanation, which also includes processed counts.
        notes = [note for note in notes if not any(note != other and note in other for other in notes)]
        if notes:
            summary = '；'.join(n.replace('\n', ' ')[:240] for n in notes[:3])
            if len(notes) > 3:
                summary += f'；另有 {len(notes) - 3} 项，见验收详情'
            result.answer += '\n\n> 验收未全部通过：' + summary + '。'
    return result
