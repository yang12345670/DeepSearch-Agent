"""Deterministic citation and financial-output boundaries for team synthesis."""
from __future__ import annotations

from html import unescape
import re
from app.agent.workflow_evidence import quote_markdown


_PDF_HEADING = re.compile(r'#{1,6}\s+(.+?)(?:\s+#+)?')
_PDF_SUMMARY = re.compile(r'<summary>\s*(.*?)\s*</summary>', re.I)
_PDF_DETAILS = re.compile(r'</?details(?:\s+open)?>', re.I)
_TABLE_SEPARATOR = re.compile(r':?-{3,}:?')
_PDF_GLYPHS = str.maketrans('·•–—‑−', '------')
_CHINESE_DATE = re.compile(r'(?<!\d)(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})(?:\s*日)?(?!\d)')
_DATE_TOKEN = r'(?:20\d{2}-\d{2}-\d{2}|20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}(?:\s*日)?)'
_AMOUNT_UNIT = r'(?:[%％$€£¥￥]|(?:[百千万亿兆]\s*)*(?:美元|欧元|日元|英镑|人民币|元)|USD|EUR|GBP|CNY|RMB|JPY|HKD|percent|dollars)'
_DATE_AMOUNT = re.compile(_DATE_TOKEN + r'\s*' + _AMOUNT_UNIT + '|' + _AMOUNT_UNIT + r'\s*' + _DATE_TOKEN, re.I)
_FILING_FORM = re.compile(r'(?<![A-Za-z0-9/])(?:10-K(?:/A)?|10-Q|8-K)(?![A-Za-z0-9/])', re.I)


def _plain_inline(text: str) -> str:
    parts = re.split(r'(?<!\\)`([^`]+)`', text)
    for index in range(0, len(parts), 2):
        line = parts[index]
        line = re.sub(r'(?<!\\)\[([^\]]+)\]\((https?://[^)\s]+)\)', r'\1（\2）', line)
        line = re.sub(r'(?<!\\)(\*\*|__)(\S(?:.*?\S)?)(?<!\\)\1', r'\2', line)
        line = re.sub(r'(?<![\\\w*])([*_])(\S(?:.*?\S)?)(?<!\\)\1(?![\w*])', r'\2', line)
        line = re.sub(r'\\([\\`*_{}\[\]()#!|])', r'\1', line)
        parts[index] = unescape(line)
    return ''.join(parts).translate(_PDF_GLYPHS)


def _table_cells(line: str) -> list[str]:
    line = line.strip()
    if not line.startswith('|') or not line.endswith('|') or line.endswith(r'\|'):
        return []
    return [cell.strip() for cell in re.split(r'(?<!\\)\|', line[1:-1])]


def _table_entries(lines: list[str], index: int) -> tuple[list[str], int]:
    """Consume a deterministic pipe table and keep each value tied to its header."""
    header = _table_cells(lines[index])
    separator = _table_cells(lines[index + 1]) if index + 1 < len(lines) else []
    if len(header) < 2 or len(separator) != len(header) or not all(map(_TABLE_SEPARATOR.fullmatch, separator)):
        return [], index
    columns = [_plain_inline(column) for column in header[1:]]
    cursor = index + 2
    body = []
    while cursor < len(lines):
        cells = _table_cells(lines[cursor])
        if len(cells) != len(header):
            break
        metric = _plain_inline(cells[0])
        values = '；'.join(f'{column}：{_plain_inline(value)}' for column, value in zip(columns, cells[1:]))
        body.append(f'{metric} - {values}')
        cursor += 1
    return body, cursor


def pdf_sections(answer: str, citations: list[dict]) -> list[dict]:
    """Adapt the team's financial Markdown to the existing plain-text PDF tool."""
    sections, lines = [], answer.splitlines()
    heading, body = None, []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        match = _PDF_HEADING.fullmatch(line) or _PDF_SUMMARY.fullmatch(line)
        if match:
            title = _plain_inline(match[1]).strip()
            text = '\n'.join(body).strip()
            if text:
                sections.append({'heading': heading or '研究结论', 'body': text})
                heading = title
            else:
                heading = f'{heading} - {title}' if heading else title
            body = []
        elif line.startswith('|'):
            entries, next_index = _table_entries(lines, index)
            if entries:
                body.extend(entries)
                index = next_index
                continue
            body.append(_plain_inline(line))
        elif not _PDF_DETAILS.fullmatch(line) and not re.fullmatch(r'-{3,}', line):
            line = re.sub(r'^>\s?', '', line)
            line = re.sub(r'^[+*]\s+', '- ', line)
            body.append(_plain_inline(line))
        index += 1

    text = '\n'.join(body).strip()
    if text or heading or not sections:
        sections.append({'heading': heading or '研究结论', 'body': text})
    if citations:
        # The renderer renumbers its citation arrays within each section. Keep
        # the stable answer-wide IDs here, including distinct excerpts by source.
        references = '\n'.join(f'[{item["id"]}] {item["source"]}' for item in citations)
        sections.append({'heading': '参考来源', 'body': references})
    return sections


def rebase_workflow_citations(answer, local, global_citations):
    numbers = {(item['source'], item['text']): item['id'] for item in global_citations}
    mapping = {str(item['id']): numbers.get((item['source'], item['text'])) for item in local}
    # Match only the deterministic workflow wrapper; quotation text starts with
    # '>' and is escaped. Never rewrite literal numbers inside source excerpts.
    def replace(match):
        number = mapping.get(match.group(1))
        return f'引用 [{number}] · 公开日期：' if number is not None else '引用（来源未收录）· 公开日期：'
    return re.sub(r'^引用 \[(\d+)\] · 公开日期：', replace, answer, flags=re.M)


def narrative_is_safe(answer, citations, query):
    """LLM prose is qualitative; financial amounts live in deterministic output.

    This is an output-format boundary, not a financial fact verifier. A later
    semantic gate still checks attribution, dates and support for prose claims.
    """
    valid = {str(item['id']) for item in citations}
    if any(ref not in valid for ref in re.findall(r'(?<!\\)\[(\d+)\]', answer)):
        return False
    text = re.sub(r'(?<!\\)\[\d+\]', '', answer)
    # Check financial units before treating a supported year as a date token.
    # Otherwise '$2024' could be erased simply because a 2024 filing exists.
    if re.search(r'[$€£¥]\s*\d|\b(?:USD|EUR|GBP|CNY)\s*\d|\d[\d,.]*\s*(?:%|美元|亿元|元|percent|dollars)', text, re.I):
        return False
    # A date-shaped amount must retain its numeric guard even when the date is
    # present in the evidence (including a 日 marker before a currency/unit).
    if _DATE_AMOUNT.search(text):
        return False
    originals = query + '\n' + '\n'.join(item['source'] + '\n' + item['text'] for item in citations)
    known_dates = set(re.findall(r'(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)', originals))
    def known_chinese_date(match):
        value = f'{match[1]}-{int(match[2]):02d}-{int(match[3]):02d}'
        return value if value in known_dates else match[0]
    text = _CHINESE_DATE.sub(known_chinese_date, text)
    for date in sorted(set(re.findall(r'\b20\d{2}(?:-\d{2}-\d{2})?\b', originals)), key=len, reverse=True):
        text = re.sub(r'(?<!\d)' + re.escape(date) + r'(?!\d)', '', text)
    known_forms = {form.upper() for form in _FILING_FORM.findall(originals)}
    text = _FILING_FORM.sub(lambda match: '' if match[0].upper() in known_forms else match[0], text)
    text = re.sub(r'(?m)^\s*(?:#{1,6}\s*)?\d+[.)、]\s*', '', text)
    # No model-generated raw links or financial figures; link through the
    # known citation manifest, while calculators/source quotations own numbers.
    return not (re.search(r'\d|https?://', text) or re.search(
        r'百分之[零〇一二三四五六七八九十百千万亿点两]+|[零〇一二三四五六七八九十百千万亿点两]+(?:美元|亿元|元|个百分点)', text)
        or re.search(r'\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion)'
                     r'(?:\s+\w+){0,3}\s+(?:dollars|percent)\b', text, re.I))


def evidence_only_answer(financial, citations):
    parts = [*financial, '分析文字未通过交付检查，以下仅保留工具结果和原始来源片段；未据此补写原因或结论。']
    # Skip calculator JSON and small finance fact records already rendered in
    # the appendix. Exact document quotations retain their global citation IDs.
    for item in citations:
        if item['text'].startswith('{') or '；status=' in item['text']:
            continue
        parts.append(f'来源片段 [{item["id"]}]\n\n' + quote_markdown(item['text']))
    return '\n\n'.join(parts)


def filter_narrative(answer, citations, query):
    """Keep whole qualitative paragraphs; never surgically rewrite a number."""
    blocks = re.split(r'\n\s*\n', answer.strip())
    retained = [block for block in blocks if narrative_is_safe(block, citations, query)]
    text = '\n\n'.join(retained)
    # A dropped table/list must not leave an empty heading as a finding.
    text = re.sub(r'(?m)^#{1,6} [^\n]+\n\n(?=#{1,6} |\Z)', '', text)
    return text.strip(), len(retained) < len(blocks)
