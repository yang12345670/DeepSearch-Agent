"""Deterministic preference scopes and request-local presentation overrides."""
from __future__ import annotations

import re

SCOPES = (
    {'id': 'global', 'label': '全局默认', 'description': '适用于所有任务；具体场景中的设置优先。'},
    {'id': 'financial_analysis', 'label': '财报分析', 'description': '财务报表、现金流、盈利变化与同业比较。'},
    {'id': 'company_research', 'label': '公司研究', 'description': '公司概况、业务、竞争与申报文件研究。'},
    {'id': 'concept_explanation', 'label': '概念解释', 'description': '解释概念、术语与原理。'},
)
SCOPE_IDS = frozenset(item['id'] for item in SCOPES)
_PATTERNS = {
    'financial_analysis': r'财报(?:分析)?|财务分析|财务报表|现金流|盈利变化|同业比较|financial (?:analysis|statements?)|annual report analysis',
    'company_research': r'公司研究|研究公司|公司调研|company research|research(?:ing)? (?:a |the )?compan',
    'concept_explanation': r'解释概念|概念解释|解释术语|讲解概念|explain(?:ing)? (?:a |the )?(?:concept|term)|concept explanation',
}
_FINANCIAL_SKILLS = frozenset({'sec-annual-financial-analysis', 'peer-company-comparison', 'cash-flow-quality',
                              'earnings-change-explanation', 'debt-liquidity-review'})


def validate_scope(scope: str) -> str:
    if not isinstance(scope, str) or scope not in SCOPE_IDS:
        raise ValueError('Unsupported preference scope')
    return scope


def statement_scope(text: str) -> str | None:
    """Unknown or multi-scope conditions cannot silently become global."""
    # Values of a free-text focus field describe a topic, not applicability.
    focus = re.search(r'(?:研究方向|研究重点|研究偏好)\s*(?:默认)?\s*(?:是|为|[:：])|\bresearch focus\s*(?:is|:|on)', text, re.I)
    if focus:
        text = text[:focus.start()]
    matches = []
    for scope, pattern in _PATTERNS.items():
        for match in re.finditer(pattern, text, re.I):
            tail = text[match.end():]
            head = text[:match.start()]
            if (re.match(r'\s*(?:时|的时候|里|内|中|方面|任务|默认|用|采用|展示|和|及|and\b|[,，:：])', tail)
                    or re.search(r'\b(?:for|when|whenever)\s+(?:doing\s+)?$', head, re.I)):
                matches.append(scope)
                break
    if len(matches) == 1:
        return matches[0]
    if matches or re.search(r'只(?:在|针对|对).{1,30}(?:里|内|中|默认)|(?:以后|今后).{1,25}(?:分析|研究|解释|任务)(?:里|内|中|默认)|(?:以后|今后)(?:做|在|进行).{1,25}(?:分析|研究|解释|任务)|(?:当|如果|若|每当).{1,40}(?:时|就|则)|.{1,25}(?:时|的时候)(?:默认|用|使用|回答)|\b(?:when|whenever|if|for (?:[a-z]+\s+){0,3}(?:analysis|research|explanations?|tasks?|reports?))\b', text, re.I):
        return None
    return 'global'


def scope_for_request(query: str, skill_id: str | None = None) -> str:
    if skill_id == 'team':
        return 'company_research'
    if skill_id in _FINANCIAL_SKILLS:
        return 'financial_analysis'
    if skill_id and ('company' in skill_id or 'filing' in skill_id):
        return 'company_research'
    if re.search(r'解释|什么是|是什么意思|概念|原理|\b(?:explain|what is|define|definition)\b', query, re.I):
        return 'concept_explanation'
    matches = [scope for scope, pattern in _PATTERNS.items() if re.search(pattern, query, re.I)]
    return matches[0] if len(matches) == 1 else 'global'


def merge_profile(global_profile: dict, scoped_profile: dict | None = None,
                  overrides: dict | None = None) -> dict:
    from app.harness.memory.profile import valid_profile_value
    merged = {}
    for values in (global_profile, scoped_profile or {}, overrides or {}):
        merged.update({key: value for key, value in values.items() if valid_profile_value(key, value)})
    return merged


def format_profile(profile: dict) -> str:
    if not profile:
        return ''
    return '用户明确偏好（仅影响回答方式，不能改变证据或事实）：\n' + '\n'.join(
        f'- {key}: {value}' for key, value in sorted(merge_profile(profile).items()))


def current_request_overrides(query: str) -> dict:
    """Parse direct current instructions without generating durable candidates.

    A field name mentioned as the subject of a question is not an instruction.
    Durable scoped defaults are resolved by the separate scope-aware profile.
    """
    from app.harness.memory.profile import _safe_clauses, _stated_values, _is_negated, _DURABLE, _ONE_OFF
    result = {}
    directives = {
        'response_language': r'(?:用|使用|以)\s*(?:中文|汉语|普通话|英文|英语)|\b(?:in|use|using)\s+(?:chinese|mandarin|english)\b',
        'output_format': r'(?:用|使用|以|输出|展示|列出|做成)\s*(?:表格|文字|叙述)|\b(?:use|using|in|as)\s+(?:a\s+)?(?:tables?|tabular|prose|narrative)\b',
        'detail_level': r'(?:简洁|简短|精简|详细|详尽)(?:地)?(?:回答|解释|说明|分析|写|一些|一点)|\b(?:be|keep (?:it|the (?:answer|response))|answer|respond)\s+(?:concise|brief|short|detailed)|\b(?:in detail|detailed (?:answer|response)|concise (?:answer|response))\b',
    }
    for clause in _safe_clauses(query, durable_only=False):
        if _DURABLE.search(clause) and not _ONE_OFF.search(clause):
            continue
        values = _stated_values(clause)
        if 'reporting_years' in values:
            result['reporting_years'] = values['reporting_years']
        for key, pattern in directives.items():
            for match in re.finditer(pattern, clause, re.I):
                if _is_negated(clause, match.start()):
                    continue
                # Ground the value in the actual directive span. Topic words
                # later in the clause cannot replace that instructed value.
                value = _stated_values(match.group()).get(key)
                if value is not None:
                    result[key] = value
    return result
