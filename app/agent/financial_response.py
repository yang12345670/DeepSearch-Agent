"""Keep financial evidence intact when composing ReAct answers and PDF input."""

from copy import deepcopy


def _financial_runs(traces):
    return [trace for trace in traces if trace.name == "analyze_financials"]


def _financial_attempted(traces):
    return any(trace.name in {"analyze_financials", "get_financials", "calculate_metrics"} for trace in traces)


def _error(trace):
    return trace.error or trace.response.get("error")


def _search_sections(traces):
    sections = []
    for trace in traces:
        if trace.name != "search_knowledge_base" or _error(trace):
            continue
        answer = trace.response.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            continue
        citations = [
            f"[{item.get('id', index)}] {item.get('source', '')}"
            for index, item in enumerate(trace.response.get("citations") or [], 1)
            if isinstance(item, dict) and item.get("source")
        ]
        sections.append({
            "heading": f"资料分析：{trace.arguments.get('query', '')}",
            "body": answer,
            "citations": citations,
        })
    return sections


def _limitations(traces):
    labels = {
        "analyze_financials": "财务分析",
        "get_financials": "财务取数",
        "calculate_metrics": "财务计算",
        "search_knowledge_base": "资料检索",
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
    for section in _search_sections(traces):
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
