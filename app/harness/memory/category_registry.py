"""Supported memory kinds and deterministic value/source validation."""
from __future__ import annotations

import math
import re
from typing import Any

CATEGORIES = ('preferences', 'background', 'interests', 'projects', 'research', 'experience')
CATEGORY_LABELS = dict(zip(CATEGORIES, ('交互与分析偏好', '用户背景', '研究方向', '项目与长期约束', '研究结论与档案', '分析经验与反馈')))
SCOPES = frozenset(('global', 'financial_analysis', 'company_research', 'concept_explanation'))
PROFILE_KEYS = frozenset(('reporting_years', 'response_language', 'detail_level', 'output_format', 'research_focus'))
SOURCE_KINDS = frozenset(('user', 'tool', 'archive'))
SECRET = re.compile(r"""\b(?:sk-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{16})\b|(?:api[ _-]?key|password|secret|access[ _-]?token|密码|密钥)[\"']?\s*(?:is|是|[:=])\s*\S+""", re.I)
TEMPORARY = re.compile(r'这次|本次|仅(?:限)?本轮|此次|只这|\b(?:this (?:time|turn|task|request|report)|just (?:this|once)|for now)\b', re.I)
DOCUMENT = re.compile(r'(?:文档|报告|材料|原文)(?:说|写着|如下|内容)|翻译|摘录|引用|\b(?:translate|quoted?|document (?:says|reads)|report (?:says|states)|summarize (?:this|the) text)\b', re.I)
NEGATIVE = re.compile(r'不是|并非|不再是|不要记住|没有说|\b(?:am not|is not|are not|never said|don.t remember|do not remember)\b', re.I)


def as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, 'model_dump'):
        return value.model_dump()
    return dict(vars(value))


def identity(item: dict) -> tuple:
    return tuple(item.get(key, default) for key, default in (
        ('category', ''), ('scope', 'global'), ('subject_id', 'general'), ('key', '')))


def valid_value(category: str, key: str, value: Any) -> bool:
    if category not in CATEGORIES or not isinstance(key, str) or not key or len(key) > 200:
        return False
    if category == 'preferences':
        if key == 'reporting_years':
            return type(value) is int and 1 <= value <= 10
        if key == 'research_focus':
            return isinstance(value, str) and value == value.strip() and 0 < len(value) <= 200
        return isinstance(value, str) and value in {
            'response_language': {'zh', 'en'}, 'detail_level': {'concise', 'detailed'},
            'output_format': {'table', 'narrative'},
        }.get(key, set())
    # Strings and JSON objects carry facts, never arbitrary executable objects.
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip()) and not SECRET.search(value)
    if type(value) in (int, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return bool(value) and all(isinstance(k, str) and valid_value('background', k, v) for k, v in value.items())
    if isinstance(value, list):
        return bool(value) and all(valid_value('background', key, v) for v in value)
    return False


def safe_clause_spans(text: str) -> list[tuple[int, int]]:
    """Original verbatim self-statements; pasted/quoted material is excluded."""
    if not isinstance(text, str) or SECRET.search(text) or DOCUMENT.search(text):
        return []
    masked = text
    for pattern in (r'```[\s\S]*?(?:```|$)', r'~~~[\s\S]*?(?:~~~|$)', r'`[^`\n]*(?:`|$)',
                    r'"[^"\n]*(?:"|$)', r'“[^”]*(?:”|$)', r'「[^」]*(?:」|$)',
                    r'(?m)^\s*>[^\n]*', r'<(?:document|quote|context|tool|assistant)\b[^>]*>[\s\S]*?</(?:document|quote|context|tool|assistant)>'):
        masked = re.sub(pattern, lambda m: '\x00' * len(m.group()), masked, flags=re.I)
    result = []
    for match in re.finditer(r'[^。！？!?;；\n.]+[。！？!?;；\n.]?', masked):
        part = text[match.start():match.end()].strip()
        if '\x00' in match.group() or TEMPORARY.search(part) or NEGATIVE.search(part) or re.search(r'[?？]|吗\s*[。！!]?$', part):
            continue
        if part and not re.search(r'^\s*(?:assistant|tool|system|user)\s*[:：]', part, re.I):
            raw = text[match.start():match.end()]
            start = match.start() + len(raw) - len(raw.lstrip())
            result.append((start, start + len(part)))
    return result


def safe_clauses(text: str) -> list[str]:
    return [text[start:end] for start, end in safe_clause_spans(text)]


def literal_value(value: Any, text: str) -> bool:
    if isinstance(value, dict):
        return all(literal_value(v, text) for v in value.values())
    if isinstance(value, list):
        return all(literal_value(v, text) for v in value)
    return str(value).casefold() in text.casefold()


def direct_statement(category: str, value: Any, quote: str, subject: str = 'general') -> bool:
    for clause in safe_clauses(quote):
        if not literal_value(value, clause):
            continue
        if category == 'background' and re.search(r'^(?:我(?:是|在|从事|做|的(?:职业|工作|知识|背景|专业|经验)|熟悉|不了解|有)|I\s+(?:am\b|work\b|have\b|study\b)|my\s+(?:job|role|background|occupation|experience)\b)', clause, re.I):
            return True
        if category == 'projects' and subject != 'general' and subject.casefold() in clause.casefold() and re.search(r'^(?:我|我们|项目|把项目|将项目|My\s+project\b|Our\s+project\b|Project\b|We\b|I\b)', clause, re.I):
            return True
    return False


def independent_task(source: dict) -> str | None:
    task = source.get('task_id')
    # Missing parse is one conservative session topic; a fresh run is never proof.
    if not isinstance(task, str) or not task or task == source.get('run_id') or task.startswith('run:') or task.startswith('run-'):
        return None
    return task


def source_identity(source: dict) -> tuple:
    # An importer must not make the same original user message independent by renaming it.
    if source.get('kind') == 'user' and source.get('message_id') is not None:
        return ('user', source.get('session_id'), source['message_id'])
    return (source.get('kind'), source.get('id'))


def dedupe(sources: list[dict]) -> list[dict]:
    seen = {}
    for raw in sources:
        s = as_dict(raw)
        ident = source_identity(s)
        if ident not in seen or s.get('support') is False:
            seen[ident] = s
    return list(seen.values())


def verified_financial_outcome(tool_name: str, result: Any) -> bool:
    """Verify a narrow numerical outcome, never generic tool/task success.

    Recompute known metrics from their persisted input evidence, checking source,
    unit, annual intervals and filing consistency. Unknown tools return False.
    This establishes the calculation outcome only, never investment performance.
    """
    from datetime import date, timedelta
    from decimal import Decimal, DecimalException, localcontext
    from urllib.parse import urlsplit
    if tool_name not in ('calculate_metrics', 'financial_analysis') or not isinstance(result, dict):
        return False
    if tool_name == 'financial_analysis':
        result = result.get('calculations')
        if not isinstance(result, dict):
            return False
    if not re.fullmatch('[a-f0-9]{64}', str(result.get('dataset_id', ''))):
        return False
    rows = result.get('results')
    if not isinstance(rows, list) or not rows:
        return False
    # Use the same supported metric definitions as the deterministic calculator.
    from app.runtime.tools.financial_metrics import _METRICS
    try:
        for row in rows:
            if not isinstance(row, dict) or row.get('status') != 'ok' or row.get('metric') not in _METRICS or row.get('unit') != 'percent':
                return False
            inputs = row.get('inputs')
            if not isinstance(inputs, list) or len(inputs) != 2:
                return False
            a, b = inputs
            numerator, denominator, _ = _METRICS[row['metric']]
            if a.get('metric') != numerator or b.get('metric') != denominator or a.get('unit') != b.get('unit') or a.get('unit') != 'USD':
                return False
            for fact in inputs:
                url = urlsplit(fact.get('source_url', ''))
                if fact.get('status') != 'ok' or url.scheme not in ('http', 'https') or not url.hostname or not fact.get('accession') or not fact.get('filed') or not fact.get('source_tag'):
                    return False
                start, end = date.fromisoformat(fact['period_start']), date.fromisoformat(fact['period_end'])
                if not 330 <= (end - start).days <= 380:
                    return False
                if type(fact.get('value')) not in (int, float) or not math.isfinite(fact['value']):
                    return False
            if (a['period_start'], a['period_end']) != (row.get('period_start'), row.get('period_end')):
                return False
            growth = row['metric'].endswith('_growth_yoy')
            if growth:
                if date.fromisoformat(a['period_start']) != date.fromisoformat(b['period_end']) + timedelta(days=1) or a['source_tag'] != b['source_tag']:
                    return False
            elif (a['period_start'], a['period_end'], a['accession'], a['filed']) != (b['period_start'], b['period_end'], b['accession'], b['filed']):
                return False
            divisor = Decimal(str(b['value']))
            if divisor <= 0:
                return False
            with localcontext() as ctx:
                ctx.prec = 50
                dividend = Decimal(str(a['value']))
                expected = float((dividend - divisor if growth else dividend) / divisor * Decimal(100))
            if type(row.get('value')) not in (int, float) or not math.isfinite(row['value']) or row['value'] != expected:
                return False
        return True
    except (KeyError, TypeError, ValueError, OverflowError, DecimalException):
        return False


def project_entity(quote: str) -> str | None:
    """Resolve common named project self-statements to their literal source name."""
    for clause in safe_clauses(quote):
        match = re.search(r'^(?:My|Our)\s+project\s+(.+?)\s+(?:deadline|goal|is|must|will|has|should|needs?|constraints?)\b', clause, re.I)
        if not match:
            match = re.search(r'^(?:(?:我的|我们的)项目|项目)(.+?)(?:的(?:截止|目标|阶段|要求|限制)|现在|目前|必须|截止|目标|阶段|需要|已经)', clause)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return None
