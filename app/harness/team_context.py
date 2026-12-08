"""Bound team handoffs without treating peer drafts as original source evidence."""
from __future__ import annotations

from copy import deepcopy
import json
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.harness.context import count_tokens
from app.harness.memory.compaction import ContextOverflowError
from app.runtime.models.structured import structured_request


class _SynthesisModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class _SynthesisParagraph(_SynthesisModel):
    text: str = Field(min_length=1, max_length=1200, description='Qualitative prose only; no citation markers, financial figures, raw links or copied numeric quotations.')
    citation_ids: list[int] = Field(min_length=1, max_length=8, description='Global numeric evidence citation_id values supporting this paragraph; never E mailbox IDs.')


class _SynthesisSection(_SynthesisModel):
    heading: str = Field(min_length=1, max_length=100, description='Plain heading without Markdown, numbering or citation markers.')
    paragraphs: list[_SynthesisParagraph] = Field(min_length=1, max_length=4)


class TeamSynthesisResult(_SynthesisModel):
    sections: list[_SynthesisSection] = Field(min_length=1, max_length=6)


def render_team_synthesis(raw, evidence):
    """Render citation syntax in code; only supplied original IDs are eligible."""
    try:
        response = TeamSynthesisResult.model_validate(raw)
    except ValidationError:
        raise ValueError('invalid_schema') from None
    known = {item['citation_id'] for item in evidence}
    parts = []
    for section in response.sections:
        heading = section.heading.strip()
        if not heading or '\n' in heading or '\r' in heading:
            raise ValueError('invalid_heading')
        if any(marker in heading for marker in ('[', ']', '【', '】')):
            raise ValueError('inline_citation')
        parts.append('## ' + heading)
        for paragraph in section.paragraphs:
            text = paragraph.text.strip()
            if not text:
                raise ValueError('empty_paragraph')
            if any(marker in text for marker in ('[', ']', '【', '】')):
                raise ValueError('inline_citation')
            refs = paragraph.citation_ids
            if len(refs) != len(set(refs)) or not set(refs).issubset(known):
                raise ValueError('unknown_or_duplicate_citation_ids')
            parts.append(text + ' ' + ' '.join(f'[{ref}]' for ref in refs))
    return '\n\n'.join(parts)


def prepare_team_payload(payload, *, config, prompt='', schema=None, reserve_tokens=0):
    budget = int(config.context_window_tokens * config.team_context_ratio)
    if schema is not None:
        prompt = json.dumps(structured_request(system_prompt=prompt, user_message='', schema=schema), ensure_ascii=False)
    overhead = count_tokens(prompt) + max(0, reserve_tokens)

    value = deepcopy(payload)
    evidence = value.pop('evidence', [])
    working_notes = {
        key: value.pop(key)
        for key in ('known_limitations', 'peer_messages', 'findings', 'recent_history')
        if key in value
    }
    previous_assessment = value.pop('previous_assessment', None)
    financial_appendix = value.pop('financial_appendix', '')
    if financial_appendix:
        value['financial_appendix'] = 'Code will append the financial tables to the final answer.'
    for finding in working_notes.get('findings', []):
        finding.pop('local_citations', None)
        if financial_appendix and finding.get('agent') == 'finance':
            finding.pop('answer', None)

    value.update(evidence=[], evidence_omitted=False, working_notes_omitted=False)

    def fits():
        return overhead + count_tokens(json.dumps(value, ensure_ascii=False)) <= budget

    def admit_records(key, records):
        selected = []
        value[key] = selected
        for record in reversed(records):
            selected.insert(0, record)
            if not fits():
                selected.pop(0)
        return len(selected) < len(records)

    if not fits():
        raise ContextOverflowError('当前请求与必要交接信息超过团队上下文预算。请缩短请求或调大模型窗口。')

    # Source-linked processing notes and deterministic financial records are
    # mandatory. Dropping an old record can drop the qualification or contrary
    # evidence that changes the conclusion. Only peer drafts are optional.
    value['evidence'] = evidence
    if not fits():
        raise ContextOverflowError('已处理的来源证据超过团队交接预算；尚未完成完整交接，不能生成综合结论或 PDF。')
    if previous_assessment is not None:
        value['previous_assessment'] = previous_assessment
        if not fits():
            del value['previous_assessment']
            value['working_notes_omitted'] = True
    for key, records in working_notes.items():
        if admit_records(key, records):
            value['working_notes_omitted'] = True
        if not value[key] and not fits():
            del value[key]
    return value
