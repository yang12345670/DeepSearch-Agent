"""Scope-check original retrieval text before admitting source-linked notes.

Search queries are not database filters. Model summaries never establish company,
period or provenance. Matching remains relevance screening, not authentication.
"""

from __future__ import annotations

import re
from datetime import date


def _contains(text: str, value: str) -> bool:
    value = value.strip()
    if not value:
        return False
    if re.search(r"[\u3400-\u9fff]", value):
        return value.casefold() in text.casefold()
    return bool(re.search(r"(?<![A-Za-z0-9])" + re.escape(value)
                          + r"(?![A-Za-z0-9])", text, re.IGNORECASE))


def company_matches(source: str, snippet: str, company: dict) -> bool:
    """A company must appear in the source identity or returned snippet."""
    candidates = [company.get("ticker") or "", company.get("name") or ""]
    # Permit the legal-name stem, but never fabricate ticker/name aliases.
    name = re.sub(r"\s+(?:Inc\.?|Corporation|Corp\.?|Ltd\.?|plc)\s*$", "",
                  company.get("name") or "", flags=re.IGNORECASE)
    if len(name) >= 4:
        candidates.append(name)
    source_match = any(_contains(source, value) for value in candidates if value)
    plain = re.sub(r"[*`_]", "", snippet)
    tickers = re.findall(r"(?:Ticker|股票代码)\s*[:：]\s*([A-Z][A-Z0-9.-]{0,14})", plain)
    ticker = company.get("ticker")
    # The ingestion adapter stores filings under edgar/TICKER/. A competing
    # company's mention inside a filing must not override its declared subject.
    path_subject = re.search(r"(?:^|[/\\])edgar[/\\]([A-Z][A-Z0-9.-]{0,14})[/\\]", source)
    title_subject = re.search(r"(?:^|[/\\])([A-Z][A-Z0-9.-]{0,14})[ _]+(?:10-K|10-Q|8-K)", source)
    source_ticker = (path_subject or title_subject)
    if ticker and source_ticker and source_ticker.group(1) != ticker:
        return False
    if ticker and tickers and ticker not in tickers:
        return False
    if source_match:
        return True
    if ticker and tickers:
        return ticker in tickers
    # With an unidentified source, require an explicit company-labelled header
    # or a snippet that starts with the subject, not an incidental mention.
    plain = re.sub(r"^\s*[#>\-]+\s*", "", plain)
    return any(re.match(r"(?:Company\s*[:：]\s*)?" + re.escape(value)
                        + r"(?![A-Za-z0-9])", plain, re.IGNORECASE)
               for value in candidates if value)


def period_matches(source: str, snippet: str, periods: list[str]) -> bool:
    """Require an explicit period marker; a year alone is not a precise date."""
    if not periods:
        return True
    text = source + "\n" + snippet
    # A source explicitly titled by report year takes precedence over historical
    # comparative figures mentioned inside it. Full dates are not report years.
    without_dates = re.sub(r"\d{4}[-_/]\d{1,2}[-_/]\d{1,2}", "", source)
    source_years = re.findall(r"(?:10[-_]?K(?:/A)?|annual[ _-]?report)[ _-]+((?:19|20)\d{2})(?!\d)"
                              r"|(?<!\d)((?:19|20)\d{2})[ _年-]*(?:10[-_]?K|annual[ _-]?report)",
                              without_dates, re.IGNORECASE)
    source_years = {value for pair in source_years for value in pair if value}
    for period in periods:
        years = re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", period)
        if len(years) == 1:
            year = years[0]
            if source_years:
                if year in source_years:
                    return True
                continue
            if re.search(r"(?:FY\s*|fiscal\s+year\s*|财年\s*)" + year
                         + r"(?!\d)|(?<!\d)" + year + r"\s*年?\s*(?:财年|年度|10-K)", text, re.IGNORECASE):
                return True
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", period) and re.search(
                    r"(?:year\s+ended|period\s+end(?:ed)?|财年(?:截止|结束)|截至)\s*[:：]?\s*" + re.escape(period), text, re.IGNORECASE):
                return True
        elif _contains(text, period):
            return True
    return False


def publication_dates(source: str, snippet: str) -> list[date]:
    """Only labelled disclosure/publication dates count for historical cutoffs.

    An unlabelled date in a filename can be a fiscal period or ingestion date;
    accepting it as a public date would silently violate historical-as-of scope.
    """
    text = re.sub(r"[*`]", "", source + "\n" + snippet)
    values = re.findall(
        r"(?:filed(?:\s+on)?|filing[ _-]?date|published(?:\s+on)?|publication[ _-]?date"
        r"|disclosed(?:\s+on)?|披露(?:日期|日|时间)?|公告(?:日期|日|时间)?|发布(?:日期|日|时间)?)"
        r"\s*[:：=_-]?\s*(\d{4}-\d{2}-\d{2})", text, re.IGNORECASE)
    dates = []
    for value in values:
        try:
            dates.append(date.fromisoformat(value))
        except ValueError:
            continue
    return dates


def snippet_dates(snippet: str) -> list[date]:
    dates = []
    for value in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", snippet):
        try:
            dates.append(date.fromisoformat(value))
        except ValueError:
            continue
    return dates


def select_citations(response: dict, *, company: dict, periods: list[str],
                     as_of: str | None, date_start: str | None = None,
                     date_end: str | None = None, identity: str | None = None,
                     form: str | None = None) -> tuple[list[dict], int]:
    """Return processed notes whose originals pass scope checks, plus rejects.

    Keep the complete processed source segment for reasoning and verification;
    the short quote is only an anchor, never a replacement for its context.
    Summaries cannot supply the source, company or disclosure date.
    """
    accepted, rejected, seen = [], 0, set()
    originals = response.get("evidence")
    processing = response.get("evidence_processing")
    if not isinstance(originals, list):
        return [], 0
    if (not isinstance(processing, dict) or processing.get("status") != "complete"
            or not isinstance(processing.get("notes"), list)):
        return [], len(originals)
    scoped, original_keys = {}, set()
    cutoff = date.fromisoformat(as_of) if as_of else None
    start = date.fromisoformat(date_start) if date_start else None
    end = date.fromisoformat(date_end) if date_end else None
    for index, item in enumerate(originals):
        if not isinstance(item, dict):
            rejected += 1
            continue
        source, snippet = item.get("source"), item.get("text")
        if not isinstance(source, str) or not source.strip() or not isinstance(snippet, str) or not snippet.strip():
            rejected += 1
            continue
        if source.strip().casefold() in {"unknown", "none", "null", "无来源", "未知", "未提供"}:
            rejected += 1
            continue
        chunk_id = str(item.get("chunk_id") or index + 1)
        original_keys.add((chunk_id, source))
        # Full returned text establishes scope, including metadata outside the
        # short citation preview. The processor owns bounded text segmentation.
        if len(source) > 2000:
            rejected += 1
            continue
        text = source + "\n" + snippet
        if not company_matches(source, snippet, company) or not period_matches(source, snippet, periods):
            rejected += 1
            continue
        if identity and not _contains(text, identity):
            rejected += 1
            continue
        if form and not re.search(r"(?<![A-Za-z0-9])" + re.escape(form)
                                  + r"(?![A-Za-z0-9/])", text, re.IGNORECASE):
            rejected += 1
            continue
        public_dates = publication_dates(source, snippet)
        if cutoff and (not public_dates or any(value > cutoff for value in public_dates)):
            rejected += 1
            continue
        dates = snippet_dates(snippet)
        # Event dates must come from actual text, not the synthesized answer.
        if start and end and not any(start <= value <= end for value in dates):
            rejected += 1
            continue
        if start and end:
            occurrence_dates = []
            for raw in re.findall(
                    r"(?:completed|acquired|signed|closed|launched|appointed|resigned|发生|完成|签署|交割|收购)"
                    r"[^\n。.;]{0,45}?(\d{4}-\d{2}-\d{2})", snippet, re.IGNORECASE):
                try:
                    occurrence_dates.append(date.fromisoformat(raw))
                except ValueError:
                    continue
            if occurrence_dates and not any(start <= value <= end for value in occurrence_dates):
                rejected += 1
                continue
        key = (chunk_id, source)
        # Ambiguous identities cannot be used to anchor a generated note.
        if key in scoped and scoped[key] is not None and scoped[key]["text"] != snippet:
            scoped[key] = None
            rejected += 1
            continue
        if key not in scoped:
            scoped[key] = {"text": snippet,
                           "publication_dates": [value.isoformat() for value in public_dates],
                           "visible_dates": [value.isoformat() for value in dates]}
    for note in processing["notes"]:
        if not isinstance(note, dict):
            rejected += 1
            continue
        key = (str(note.get("chunk_id")), note.get("source"))
        if not isinstance(note.get("source"), str) or key not in original_keys:
            rejected += 1
            continue
        original = scoped.get(key)
        if original is None:
            # The original may have been explicitly rejected by scope checks.
            continue
        start_offset, end_offset = note.get("start"), note.get("end")
        quote, summary = note.get("quote"), note.get("summary")
        if (type(start_offset) is not int or type(end_offset) is not int
                or not 0 <= start_offset < end_offset <= len(original["text"])
                or not isinstance(quote, str) or not quote.strip()
                or quote not in original["text"][start_offset:end_offset]
                or not isinstance(summary, str) or not summary.strip()
                or not isinstance(note.get("segment_id"), str) or not note["segment_id"]):
            rejected += 1
            continue
        key = note["segment_id"]
        if key in seen:
            rejected += 1
            continue
        seen.add(key)
        accepted.append({"source": note["source"],
                         "text": original["text"][start_offset:end_offset],
                         "quote": quote, "summary": summary,
                         "tool_result_id": processing.get("result_id"),
                         **{key: note[key] for key in ("segment_id", "chunk_id", "start", "end")},
                         "publication_dates": original["publication_dates"],
                         "visible_dates": original["visible_dates"]})
    return accepted, rejected


def quote_markdown(text: str) -> str:
    """Render a snippet as inert quoted text, including untrusted HTML/Markdown."""
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    escaped = re.sub(r"([\\`*_{}\[\]()#!|])", r"\\\1", escaped)
    return "\n".join("> " + line for line in escaped.splitlines())
