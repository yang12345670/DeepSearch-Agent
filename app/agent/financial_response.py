"""Keep financial evidence intact when composing ReAct answers and PDF input."""

from copy import deepcopy

from app.agent.workflow_evidence import quote_markdown


def _financial_runs(traces):
    return [trace for trace in traces if trace.name == "analyze_financials"]


def _financial_attempted(traces):
    return any(trace.name in {"analyze_financials", "get_financials", "calculate_metrics"} for trace in traces)


def _error(trace):
    error = trace.error or trace.response.get("error")
    if not error and trace.name == "rag":
        processing = trace.response.get("evidence_processing") or {}
        if processing.get("status") != "complete":
            error = processing.get("message") or "检索原文尚未全部完成处理。"
    return error


def _search_sections(traces, *, markdown=False):
    sections = []
    for trace in traces:
        if trace.name != "rag" or _error(trace):
            continue
        # Runtime retrieval no longer synthesizes an `answer`. Harness owns the
        # complete processing manifest; preserve every completed source note.
        processing = trace.response["evidence_processing"]
        for index, note in enumerate(processing.get("notes", []), 1):
            summary, quote = note["summary"], note["quote"]
            if markdown:
                summary, quote = quote_markdown(summary), quote_markdown(quote)
            sections.append({
                "heading": f"资料分析：{trace.arguments.get('query', '')} · {index}",
                "body": "处理笔记（模型归纳）：\n\n" + summary + "\n\n原文引用：\n\n" + quote,
                "citations": [f"[{index}] {note['source']}"],
            })
    return sections


def _limitations(traces):
    labels = {
        "analyze_financials": "财务分析",
        "get_financials": "财务取数",
        "calculate_metrics": "财务计算",
        "rag": "资料检索",
        "generate_pdf": "PDF 导出",
    }
    return [
        f"{labels[trace.name]}失败：{_error(trace)}"
        for trace in traces if trace.name in labels and _error(trace)
    ]


def financial_pdf_sections(traces):
    """Return evidence-backed sections, or None for a nonfinancial request."""
    runs = _financial_runs(traces)
    if not _financial_attempted(traces):
        return None
    if any(trace.name == "rag" and _error(trace) for trace in traces):
        raise ValueError("检索原文尚未全部完成处理，不能生成完整研究 PDF")
    sections = []
    for trace in runs:
        if not _error(trace):
            sections.extend(deepcopy(trace.response.get("sections") or []))
    if not sections:
        raise ValueError("财务分析尚未成功，不能生成包含未经核对数字的 PDF")
    sections.extend(_search_sections(traces))
    limitations = _limitations(traces)
    if limitations:
        sections.append({"heading": "执行限制", "body": "\n".join(limitations), "citations": []})
    return sections


def compose_financial_answer(traces):
    """Use workflow output verbatim; never reuse the outer model's financial prose."""
    runs = _financial_runs(traces)
    if not _financial_attempted(traces):
        return None
    parts = []
    for trace in runs:
        answer = trace.response.get("answer")
        if not _error(trace) and isinstance(answer, str) and answer.strip() and answer not in parts:
            parts.append(answer)
    if not parts:
        parts.append("财务分析未完成，未生成未经核对的财务结果。")
    for section in _search_sections(traces, markdown=True):
        text = f"## {section['heading']}\n\n{section['body']}"
        if section["citations"]:
            text += "\n\n来源：\n" + "\n".join(f"- {item}" for item in section["citations"])
        parts.append(text)
    for trace in traces:
        if trace.name == "generate_pdf" and not _error(trace) and trace.response.get("file_path"):
            parts.append(f"PDF 已生成：`{trace.response['file_path']}`")
    limitations = _limitations(traces)
    if limitations:
        parts.append("## 执行限制\n\n" + "\n".join(f"- {item}" for item in limitations))
    return "\n\n".join(parts)
