"""Annual financial workflow with deterministic, evidence-linked presentation."""

from __future__ import annotations

from decimal import Decimal

from app.runtime.tools import register_tool
from app.runtime.tools.financial_metrics import _METRICS, calculate_metrics
from app.runtime.tools.financials import get_financials
from app.config import settings
from app.runtime.finance.sec import METRIC_TAGS


_LABELS = {
    "revenue": "营业收入",
    "net_income": "净利润",
    "assets": "总资产",
    "equity": "股东权益",
    "cash": "现金及现金等价物",
    "operating_cash_flow": "经营活动现金流量净额",
    "revenue_growth_yoy": "营业收入同比增长率",
    "net_income_growth_yoy": "净利润同比增长率",
    "net_margin": "净利率",
    "operating_cash_flow_margin": "经营现金流率",
}


def _validate_names(names: list[str], supported: dict, argument: str) -> None:
    if not isinstance(names, list) or any(not isinstance(n, str) or n not in supported for n in names):
        raise ValueError(f"{argument} must be an array of supported metric names")
    if len(names) != len(set(names)):
        raise ValueError(f"{argument} must not contain duplicates")


def _status(row: dict) -> str:
    status = row["status"]
    labels = {"ok": "可用", "missing": "缺失", "ambiguous": "存在歧义", "unavailable": "不可计算"}
    value = f"{labels.get(status, status)}（{status}）"
    return f"{value}：{row['reason']}" if row.get("reason") else value


def _value(row: dict) -> str:
    if row["status"] != "ok" or row["value"] is None:
        return "—"
    number = format(Decimal(str(row["value"])), ",.2f")
    return f"{number}%" if row["unit"] == "percent" else f"{number} {row['unit']}"


def _interval(row: dict) -> str:
    if row.get("period_type") == "instant":
        return f"期末 {row['period_end']}"
    return f"{row['period_start']} 至 {row['period_end']}"


def _cell(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|").replace("\n", " ")


def _source(fact: dict, markdown: bool) -> str:
    url = fact.get("source_url")
    if not url:
        return "无可用来源链接"
    return f"[SEC]({url})" if markdown else url


def _input(fact: dict, markdown: bool) -> str:
    text = f"{_LABELS[fact['metric']]}（{_interval(fact)}）={_value(fact)}；{_status(fact)}"
    return f"{_cell(text) if markdown else text}；{_source(fact, markdown)}"


def _has_percent_results(results) -> bool:
    return any(row.get("unit") == "percent" and row.get("status") == "ok"
               and row.get("value") is not None for row in results)


def _coverage(dataset: dict, years: int, growth: bool, results=()) -> list[str]:
    available = len(dataset["periods"])
    shown = min(years, available)
    notes = [
        f"请求最近 {years} 个财年；实际展示 {shown} 个财年。披露截止日：{dataset['as_of']}。",
        "按财年实际起止日期展示；金额单位为 USD。",
    ]
    if dataset.get("version_policy") == "latest_filed_as_of":
        notes.append("使用披露截止日及之前的最新披露版本。")
    if _has_percent_results(results):
        notes.append("百分比直接采用计算器结果并显示两位小数。")
    instant_labels = dict.fromkeys(_LABELS[fact["metric"]] for fact in dataset.get("facts", [])
                                   if fact.get("period_type") == "instant" and fact.get("metric") in _LABELS)
    if instant_labels:
        notes.append("、".join(instant_labels) + "为期末时点值。")
    if available < years:
        notes.append(f"覆盖限制：数据源仅提供 {available} 个符合条件的财年，无法覆盖所请求的 {years} 个财年。")
    if growth:
        if years == 10:
            notes.append("覆盖限制：单次取数上限为 10 个财年；完整展示 10 年同比需要 11 个财年，"
                         "最早展示财年的同比可能因缺少基期而不可计算，逐项保留计算器原因。")
        if available < min(years + 1, 10):
            notes.append(f"覆盖限制：同比需要展示财年及其前一基期；当前快照仅有 {available} 个财年，"
                         "缺失基期或不连续期间的同比保留为不可计算。")
        if available > years:
            baseline = dataset["periods"][years]
            notes.append(f"基期 {baseline['start']} 至 {baseline['end']} 仅用于同比输入，不作为展示财年。")
    notes.extend(f"数据提示：{warning}" for warning in dataset.get("warnings", []))
    return notes


def _precise_value(row: dict) -> str:
    """Keep the stored precision in the evidence without rounding the value."""
    if row["status"] != "ok" or row["value"] is None:
        return "—"
    number = format(Decimal(str(row["value"])), ",f")
    whole, _, fraction = number.partition(".")
    number = whole + "." + fraction.ljust(2, "0")
    return f"{number}%" if row["unit"] == "percent" else f"{number} {row['unit']}"


def _compact_table(rows: list[dict], periods: list[dict], amounts: bool = False) -> str:
    """Compare the requested metrics across actual fiscal-year end dates."""
    table = ["| 指标 | " + " | ".join(period["end"] for period in periods) + " |",
             "| --- | " + " | ".join("---:" for _ in periods) + " |"]
    for metric in dict.fromkeys(row["metric"] for row in rows):
        metric_rows = {row["period_end"]: row for row in rows if row["metric"] == metric}
        divisor, unit = Decimal(1), "USD"
        if amounts:
            values = [abs(Decimal(str(row["value"]))) for row in metric_rows.values()
                      if row["status"] == "ok" and row["value"] is not None and row["value"] != 0]
            # A shared unit within each row keeps cross-year comparisons clear.
            smallest = min(values, default=Decimal(0))
            if smallest >= 100_000_000:
                divisor, unit = Decimal(100_000_000), "亿美元"
            elif smallest >= 10_000:
                divisor, unit = Decimal(10_000), "万美元"
        label = f"{_LABELS[metric]}（{unit}）" if amounts else _LABELS[metric]
        cells = [_cell(label)]
        for period in periods:
            row = metric_rows.get(period["end"])
            if row is None:
                cells.append("—")
            elif row["status"] != "ok" or row["value"] is None:
                status = {"missing": "缺失", "ambiguous": "存在歧义", "unavailable": "不可计算"}
                cells.append(_cell(f"—（{status.get(row['status'], row['status'])}）"))
            elif amounts:
                cells.append(format(Decimal(str(row["value"])) / divisor, ",.2f"))
            else:
                cells.append(_value(row))
        table.append("| " + " | ".join(cells) + " |")
    return "\n".join(table)


def _answer(dataset: dict, periods: list[dict], facts: list[dict], calculations: dict | None,
            notes: list[str], years: int) -> str:
    title = f"## {dataset['ticker']} 年度财务分析"
    answer = [title, f"披露截止：**{dataset['as_of']}** · 最近 **{len(periods)}** 个财年"]
    results = calculations["results"] if calculations is not None else []
    if periods:
        display = (f"展示期间：{periods[-1]['start']} 至 {periods[0]['end']}。"
                   "表头为各财年实际截止日；金额单位见指标名。")
        if _has_percent_results(results):
            display += "百分比显示两位小数。"
        answer.append(display)
    else:
        answer.append("暂无符合披露截止日的年度数据。")
    if len(periods) < years:
        answer.append(f"覆盖提示：请求 {years} 个财年，当前仅有 {len(periods)} 个。")
    if facts:
        answer.extend(["### 基础指标", _compact_table(facts, periods, amounts=True)])
    if results:
        answer.extend(["### 计算指标", _compact_table(results, periods)])

    evidence = list(facts)
    for result in results:
        for fact in result["inputs"]:
            if fact not in evidence:
                evidence.append(fact)
    details = ["<details>", "<summary>计算依据与来源</summary>", "### 统计口径",
               "\n\n".join(_cell(note) for note in notes)]
    if facts:
        details.append("表内金额按指标统一换算并显示两位小数。")
    if results:
        details.append("计算结果及其公式、输入和来源列于下方。")
    if periods:
        details.extend(["### 财年期间", "\n".join(
            f"- {_cell(period['label'])}：{period['start']} 至 {period['end']}" for period in periods)])
    if results:
        formulas = dict.fromkeys((row["metric"], row["formula"]) for row in results)
        details.extend(["### 计算公式", "\n".join(
            f"- **{_LABELS[metric]}**：`{formula}`" for metric, formula in formulas)])
    if evidence:
        inputs = []
        for index, fact in enumerate(evidence, 1):
            text = f"{_LABELS[fact['metric']]}（{_interval(fact)}）：{_precise_value(fact)}"
            if fact["status"] != "ok" or fact.get("reason"):
                text += f"；{_status(fact)}"
            inputs.append(f"- **证据 {index}** · {_cell(text)}；{_source(fact, True)}")
        details.extend(["### 原始数据与来源", "\n".join(inputs)])
    if results:
        calculations_detail = []
        for result in results:
            inputs = "、".join(f"证据 {evidence.index(fact) + 1}" for fact in result["inputs"])
            text = (f"{_LABELS[result['metric']]}（{_interval(result)}）：{_precise_value(result)}；"
                    f"输入：{inputs or '无可用输入及来源'}")
            if result["status"] != "ok" or result.get("reason"):
                text += f"；{_status(result)}"
            calculations_detail.append(f"- {_cell(text)}")
        details.extend(["### 计算结果与输入", "\n".join(calculations_detail)])
    elif calculations is not None and calculations.get("reason"):
        details.append(_cell(f"计算不可用：{calculations['reason']}"))
    details.append("</details>")
    answer.append("\n\n".join(details))
    return "\n\n".join(answer)


def _render(dataset: dict, periods: list[dict], facts: list[dict], calculations: dict | None,
            years: int, growth: bool) -> tuple[str, list[dict]]:
    notes = _coverage(dataset, years, growth, calculations["results"] if calculations is not None else [])
    title = f"{dataset['ticker']} 年度财务分析"
    answer = _answer(dataset, periods, facts, calculations, notes, years)
    sections = [{"heading": title, "body": "\n\n".join(notes), "citations": []}]
    if facts:
        for period in periods:
            body, citations = [], []
            for fact in (f for f in facts if f["period_end"] == period["end"]):
                body.append(f"{_LABELS[fact['metric']]}：{_value(fact)}；{_interval(fact)}；"
                            f"{_status(fact)}。来源：{_source(fact, False)}")
                if fact.get("source_url") and fact["source_url"] not in citations:
                    citations.append(fact["source_url"])
            if body:
                sections.append({"heading": f"{period['label']}：基础指标", "body": "\n\n".join(body), "citations": citations})
    if calculations is not None:
        results = calculations["results"]
        if results:
            for period in periods:
                body, citations = [], []
                for result in (r for r in results if r["period_end"] == period["end"]):
                    inputs = result["inputs"]
                    body.append(f"{_LABELS[result['metric']]}：{_value(result)}；{_interval(result)}；{_status(result)}。\n"
                                f"公式：{result['formula']}\n输入："
                                + ("\n".join(_input(fact, False) for fact in inputs) or "无可用输入及来源"))
                    for fact in inputs:
                        if fact.get("source_url") and fact["source_url"] not in citations:
                            citations.append(fact["source_url"])
                if body:
                    sections.append({"heading": f"{period['label']}：计算指标", "body": "\n\n".join(body), "citations": citations})
        elif calculations.get("reason"):
            reason = f"计算不可用：{calculations['reason']}"
            sections.append({"heading": "计算覆盖限制", "body": reason, "citations": []})
    return answer, sections


@register_tool(
    name="analyze_financials",
    description=(
        "Fetch and analyze official SEC annual US-GAAP USD financials in one deterministic workflow. "
        "Return ready-to-use Chinese Markdown answer, plain-text PDF sections, evidence and internal steps. "
        "years is the number of years to DISPLAY; the tool adds any prior-year growth baseline itself. "
        "Pass the user's requested base facts and calculated metrics; at least one list must be non-empty. "
        "Use the returned dates, answer and sections directly without relabeling fiscal years or recalculating values. "
        "No quarterly data, TTM, market prices or estimates. Missing/ambiguous/unavailable values retain reasons."
    ),
    parameters={
        "type": "object",
        "properties": {
            "ticker": {"type": "string", "description": "US ticker, e.g. AAPL or BRK-B"},
            "years": {"type": "integer", "minimum": 1, "maximum": 10,
                      "default": settings.financial_default_limit,
                      "description": "Number of annual periods to DISPLAY. Never add a growth baseline yourself."},
            "fact_metrics": {"type": "array", "items": {"type": "string", "enum": list(METRIC_TAGS)},
                             "uniqueItems": True, "description": "Base facts requested for display; may be empty."},
            "metrics": {"type": "array", "items": {"type": "string", "enum": list(_METRICS)},
                        "uniqueItems": True, "description": "Calculated percentages requested for display; may be empty."},
            "as_of": {"type": "string", "description": "Filing cutoff YYYY-MM-DD. Supply ONLY when the user explicitly requests a disclosure cutoff; otherwise omit. Never change it to select fiscal years or obtain a growth baseline."},
        },
        "required": ["ticker", "years", "fact_metrics", "metrics"],
        "additionalProperties": False,
    },
)
def analyze_financials(ticker: str, years: int, fact_metrics: list[str], metrics: list[str], as_of=None) -> dict:
    return run_analysis(ticker, years, fact_metrics, metrics, as_of,
                        fetch=get_financials, calculator=calculate_metrics)


def run_analysis(ticker, years, fact_metrics, metrics, as_of=None, *, fetch, calculator) -> dict:
    """Fetch one snapshot, calculate from its ID, and render only requested years."""
    if type(years) is not int or not 1 <= years <= 10:
        raise ValueError("years must be an integer from 1 to 10")
    _validate_names(fact_metrics, METRIC_TAGS, "fact_metrics")
    _validate_names(metrics, _METRICS, "metrics")
    if not fact_metrics and not metrics:
        raise ValueError("At least one of fact_metrics and metrics must be non-empty")
    required_facts = list(fact_metrics)
    for metric in metrics:
        for dependency in _METRICS[metric][:2]:
            if dependency not in required_facts:
                required_facts.append(dependency)
    growth = any(metric.endswith("_growth_yoy") for metric in metrics)
    fetch_arguments = {"ticker": ticker, "metrics": required_facts, "period": "annual",
                       "limit": min(years + 1, 10) if growth else years}
    if as_of is not None:
        fetch_arguments["as_of"] = as_of
    dataset = fetch(**fetch_arguments)
    steps = [{"name": "get_financials", "arguments": fetch_arguments, "response": dataset}]
    periods = [{**period, "label": f"截至 {period['end']} 的财年"} for period in dataset["periods"][:years]]
    ends = {period["end"] for period in periods}
    facts = [fact for fact in dataset["facts"] if fact["period_end"] in ends and fact["metric"] in fact_metrics]
    calculations = None
    if metrics:
        calculation_arguments = {"dataset_id": dataset["dataset_id"], "metrics": list(metrics)}
        calculated = calculator(**calculation_arguments)
        steps.append({"name": "calculate_metrics", "arguments": calculation_arguments, "response": calculated})
        results = [row for row in calculated["results"] if row["period_end"] in ends]
        calculations = {**calculated, "results": results,
                        "status": "ok" if any(row["status"] == "ok" for row in results) else "unavailable"}
    answer, sections = _render(dataset, periods, facts, calculations, years, growth)
    output = {"answer": answer, "sections": sections, "dataset_id": dataset["dataset_id"],
              "ticker": dataset["ticker"], "as_of": dataset["as_of"], "periods": periods,
              "facts": facts, "steps": steps}
    if "version_policy" in dataset:
        output["version_policy"] = dataset["version_policy"]
    if calculations is not None:
        output["calculations"] = calculations
    return output
