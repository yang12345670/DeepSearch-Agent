"""Explicit user preferences: canonical values, grounded extraction and provenance.

Only the current human query is an extraction source. Quoted/document text is
excluded before interpreting durable intent; model suggestions must be grounded
in the same safe text. This module never extracts assistant/tool conclusions.
"""
from __future__ import annotations

import json
import logging
import re
import math

from app.harness.memory.preference_scope import SCOPE_IDS, statement_scope

from app.config import settings
from app.contracts import RunControlError
from app.harness.budgets import ContextBudgetPolicy
from app.harness.context import count_tokens

logger = logging.getLogger(__name__)
PROFILE_KEYS = frozenset({'reporting_years', 'response_language', 'detail_level', 'output_format', 'research_focus'})
PROFILE_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'properties': {'preferences': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'memory_key': {'type': 'string', 'enum': sorted(PROFILE_KEYS)},
            'value': {'anyOf': [{'type': 'integer', 'minimum': 1, 'maximum': 10},
                                {'type': 'string', 'minLength': 1, 'maxLength': 200}]},
            'source_quote': {'type': 'string', 'minLength': 1},
        }, 'required': ['memory_key', 'value', 'source_quote'],
    }}}, 'required': ['preferences'],
}


def valid_profile_value(key, value) -> bool:
    if not isinstance(key, str):
        return False
    if key == 'reporting_years':
        return type(value) is int and 1 <= value <= 10
    if key == 'research_focus':
        return isinstance(value, str) and value == value.strip() and 0 < len(value) <= 200
    choices = {'response_language': {'zh', 'en'}, 'detail_level': {'concise', 'detailed'},
               'output_format': {'table', 'narrative'}}
    return key in choices and isinstance(value, str) and value in choices[key]


def valid_profile_metadata(metadata: dict) -> bool:
    """Only grounded chat events or backend-authored UI edits are typed defaults."""
    if not isinstance(metadata, dict) or metadata.get('explicit') is not True:
        return False
    scope = metadata.get('scope', 'global')
    if not isinstance(scope, str) or scope not in SCOPE_IDS:
        return False
    key, value = metadata.get('memory_key'), metadata.get('value')
    if not isinstance(key, str):
        return False
    deleted = metadata.get('deleted', False)
    if not (valid_profile_value(key, value) or
            (deleted is True and value is None and key in PROFILE_KEYS and metadata.get('source') == 'explicit_ui')):
        return False
    if not isinstance(metadata.get('user_id'), str) or not metadata['user_id']:
        return False
    if not isinstance(metadata.get('source_quote'), str) or not metadata['source_quote'].strip():
        return False
    observed = metadata.get('observed_at')
    if observed is not None and (type(observed) not in (float, int) or not math.isfinite(observed) or observed <= 0):
        return False
    if metadata.get('source') == 'explicit_ui':
        return observed is not None and metadata.get('session_id') is None and metadata.get('source_message_id') is None
    return (metadata.get('source') in {'explicit_user', 'llm_extraction'} and not deleted
            and isinstance(metadata.get('session_id'), str) and bool(metadata['session_id'])
            and type(metadata.get('source_message_id')) is int and metadata['source_message_id'] > 0)


_DURABLE = re.compile(r'默认|以后|今后|偏好|记住|研究方向|研究重点|\bresearch focus\b|\b(?:default|from now on|prefer|preference|remember|always)\b', re.I)
_ONE_OFF = re.compile(r'本次|这次|此次|仅(?:限)?本轮|只(?:在|用)?这|\b(?:this (?:time|request|task|turn|report)|for now|just (?:this|once))\b', re.I)
_DOCUMENT = re.compile(
    r'翻译|引用|摘录|原文|(?:分析|解释|总结)这(?:句|段)话|'
    r'(?:文档|材料|报告)(?:内容|写着|说|如下)|以下(?:是)?(?:文档|材料)|'
    r'\b(?:translate|quotation|quoted|(?:summarize|analyse|analyze|explain) (?:this|the) (?:sentence|text|passage)|'
    r'(?:document|report|article)\s+(?:says|reads|states))\b', re.I)
_NOT_STATEMENT = re.compile(
    r'是否|是不是|能否|从未说|没(?:有)?说|不要记住|别记住|并非.*偏好|'
    r'(?:用户|助手|工具)(?:说|回复)[:：]|(?:^|\s)(?:assistant|tool|system|user)\s*[:：]|'
    r'\b(?:do I|did I|should I|what|whether|if I|do not remember|don.t remember|never said)\b', re.I)
_DIRECT_STATEMENT = re.compile(
    r'^(?:(?:纠正|更正)(?:一下)?[，,:：]\s*)?(?:请\s*)?(?:记住|以后|今后|默认|把(?:我的)?默认|将(?:我的)?默认|'
    r'我(?:的)?偏好|我(?:更)?喜欢|我的研究(?:方向|重点))|'
    r'^(?:please\s+)?(?:from now on\b|remember\b|I\s+(?:(?:would\s+)?prefer|always)\b|'
    r'my\s+(?:default|preference|research focus)\b|(?:change|set)\s+my\s+default\b|'
    r'default\b|(?:use|answer|respond|write)\b)', re.I)
_NEGATED_CHANGE = re.compile(
    r'(?:不要|别|勿|不再)[^,，:：]{0,16}(?:改|调整|设置|变更|记住)|'
    r'\b(?:do not|don.t|never)\s+(?:\w+\s+){0,3}(?:change|alter|modify|set|replace|remember)\b', re.I)
_SUPPLIED_CONTENT_START = re.compile(
    r'^(?:please\s+)?(?:summarize|analyse|analyze|explain|review|translate|read)\b|'
    r'^(?:请)?(?:总结|分析|解释|翻译|阅读|审阅)(?:以下|下面|这|此)', re.I)


def _eligible_statement(text: str) -> bool:
    """Allow only direct affirmative user assertions/commands, not mentions.

    Eligibility is shared by deterministic and model routes. A durable word
    appearing inside someone else's text is insufficient. Keep punctuation so
    an interrogative cannot turn into an assertion by losing its question mark.
    """
    return bool(
        _DIRECT_STATEMENT.match(text) and _DURABLE.search(text)
        and not re.search(r'[?？]|(?:吗|么)\s*[。！!]?$', text)
        and not _ONE_OFF.search(text) and not _DOCUMENT.search(text)
        and not _NOT_STATEMENT.search(text) and not _NEGATED_CHANGE.search(text)
    )


def _safe_clause_spans(query: str, *, durable_only: bool = True) -> list[tuple[int, int]]:
    """Retain verbatim spans, masking fenced/quoted/doc text without rejoining it."""
    masked = query
    patterns = [r'```[\s\S]*?(?:```|$)', r'~~~[\s\S]*?(?:~~~|$)',
                r'`[^`\n]*(?:`|$)', r'"[^"\n]*(?:"|$)', r'“[^”]*(?:”|$)', r'「[^」]*(?:」|$)', r'『[^』]*(?:』|$)',
                r'(?<!\w)\'[^\'\n]*\'(?!\w)',
                r'<(?:document|quote|context|tool|assistant)\b[^>]*>[\s\S]*?</(?:document|quote|context|tool|assistant)>',
                r'(?m)^\s*>[^\n]*',
                r'(?:文档|材料|报告)(?:如下|内容|摘录)[:：]\s*\n[\s\S]*$',
                r'(?:以下|下面)(?:是|为)?(?:文档|材料|报告|原文)[:：][\s\S]*$',
                r'\b(?:document|quoted text|report excerpt)\s*:\s*\n[\s\S]*$']
    for pattern in patterns:
        masked = re.sub(pattern, lambda match: '\x00' * len(match.group()), masked, flags=re.I)
    clauses = []
    for match in re.finditer(r'[^。！？!?;；\n.]+[。！？!?;；\n.]?', masked):
        if '\x00' in match.group():
            continue
        raw = query[match.start():match.end()]
        text = raw.strip()
        clause_start = match.start() + len(raw) - len(raw.lstrip())
        # A document-processing introduction scopes the supplied text after it
        # even when its author used a period/newline instead of a colon. Earlier
        # genuine defaults stay eligible; the document body cannot replace them.
        if _SUPPLIED_CONTENT_START.match(text):
            if durable_only or re.search(r'以下|下面|这|此|\b(?:this|following|below|email|text|document|passage|excerpt|sentence|article|report)\b|[:：]\s*$', text, re.I):
                break
        # Unknown paragraph labels (e.g. "Email:") introduce pasted data;
        # later direct-looking body lines must not be promoted to preferences.
        if text.endswith((':', '：')) and not _DIRECT_STATEMENT.match(text):
            break
        if not text:
            continue
        # Split independent scoped instructions without severing an ordinary
        # comma-separated global preference list. Retain exact source spans.
        pieces = re.split(r'[,，](?=\s*(?:(?:解释|讲解)概念|概念解释|公司研究|研究公司|(?:做)?财报分析|when\b|for (?:financial|company|concept)))', text, flags=re.I)
        piece_cursor = 0
        for raw_piece in pieces:
            piece_at = text.index(raw_piece, piece_cursor)
            piece_cursor = piece_at + len(raw_piece)
            piece = raw_piece.strip()
            piece_start = clause_start + piece_at + len(raw_piece) - len(raw_piece.lstrip())
            scope = statement_scope(piece)
            conditional = scope not in (None, 'global') and bool(re.match(
                r'^(?:请)?(?:(?:做)?财报分析|财务分析|解释概念|概念解释|讲解概念|公司研究|研究公司|when\b|for\b)', piece, re.I))
            if durable_only:
                eligible = _eligible_statement(piece) or (conditional and _DURABLE.search(piece) and _eligible_statement('默认' + piece))
            else:
                direct = re.match(r'^(?:请|本次|这次|此次|仅|只|用|使用|以|回答|展示|看|分析|解释|比较|研究|for this|this time|please|use|answer|respond|write|show|analy[sz]e|explain|compare|research)', piece, re.I)
                eligible = bool(direct or _DIRECT_STATEMENT.match(piece)) and not (_DOCUMENT.search(piece) or _NOT_STATEMENT.search(piece) or _NEGATED_CHANGE.search(piece) or re.search(r'[?？]', piece))
            if scope is not None and eligible:
                clauses.append((piece_start, piece_start + len(piece)))
    return clauses


def _safe_clauses(query: str, *, durable_only: bool = True) -> list[str]:
    return [query[start:end] for start, end in _safe_clause_spans(query, durable_only=durable_only)]


_NUMBERS = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
            'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10}


def _is_negated(text: str, start: int) -> bool:
    # A negated default is not an affirmative replacement. Keep comma-separated
    # corrections usable ("不要中文，改用英文"), but reject ambiguous negation.
    prefix = re.split(r'[,，:：]', text[:start])[-1]
    return bool(re.search(
        r'(?:不要|别|不喜欢|不偏好|不是|不用|不再|不需要|不想)[^,，:：]{0,16}$|'
        r'\b(?:not|never|no|rather than|instead of|don.t)\b(?:\s+\w+){0,4}\s*$', prefix, re.I))


def _stated_values(text: str) -> dict:
    """Conservative lexical grounding shared by fallback and model validation."""
    result = {}
    years = list(re.finditer(
        r'(?:最近|近|过去|默认(?:看|用)?|默认(?:年数|报告期|时间范围).{0,12}?(?:改成|改为|设为|为|是))\s*'
        r'([0-9]+|[一二两三四五六七八九十]+)\s*(?:个)?(?:完整)?(?:财)?年|'
        r'\b(?:last|past|recent|latest|default(?:\s+(?:reporting\s+)?(?:window|horizon))?(?:\s+to)?(?:\s+the)?)\s+'
        r'([0-9]+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:(?:complete|reporting|fiscal)\s+)*years?\b', text, re.I))
    years = [match for match in years if not _is_negated(text, match.start())]
    if years:
        number = next(group for group in years[-1].groups() if group is not None).lower()
        value = int(number) if number.isascii() and number.isdigit() else _NUMBERS.get(number)
        if valid_profile_value('reporting_years', value):
            result['reporting_years'] = value
    patterns = {
        'response_language': [(r'中文|汉语|普通话|\b(?:chinese|mandarin)\b', 'zh'), (r'英文|英语|\benglish\b', 'en')],
        'detail_level': [(r'简洁|简短|精简|\b(?:concise|brief|short)\b', 'concise'),
                         (r'详细|详尽|\b(?:detailed|comprehensive|in.depth)\b', 'detailed')],
        'output_format': [(r'表格|\btables?\b|tabular', 'table'), (r'叙述|文字(?:形式|回答)?|\b(?:narrative|prose)\b', 'narrative')],
    }
    for key, choices in patterns.items():
        hits = []
        for pattern, value in choices:
            for match in re.finditer(pattern, text, re.I):
                if _is_negated(text, match.start()):
                    continue
                hits.append((match.start(), value))
        if hits:
            result[key] = max(hits)[1]
    focus = re.search(r'(?:研究方向|研究重点|研究偏好)(?:默认)?\s*(?:是|为|[:：])\s*(.+)|\b(?:my\s+)?research focus\s*(?:is|:|on)\s+(.+)', text, re.I)
    if focus:
        value = next(group for group in focus.groups() if group is not None).strip(' ,，:：。！!;.；')
        if valid_profile_value('research_focus', value):
            result['research_focus'] = value
    return result


def _model_value_is_grounded(key: str, value, quote: str) -> bool:
    if _stated_values(quote).get(key) == value:
        return True
    # Semantic extraction may recognize a paraphrase beyond common fallback
    # templates; still require the literal value and field-specific evidence.
    if key == 'reporting_years':
        if not re.search(r'默认|报告期|年数|时间范围|\b(?:default|horizon|reporting window)\b', quote, re.I):
            return False
        tokens = {str(value)} | {word for word, number in _NUMBERS.items() if number == value}
        number = '(?:' + '|'.join(re.escape(token) for token in tokens) + ')'
        return any(not _is_negated(quote, match.start()) for match in re.finditer(
            r'(?<![\w\d])' + number + r'\s+(?:annual reports|fiscal periods)\b', quote, re.I))
    if key == 'research_focus':
        return (any(not _is_negated(quote, match.start()) for match in re.finditer(re.escape(value), quote))
                and bool(re.search(r'研究|关注|\b(?:research|focus|study)\b', quote, re.I)))
    return False


def extract_user_memories(query: str, *, session_id: str, user_id: str,
                          source_message_id: int, model=None, config=settings, observed_at: float | None = None) -> list[dict]:
    """Extract bounded, explicit user defaults; never truncate the current query.

    Oversized model requests are skipped with a warning. Deterministic extraction
    still examines the complete human text. Optional model failure preserves that
    result, while run cancellation/deadline/budget errors always propagate.
    """
    if not isinstance(query, str) or not query.strip():
        return []
    if not isinstance(user_id, str) or not user_id or not isinstance(session_id, str) or not session_id:
        raise ValueError('Preference extraction requires an owner and session')
    if type(source_message_id) is not int or source_message_id <= 0:
        raise ValueError('Preference extraction requires a persisted user message ID')
    if observed_at is not None and (type(observed_at) not in (int, float) or not math.isfinite(observed_at) or observed_at <= 0):
        raise ValueError('Invalid preference observation time')
    clauses = _safe_clauses(query)
    if not clauses:
        return []
    found = {}
    for clause in clauses:
        for key, value in _stated_values(clause).items():
            found[(statement_scope(clause), key)] = (value, clause, 'explicit_user')
    if model is not None:
        prompt = config.memory_profile_system_prompt
        schema = {**PROFILE_SCHEMA, 'properties': {'preferences': {
            **PROFILE_SCHEMA['properties']['preferences'], 'maxItems': config.memory_profile_max_candidates}}}
        payload = json.dumps({'current_user_query': query}, ensure_ascii=False)
        # Count the full envelope just as the final model gateway does.
        envelope = json.dumps({'system_prompt': prompt, 'user_message': payload, 'schema': schema}, ensure_ascii=False)
        size = count_tokens(envelope) + config.token_query_overhead
        ratio_limit = int(config.context_window_tokens * config.memory_profile_extraction_ratio)
        available = config.context_window_tokens - ContextBudgetPolicy(config).output_reserve(structured=True)
        if size > min(ratio_limit, available):
            logger.warning('Profile model extraction skipped: input exceeds token budget (%d > %d); complete query retained', size, min(ratio_limit, available))
        else:
            try:
                response = model.generate_json(system_prompt=prompt, user_message=payload, schema=schema)
                if not isinstance(response, dict) or not isinstance(response.get('preferences'), list):
                    raise ValueError('Invalid profile response')
                for item in response['preferences'][:config.memory_profile_max_candidates]:
                    if not isinstance(item, dict) or set(item) != {'memory_key', 'value', 'source_quote'}:
                        continue
                    key, value, quote = item['memory_key'], item['value'], item['source_quote']
                    if not valid_profile_value(key, value) or not isinstance(quote, str) or not quote.strip():
                        continue
                    grounded_quote = quote.strip(' \t\r\n。！？!?;；.')
                    containing = [clause for clause in clauses if grounded_quote and grounded_quote in clause]
                    if quote not in query or not containing:
                        continue
                    # A plausible enum alone is insufficient: the quoted words
                    # must state that key/value, not another field or negation.
                    if not _model_value_is_grounded(key, value, quote):
                        continue
                    # A model may quote only "English" from "never use English".
                    # Validate surrounding user intent too: a substring cannot
                    # discard negation or an affirmative correction elsewhere.
                    if not any(_model_value_is_grounded(key, value, clause) for clause in containing):
                        continue
                    scope = statement_scope(containing[0])
                    if (scope, key) not in found:  # deterministic current-user evidence wins
                        found[(scope, key)] = (value, quote, 'llm_extraction')
            except RunControlError:
                raise
            except Exception as exc:
                logger.warning('Profile model extraction failed (%s); explicit deterministic preferences retained', type(exc).__name__)
    result = []
    for (scope, key), (value, quote, source) in list(found.items())[:config.memory_profile_max_candidates]:
        result.append({
            'memory_type': 'research_direction' if key == 'research_focus' else 'user_preference',
            'content': f'{key}: {value}',
            'metadata': {'memory_key': key, 'value': value, 'explicit': True, 'source_quote': quote,
                         'user_id': user_id, 'session_id': session_id,
                         'source_message_id': source_message_id, 'source': source, 'scope': scope,
                         **({'observed_at': observed_at} if observed_at is not None else {})},
        })
    return result
