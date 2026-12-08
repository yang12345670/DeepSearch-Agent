"""Execute one selected finance skill through a bounded, code-owned workflow.

The model extracts parameters once. Code owns tools, retries and financial
rendering. Qualitative results use source-linked processing notes and exact
quotes only after the complete retrieved originals pass scope screening.
"""

from __future__ import annotations

import json
import hashlib
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from app.contracts.run_clock import today_utc
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.contracts import ModelProviderError, RunControlError, ToolExecutor
from app.agent.skills import load_team_skill_catalog
from app.agent.workflow_evidence import quote_markdown, select_citations
from app.config import settings


Fact = Literal["revenue", "net_income", "assets", "equity", "cash", "operating_cash_flow"]
Metric = Literal["revenue_growth_yoy", "net_income_growth_yoy", "net_margin", "operating_cash_flow_margin"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Company(_StrictModel):
    name: str = Field(max_length=160, description=(
        "The company identity named by the user or resolved from recent conversation. "
        "Use the canonical legal name when confidently known; standard Chinese names and abbreviations "
        "can identify a company without an external lookup, e.g. 苹果 means Apple Inc. in this finance context. "
        "Do not add a company when none was named or inherited."))
    ticker: str | None = Field(description=(
        "The explicit ticker or confidently known ticker for an unambiguous company identity. "
        "Standard mappings such as 苹果/Apple Inc. -> AAPL and 微软/Microsoft Corporation -> MSFT are allowed. "
        "A tool lookup is not required for these known identities. Use null when the ticker is genuinely unknown; "
        "do not invent a symbol for an unfamiliar or ambiguous company."))
    resolved: bool = Field(description=(
        "Whether the COMPANY IDENTITY is unambiguous, not whether its financial data, SEC coverage or ticker "
        "has already been verified by a tool. True for an explicitly named known issuer or a standard alias "
        "with a confidently known identity, including 苹果/AAPL and 微软/MSFT. "
        "False only when the intended company itself remains unknown or ambiguous, such as Mercury without "
        "enough context. Lack of fetched financial evidence is not an unresolved identity."))


class _Filing(_StrictModel):
    period: str = Field(min_length=1, max_length=80)
    form: str | None
    identifier: str | None


class _Parameters(_StrictModel):
    inherit_scope: bool = Field(default=False, description=(
        "True only when this is a follow-up that changes the company and/or requests an export while keeping "
        "ALL research scope from the supplied previous_parameters unchanged (for example 那微软呢？也导出PDF). "
        "Use false for a new task or any explicit change to metrics, number of years, fiscal periods, "
        "disclosure cutoff, event dates, filing versions or research focus. When true, the executor copies "
        "validated previous scope instead of new defaults; current company identities are preserved. "
        "If previous_parameters is null, do not invent prior scope; a true value will require clarification."))
    companies: list[_Company] = Field(description=(
        "Companies actually requested in the current question or clear follow-up context. "
        "Resolve well-known aliases normally; do not require the user to repeat a full legal name or ticker."))
    unresolved_entities: list[str] = Field(description=(
        "Only company references whose intended identity cannot be determined. Use [] when all companies "
        "are identifiable; do not list a known issuer merely because tools have not yet verified its data. "
        "An entity marked resolved=true must not also be listed here."))
    missing_parameters: list[str] = Field(description=(
        "Only essential USER INPUT that is genuinely missing and prevents this skill from running, such as "
        "an unidentified company, absent comparison company or missing two filing identities. "
        "Use [] for optional/defaulted values: absent years uses default_years, unspecified currency/accounting "
        "uses the tool's USD/US-GAAP scope, and absent as_of uses the tool default. "
        "Missing retrieved financial data, report evidence or external verification is not missing user input."))
    years: int | None = Field(description=(
        "Requested count of recent complete fiscal years, 1 through 10; 最近一个完整财年 means 1. "
        "Use null if the user supplied no count so the configured default can apply. Never use a calendar year here."))
    fact_metrics: list[Fact]
    metrics: list[Metric]
    period: Literal["annual", "quarterly", "ttm", "mixed", "unspecified"]
    fiscal_years: list[int]
    as_of: str | None
    as_of_explicit: bool
    document_periods: list[str]
    # Event windows are irrelevant to annual financial analysis. Missing values
    # normalize to null; timeline workflows still require/validate their range.
    date_start: str | None = None
    date_end: str | None = None
    filings: list[_Filing]
    focus: str = Field(max_length=1000)
    explanation_requested: bool
    supported_financial_requested: bool
    unsupported_requests: list[str]
    currency: Literal["USD", "other", "unspecified"]
    accounting_standard: Literal["US-GAAP", "other", "unspecified"]


@dataclass
class WorkflowResult:
    answer: str
    citations: list[dict] = field(default_factory=list)
    evidence_used: list[str] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    status: Literal["complete", "partial", "blocked"] = "blocked"
    parameters: dict = field(default_factory=dict)

    validation: dict = field(default_factory=lambda: {"kind": "skill", "checks": [
        {"id": "parameters", "label": "Validated research scope", "status": "failed",
         "reason": "Research parameters were not accepted; no research tools executed.", "repairable": False}]})

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class _Spec:
    title: str
    financial: bool
    facts: tuple[str, ...] = ()
    metrics: tuple[str, ...] = ()


_SPECS = {
    "sec-annual-financial-analysis": _Spec("年度财务分析", True, ("revenue", "net_income")),
    "peer-company-comparison": _Spec("公司年度财务比较", True, ("revenue", "net_income"), ("net_margin",)),
    "cash-flow-quality": _Spec("利润与经营现金流", True, ("net_income", "operating_cash_flow"), ("operating_cash_flow_margin",)),
    "earnings-change-explanation": _Spec("年度业绩变化证据", True, ("revenue", "net_income"), ("revenue_growth_yoy", "net_income_growth_yoy", "net_margin")),
    "company-risk-review": _Spec("公司风险披露", False),
    "company-business-overview": _Spec("公司业务资料", False),
    "financial-disclosure-analysis": _Spec("财务披露解读", False),
    "company-event-timeline": _Spec("公司事件资料", False),
    "filing-change-comparison": _Spec("披露片段对照", False),
    "debt-liquidity-review": _Spec("偿债与流动性资料", True, ("cash", "assets", "equity")),
    "company-research-brief": _Spec("公司研究简报", True, ("revenue", "net_income"), ("revenue_growth_yoy", "net_income_growth_yoy", "net_margin")),
}

_BOUNDARY = ("财务取数仅支持 SEC 年度全公司 10-K/10-K/A、US-GAAP、USD："
             "营收、净利润、资产、权益、现金、经营现金流，以及营收同比、净利润同比、净利率和经营现金流率。"
             "不支持季度、TTM、行情、估值、预测或其他比率。")
_UNSUPPORTED_METRICS = re.compile(
    r"(?<![A-Za-z])(?:FCF|EPS|EBITDA|CAGR|ROE|ROA|DCF|PE|P/E|EV/EBITDA)(?![A-Za-z])|自由现金流|毛利率|现金转化率"
    r"|流动比率|速动比率|净债务|利息覆盖|债务[/／]权益|资本开支|净资产收益率|总资产收益率"
    r"|current\s+ratio|quick\s+ratio|net\s+debt|interest\s+coverage|gross\s+margin", re.IGNORECASE)
_SUPPORTED_WORDS = re.compile(
    r"营业?收入|营收|净利润|净利率|经营(?:活动)?现金流|现金余额|总资产|股东权益"
    r"|\brevenue\b|net\s+(?:income|margin)|operating\s+cash\s+flow|cash\s+balance|total\s+assets|equity", re.IGNORECASE)
_BROAD_FINANCIAL = re.compile(r"研究简报|业务.*财务|财务分析|财务概览|偿债情况|流动性评估|利润含金量|earnings\s+quality|research\s+brief", re.IGNORECASE)
_INHERITED_SCOPE_FIELDS = (
    "years", "fact_metrics", "metrics", "period", "fiscal_years", "as_of", "as_of_explicit",
    "document_periods", "date_start", "date_end", "filings", "currency", "accounting_standard",
    "supported_financial_requested", "unsupported_requests", "explanation_requested", "focus",
)



def _iso_date(value: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("date format")
    return date.fromisoformat(value)


def _cutoff_dates(text: str) -> set[str]:
    # Require actual cutoff language and a full date in the user's own context.
    found = set()
    pattern = (r"(?:截至|截止(?:到)?|披露截止日?|公开(?:资料)?截止日?|as\s+of|before|by)"
               r"[^\n。；;]{0,25}?(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?")
    for year, month, day in re.findall(pattern, text, re.IGNORECASE):
        try:
            found.add(date(int(year), int(month), int(day)).isoformat())
        except ValueError:
            continue
    for year, month, day in re.findall(
            r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?\s*(?:之前|以前|前)[^\n。；;]{0,12}(?:公开|披露|发布)", text):
        try:
            found.add(date(int(year), int(month), int(day)).isoformat())
        except ValueError:
            continue
    return found


def _explicit_financial_years(query: str) -> bool:
    # Full disclosure/event dates must not be mistaken for fiscal-year selectors.
    stripped = re.sub(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?", "", query)
    return bool(re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", stripped))


def _requested_year_count(query: str) -> int | None:
    numbers = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
               'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10}
    matches = list(re.finditer(
        r'(?:最近|过去|近)\s*([一二两三四五六七八九十]|\d+)\s*(?:个|完整|已披露|\s)*(?:财年|年)'
        r'|\b(?:last|past|recent)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:complete\s+|fiscal\s+)*years?\b', query, re.I))
    if not matches:
        return None
    value = next(group for group in matches[-1].groups() if group is not None).lower()
    return int(value) if value.isascii() and value.isdigit() else numbers.get(value)


def _explicit_scope(query: str, companies: list[dict] | None = None) -> bool:
    """Fail closed when an 'inherit everything' decision conflicts with scope text.

    This is a conflict guard, not a second parameter extractor: it never infers
    replacement values or compares model-produced defaults with the old scope.
    """
    # Names such as International Business Machines and Realty Income contain
    # scope vocabulary. Mask only the newly identified company's actual name
    # and ticker, not arbitrary metric terms or previous model defaults.
    for raw_company in companies if isinstance(companies, list) else []:
        try:
            company = _Company.model_validate(raw_company)
        except (ValidationError, TypeError, ValueError):
            continue
        if not company.resolved:
            continue
        names = [company.name.strip(), company.ticker or ""]
        stem = re.sub(r"\s+(?:Inc\.?|Corporation|Corp\.?|Ltd\.?|plc)\s*$", "",
                      company.name.strip(), flags=re.IGNORECASE)
        if len(stem) >= 4:
            names.append(stem)
        for name in sorted(set(names), key=len, reverse=True):
            if name:
                query = re.sub(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])",
                               " ", query, flags=re.IGNORECASE)
    if _SUPPORTED_WORDS.search(query) or _UNSUPPORTED_METRICS.search(query):
        return True
    return bool(re.search(
        r"(?<!\d)(?:19|20)\d{2}(?!\d)|(?:[零一二两三四五六七八九十百\d]+)\s*(?:个|完整|最近|已披露|\s)*(?:财年|年|季度|月|天)"
        r"|今年|去年|本月|上个月|本周|上周|季度|季报|TTM|同比|环比|截至|截止|币种|人民币|美元|港币|欧元|US[- ]?GAAP|IFRS"
        r"|收入|利润|资产|权益|现金|章节|版本|事件范围"
        r"|重点|着重|聚焦|关注|只(?:看|查|讨论|分析)|为什么|原因|业务|风险|监管|供应链|债务|流动性|预测|估值"
        r"|\b(?:years?|quarters?|months?|days?|annual|quarterly|revenue|income|assets?|equity|cash|growth|profits?|margins?|as\s+of|before|cutoff|focus|why|explain|risks?|business|debt|liquidity|forecast|valuation|USD|EUR|CNY)\b",
        query, re.IGNORECASE))


def _pdf_requested(query: str) -> bool:
    """A report in chat, a source PDF, or a negated request is not an export."""
    query = re.sub(r'```[\s\S]*?```|`[^`]*`|“[^”]*”|「[^」]*」|"[^"\n]*"', "", query)
    negative = (r"(?:不|不要|不需要|无需|不用|不必|别)\s*(?:生成|导出|制作|提供|下载|做成)?\s*(?:pdf|文件|导出)"
                r"|\b(?:no|without)\s+(?:a\s+)?pdf\b"
                r"|\b(?:do\s+not|don't|don’t|never)\s+(?:generate|create|export|produce|download|make|save|give)\b.{0,30}\b(?:pdf|file|report)\b")
    if re.search(negative, query, re.IGNORECASE):
        return False
    return bool(re.search(
        r"(?:生成|导出|制作|输出|保存|下载|做成).{0,24}(?<![A-Za-z])pdf(?![A-Za-z])"
        r"|(?<![A-Za-z])pdf(?![A-Za-z]).{0,12}(?:导出|下载|文件|版)"
        r"|(?:导出|下载|保存为).{0,16}(?:报告|简报|文件)"
        r"|\b(?:create|generate|export|produce|download|save|give|make)\b.{0,40}(?<![A-Za-z])pdf(?![A-Za-z])"
        r"|\bexport\b.{0,40}\b(?:report|brief|document|file)\b", query, re.IGNORECASE))


def _validate_parameters(raw: dict, skill_id: str, query: str, history: list[dict], *,
                         inherited_cutoff: str | None = None,
                         default_years: int | None = None) -> tuple[dict, list[str], list[str]]:
    """Return normalized parameters, blocking explanations, and partial gaps."""
    try:
        p = _Parameters.model_validate(raw).model_dump()
    except (ValidationError, TypeError, ValueError):
        return {}, ["参数未通过校验。请明确公司或股票代码、年度数量及需要的指标；日期请用 YYYY-MM-DD。"], []
    spec = _SPECS[skill_id]
    errors, gaps = [], []
    companies = p["companies"]
    minimum = 2 if skill_id == "peer-company-comparison" else 1
    maximum = settings.workflow_max_companies if minimum == 2 else 1
    if not minimum <= len(companies) <= maximum:
        errors.append(f"请提供 {'2 至 ' + str(maximum) + ' 家' if minimum == 2 else '1 家'}明确的公司及股票代码。")
    if p["unresolved_entities"] or any(not c["resolved"] for c in companies):
        errors.append("公司主体尚未唯一确定。请提供具体公司全名及股票代码，区分同名公司、母公司和子公司。")
    identities = []
    for company in companies:
        company["name"] = company["name"].strip()
        ticker = company["ticker"]
        if ticker is not None:
            ticker = ticker.strip().upper()
            company["ticker"] = ticker
            if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", ticker):
                errors.append("股票代码格式无效；请提供明确的美国股票代码，例如 AAPL 或 BRK-B。")
        if not company["name"] and not ticker:
            errors.append("请提供具体公司名称或股票代码。")
        if spec.financial and not ticker:
            errors.append("年度财务取数需要明确的美国股票代码；请补充该公司的 ticker。")
        identities.append(ticker or company["name"].casefold())
    if len(identities) != len(set(identities)):
        errors.append("比较名单中存在重复公司；请提供不同公司的明确代码。")
    if p["missing_parameters"]:
        missing = "; ".join(str(value)[:120] for value in p["missing_parameters"][:4])
        errors.append(f"还需要明确以下信息：{missing}。")
    requested_years = _requested_year_count(query)
    if requested_years is not None and p['years'] != requested_years:
        errors.append('本次明确指定的年数未被参数解析保留，未使用长期偏好覆盖；请重试。')
    configured_years = settings.workflow_default_years if default_years is None else default_years
    years = configured_years if p["years"] is None else p["years"]
    if type(years) is not int or not 1 <= years <= 10:
        errors.append("展示年数必须是 1–10 个最近完整财年；请修改年数。")
    p["years"] = years
    for key in ("fact_metrics", "metrics"):
        if len(p[key]) != len(set(p[key])):
            errors.append("指标列表包含重复项，请明确每项所需指标。")
    today = today_utc()
    for key in ("as_of", "date_start", "date_end"):
        if p[key] is not None:
            try:
                parsed = _iso_date(p[key])
                if key == "as_of" and parsed > today:
                    errors.append("披露截止日不能晚于今天；请提供有效的历史截止日。")
            except ValueError:
                errors.append(f"{key} 必须是有效的 YYYY-MM-DD 日期。")
    requested_cutoffs = _cutoff_dates(query)
    eligible_cutoffs = set(requested_cutoffs)
    # Only run() supplies this provenance after validating the active same-skill
    # previous state and accepting an unchanged-scope follow-up. Raw history is
    # not provenance: it can belong to a completed or unrelated task.
    if p["inherit_scope"] and inherited_cutoff:
        eligible_cutoffs.add(inherited_cutoff)
    if requested_cutoffs and (p["as_of"] not in requested_cutoffs or not p["as_of_explicit"]):
        errors.append("明确要求的披露截止日未被完整保留；请确认唯一的 YYYY-MM-DD 截止日，当前未执行取数或检索。")
    if p["as_of"] and (not p["as_of_explicit"] or p["as_of"] not in eligible_cutoffs):
        errors.append("无法确认用户指定了这个披露截止日。请明确“截至 YYYY-MM-DD 已披露”；财年不能转换为截止日。")
    if p["as_of_explicit"] and not p["as_of"]:
        errors.append("请提供完整的披露截止日期 YYYY-MM-DD。")
    if len(p["document_periods"]) > 10 or any(not v.strip() or len(v) > 80 for v in p["document_periods"]):
        errors.append("资料期间格式无效；请提供明确财年或报告期间。")
    if spec.financial:
        if p["fiscal_years"] or _explicit_financial_years(query):
            errors.append("当前年度入口只能展示最近 N 个已披露完整财年，不能精确选择指定历史财年。请改为最近 N 年；不会把财年改成披露截止日。")
        if p["period"] in {"quarterly", "ttm", "mixed"} or re.search(r"季度|季报|环比|(?<![A-Za-z])Q[1-4](?![A-Za-z0-9])|(?<![A-Za-z])TTM(?![A-Za-z])|quarter(?:ly)?|trailing\s+twelve", query, re.IGNORECASE):
            errors.append("该请求包含季度、TTM 或混合期间，当前财务工作流只支持完整年度；不能用年度数据替代。")
        if p["currency"] == "other" or p["accounting_standard"] == "other" or re.search(r"人民币|港币|欧元|(?<![A-Za-z])IFRS(?![A-Za-z])|non[- ]?GAAP|非\s*GAAP|调整后利润", query, re.IGNORECASE):
            errors.append("当前结构化财务只支持 US-GAAP 和 USD，不支持所要求的币种或调整后/其他会计口径。")
        if not p["supported_financial_requested"]:
            errors.append("该财务请求没有可由现有工具完成的年度指标。" + _BOUNDARY)
        unsupported = _UNSUPPORTED_METRICS.search(query)
        if unsupported:
            gaps.append("请求包含尚未实现的字段或比率（如自由现金流、估值或偿债比率）；这些部分不计算、不以现有指标代替。")
            if not _SUPPORTED_WORDS.search(query) and not _BROAD_FINANCIAL.search(query):
                errors.append("所请求的指标尚未实现；需要相应字段与计算支持，不会自动改查无关年度余额。")
        if re.search(r"股价|目标价|市值|市盈率|预测|预期差|超预期|\b(?:price|valuation|forecast|estimates?|consensus|beat|miss)\b", query, re.IGNORECASE):
            gaps.append("行情、估值、预测及预期差未接入；仅保留明确要求的可支持年度历史部分。")
            if not re.search(r"年度|年报|历史|(?:最近|过去).{0,8}年|annual|historical|reported|last.{0,12}years", query, re.IGNORECASE):
                errors.append("行情、预测或预期差请求缺少可独立执行的年度历史部分；不能改用年度财务数字代答。")
        if not p["fact_metrics"] and not p["metrics"] and not errors:
            p["fact_metrics"], p["metrics"] = list(spec.facts), list(spec.metrics)
    if p["unsupported_requests"]:
        gaps.append("请求的部分内容超出当前工具范围，未执行预测、行情、未支持指标或完整性保证。")
    if skill_id == "financial-disclosure-analysis":
        if p["fact_metrics"] or p["metrics"] or p["supported_financial_requested"]:
            errors.append("财务披露解读只处理原文证据；数值取数和计算必须交由支持该指标的财务能力执行。")
        if p["unsupported_requests"]:
            errors.append("请求包含财务披露解读不能完成的输出；不能用定性检索替代预测、估值或未支持的计算。")
    if skill_id == "filing-change-comparison":
        if len(p["filings"]) != 2:
            errors.append("请明确同一公司的旧版和新版报告期间（或公告编号），例如 2024 与 2025 年 10-K。")
        elif p["filings"][0] == p["filings"][1]:
            errors.append("两份报告标识相同；请提供不同的旧版与新版报告。")
        if re.search(r"今年|去年|this\s+year|last\s+year", query, re.IGNORECASE) and not re.search(r"(?:19|20)\d{2}", query):
            errors.append("“今年/去年”可能指财年或披露年；请给出两个明确报告期间。")
    if skill_id == "company-event-timeline":
        if not p["date_start"] and not p["date_end"] and re.search(r"近期|最近|recent", query, re.IGNORECASE):
            p["date_end"] = today.isoformat()
            p["date_start"] = (today - timedelta(days=30)).isoformat()
            gaps.append(f"“近期”按 UTC 请求日期向前 30 天处理：{p['date_start']} 至 {p['date_end']}。")
        if not p["date_start"] or not p["date_end"]:
            errors.append("事件时间线需要起止日期；请提供 YYYY-MM-DD 至 YYYY-MM-DD，或明确“近期”。")
        elif p["date_start"] > p["date_end"]:
            errors.append("事件范围起始日期不能晚于结束日期。")
    return p, list(dict.fromkeys(errors)), list(dict.fromkeys(gaps))


class SkillWorkflowExecutor:
    """Fixed workflows; at most one extraction and a configured number of searches."""

    def __init__(self, llm, *, tools: ToolExecutor, history_builder):
        self.llm = llm
        self.tools = tools
        self.history_builder = history_builder
        self._runs = {}
        self._active = None

    def run(self, skill_id: str, query: str, history: list[dict] | None = None,
            use_rag: bool = True, previous_parameters: dict | None = None,
            user_profile: dict | None = None, memory_context: str = '') -> WorkflowResult:
        from app.harness.tracing import observe
        with observe(getattr(self.llm, 'state', None), 'skill.' + skill_id,
                     input={'query': query}, metadata={'skill_id': skill_id}) as span:
            result = self._run(skill_id, query, history, use_rag, previous_parameters, user_profile, memory_context)
            span.set_output(result)
            span.set_metadata(status=result.status)
            return result

    def _run(self, skill_id: str, query: str, history: list[dict] | None = None,
             use_rag: bool = True, previous_parameters: dict | None = None,
             user_profile: dict | None = None, memory_context: str = '') -> WorkflowResult:
        if skill_id not in _SPECS:
            return WorkflowResult(answer="所选 skill 没有已实现的固定工作流程，请选择受支持的公司研究问题。")
        if not isinstance(query, str) or not query.strip():
            return WorkflowResult(answer="请提供公司及具体研究问题。")
        try:
            selected = load_team_skill_catalog().get(skill_id)
            if selected is None:
                return WorkflowResult(answer="所选 skill 未配置，无法执行；请检查 skill 目录配置。")
        except RunControlError:
            raise
        except Exception:
            return WorkflowResult(answer="Skill 配置无法读取，未执行研究工具；请检查配置文件。")
        recent_history = self.history_builder(history)
        # Only typed user defaults are supplied by Harness. They cannot supply
        # companies, disclosure cutoffs, accounting units or financial values.
        profile = user_profile if isinstance(user_profile, dict) else {}
        years_preference = profile.get('reporting_years')
        default_years = (years_preference if type(years_preference) is int and 1 <= years_preference <= 10
                         else settings.workflow_default_years)
        spec = _SPECS[skill_id]
        previous = None
        if previous_parameters is not None:
            try:
                previous = _Parameters.model_validate(previous_parameters).model_dump()
            except (ValidationError, TypeError, ValueError):
                # Only a previously validated execution scope may be inherited.
                # An incompatible old record is not a reason to guess defaults.
                previous = None
        current_cutoffs = _cutoff_dates(query)
        previous_cutoff = previous["as_of"] if previous and previous["as_of_explicit"] else None
        allowed_cutoffs = sorted(current_cutoffs | ({previous_cutoff} if previous_cutoff else set()))
        context = {
            "selected_skill": skill_id, "today_utc": today_utc().isoformat(),
            "default_years": default_years,
            "user_preferences": profile,
            "memory_guidance": memory_context,
            "max_companies": settings.workflow_max_companies,
            "query": query, "recent_history": recent_history,
            "previous_parameters": previous,
            "allowed_disclosure_cutoffs": allowed_cutoffs,
            "current_disclosure_cutoffs": sorted(current_cutoffs),
            "inherited_disclosure_cutoff": previous_cutoff,
        }
        instructions = "\n\nSelected skill instructions:\n" + selected.instructions + "\n" + settings.memory_workflow_guidance_prompt
        schema = _Parameters.model_json_schema()
        # Legacy stored records may omit this field, but a fresh extraction must
        # explicitly decide whether the active scope is being inherited.
        schema.setdefault("required", []).append("inherit_scope")
        # Assistant answers contain fiscal dates and retrieval timestamps; those
        # must never become user-imposed disclosure cutoffs on a follow-up.
        schema["properties"]["as_of"] = {
            "enum": [None, *allowed_cutoffs],
            "description": ("Use a current_disclosure_cutoffs value, or inherited_disclosure_cutoff ONLY when "
                            "inherit_scope=true. Otherwise null. Never revive unrelated historical user dates or assistant dates."),
        }
        if not allowed_cutoffs:
            schema["properties"]["as_of_explicit"] = {"type": "boolean", "const": False}
        try:
            raw = self.llm.generate_json(
                system_prompt=settings.workflow_parameter_prompt + "\n\n" + instructions,
                user_message=json.dumps(context, ensure_ascii=False), schema=schema)
        except (RunControlError, ModelProviderError):
            raise
        except Exception:
            return WorkflowResult(answer="参数解析服务未能返回有效结果，未调用研究工具。请稍后重试，或明确公司代码、年数与指标。")
        if previous is not None and isinstance(raw, dict) and "inherit_scope" not in raw:
            return WorkflowResult(answer="上次研究范围可用，但本次参数未明确是否继承。未执行工具；请明确沿用上次范围，或给出本次新的年数和指标。")
        inherited_cutoff = None
        if isinstance(raw, dict) and raw.get("inherit_scope") is True:
            if previous is None:
                return WorkflowResult(answer="无法取得可继承的上次研究范围。请明确本次要查询的年数、指标及期间；当前未调用研究工具。")
            if _explicit_scope(query, raw.get("companies")):
                return WorkflowResult(answer="本次问题明确给出了指标、期间或研究重点，与“全部沿用上次范围”的参数解析冲突。未执行工具；请按本次明确范围重新提问，不会用上次参数覆盖它。")
            raw = deepcopy(raw)
            for key in _INHERITED_SCOPE_FIELDS:
                raw[key] = deepcopy(previous[key])
            inherited_cutoff = previous_cutoff
        p, errors, gaps = _validate_parameters(raw, skill_id, query, recent_history,
                                              inherited_cutoff=inherited_cutoff, default_years=default_years)
        if errors:
            return WorkflowResult(answer="暂未执行：\n\n" + "\n".join(f"- {error}" for error in errors), parameters=p)
        # A topic preference narrows a new research query; it never supplies
        # evidence and never changes an explicitly inherited task scope.
        preferred_focus = profile.get('research_focus')
        if (not p.get('focus') and not p.get('inherit_scope')
                and isinstance(preferred_focus, str) and 0 < len(preferred_focus.strip()) <= 200):
            p['focus'] = preferred_focus.strip()
        state = {"skill_id": skill_id, "query": query, "p": deepcopy(p), "gaps": list(gaps),
                 "use_rag": use_rag, "responses": {}, "allowed": None, "traces": []}
        return self._execute(state)

    @staticmethod
    def _check(result, identity, label, status, reason="", repairable=False):
        result.validation["checks"].append({"id": identity, "label": label, "status": status,
                                            "reason": reason, "repairable": repairable})

    def repair(self, result: WorkflowResult, check_ids: list[str]) -> WorkflowResult | None:
        state = self._runs.get(id(result))
        allowed = {item["id"] for item in result.validation.get("checks", [])
                   if item.get("repairable") and item.get("status") != "passed"} & set(check_ids)
        if state is None or state.get("result") is not result or not allowed:
            return None
        state["allowed"] = allowed
        return self._execute(state)

    def _execute(self, state):
        self._active = state
        skill_id, query, p = state["skill_id"], state["query"], deepcopy(state["p"])
        spec, use_rag, gaps = _SPECS[skill_id], state["use_rag"], list(state["gaps"])
        coverage_notes = []
        result = WorkflowResult(answer="", parameters=p, validation={"kind": "skill", "checks": []})
        self._check(result, "parameters", "Validated company and research scope", "passed")
        parts, sections, financial_runs = [], [], []
        valid_financial = False
        missing_financial = False
        if spec.financial:
            for company in p["companies"]:
                args = {"ticker": company["ticker"], "years": p["years"],
                        "fact_metrics": p["fact_metrics"], "metrics": p["metrics"]}
                if p["as_of"]:
                    args["as_of"] = p["as_of"]
                financial = self._call("analyze_financials", args, result)
                if financial is None:
                    missing_financial = True
                    gaps.append(f"{company['ticker']} 年度财务分析失败，未使用模型估数替代。")
                    continue
                shape_ok = self._financial_shape(financial, company, p)
                self._check(result, "scope:" + company["ticker"], company["ticker"] + " company, period and financial response scope",
                            "passed" if shape_ok else "failed", "" if shape_ok else "Returned financial scope does not match the validated request.")
                if not shape_ok:
                    result.tool_calls[-1]["error"] = "财务结果格式或请求范围不匹配"
                    missing_financial = True
                    gaps.append(f"{company['ticker']} 财务结果未通过返回格式与范围检查，未采用。")
                    continue
                # Preserve the deterministic renderer verbatim, even if it reports gaps.
                parts.append(financial["answer"])
                sections.extend(deepcopy(financial["sections"]))
                usable, complete = self._financial_coverage(financial, p, result)
                if usable and financial["periods"]:
                    financial_runs.append((company, financial))
                valid_financial = valid_financial or usable
                self._check(result, "coverage:" + company["ticker"], company["ticker"] + " fiscal-year and metric coverage",
                            "passed" if complete else "failed", "" if complete else "Returned financial data has missing or unsupported periods/metrics.")
                if not complete:
                    missing_financial = True
                    gaps.append(f"{company['ticker']} 的财年或指标覆盖不完整；缺失、歧义及不可计算状态按工具原文保留。")
            if skill_id == "peer-company-comparison":
                parts.insert(0, "各公司分别使用自己的实际财年起止日；同一列次不代表同一自然年度。以下保留分公司原表，不计算跨公司排名或额外差值。")
                cutoffs = {run.get("as_of") for _, run in financial_runs}
                if len(cutoffs) > 1:
                    gaps.append("各公司返回的披露截止日不同，不能视为同一披露时点比较。")
        searches = self._search_plan(skill_id, p, financial_runs)
        if len(searches) > settings.workflow_max_searches:
            gaps.append("所需检索主题超过本次检索预算，未覆盖全部公司或主题。")
        for skipped in searches[settings.workflow_max_searches:]:
            self._check(result, "search-budget:" + skipped["heading"], skipped["heading"], "failed",
                        "Required topic exceeds the configured search budget.")
        searches = searches[:settings.workflow_max_searches]
        evidence_found = False
        filing_sources = set()
        if searches and not use_rag:
            for search in searches:
                self._check(result, "search-disabled:" + search["heading"], search["heading"], "failed", "Knowledge-base retrieval was disabled.")
            gaps.append("本次已关闭知识库检索；业务、原因、风险或事件披露部分没有取证。")
        elif searches:
            for search in searches:
                response = self._call("rag", {"query": search["query"]}, result)
                if response is None:
                    gaps.append(f"{search['heading']}检索失败，没有补写无来源结论。")
                    continue
                evidence, rejected = select_citations(
                    response, company=search["company"], periods=search["periods"],
                    as_of=p["as_of"], date_start=p["date_start"] if skill_id == "company-event-timeline" else None,
                    date_end=p["date_end"] if skill_id == "company-event-timeline" else None,
                    identity=search.get("identity"), form=search.get("form"))
                if skill_id == "filing-change-comparison":
                    distinct = [item for item in evidence if item["source"] not in filing_sources]
                    rejected += len(evidence) - len(distinct)
                    evidence = distinct
                    filing_sources.update(item["source"] for item in evidence)
                if rejected:
                    gaps.append(f"{search['heading']}有引用未通过公司、期间、版本或日期相关性检查，已排除。")
                self._check(result, "evidence:" + search["heading"], search["heading"] + " screened evidence", "passed" if evidence else "failed",
                            "" if evidence else "No retrieved citations passed company, period and source screening.")
                if not evidence:
                    gaps.append(f"未检索到能核对{search['heading']}主体与所需期间的实际引用片段。检索回答本身未作为证据。")
                    continue
                evidence_found = True
                self._append_evidence(search, evidence, result, parts, sections)
            # Excerpt provenance is a standing boundary, not evidence that a
            # requested topic is missing. Required scope/evidence checks above
            # and final semantic coverage/support review still govern success.
            if any(item.get("status") != "complete" for item in result.validation.get("evidence_processing", [])):
                coverage_notes.append("仍有检索原文未完成处理；只展示已处理且通过范围筛查的资料，不提供完整研究结论。")
            else:
                coverage_notes.append("返回的检索原文已分批处理；文字展示来源笔记与对应原文引用，公司、期间和披露日期按原文筛查。完整处理不代表理解无误，也不代表检索穷尽，不能证明不存在其他风险、原因或事件。")
        if skill_id == "earnings-change-explanation" and not valid_financial:
            gaps.append("缺少有效年度财务基线，不能确认变化前提，也不能完成数值归因。")
        if skill_id == "debt-liquidity-review":
            gaps.append("缺少完整债务、到期表、流动项目和利息字段；不计算偿债比率、信用评分，也不以资产减权益代替有息债务。")
        if skill_id == "filing-change-comparison":
            gaps.append("仅取得可见片段，尚未完成全文逐字对照；单侧缺失不能推断新增或删除，两侧同句也不能证明全文未变。")
        if skill_id == "company-event-timeline":
            gaps.append(f"事件范围为 {p['date_start']} 至 {p['date_end']}；片段内日期仅为原文可见日期，未明确标注的日期不当作发生日。未证明实时或完整覆盖。")
        if skill_id == "cash-flow-quality":
            parts.insert(0, "经营现金流率指经营现金流/营收；年度现金流与净利润并列不构成现金质量评分或自由现金流计算。")
        usable = valid_financial or evidence_found
        result.status = "partial" if usable and (gaps or missing_financial) else "complete" if usable else "blocked"
        gaps = list(dict.fromkeys(gaps))
        for index, gap in enumerate(gaps):
            self._check(result, "limitation:" + str(index), "Scope limitation", "unverified", gap)
        result.validation["limitations"] = list(gaps)
        result.validation["coverage_notes"] = coverage_notes
        if coverage_notes:
            parts.append("## 取证范围说明\n\n" + "\n".join(f"- {note}" for note in coverage_notes))
            sections.append({"heading": "取证范围说明", "body": "\n".join(coverage_notes), "citations": []})
        if gaps:
            limitations = "\n".join(f"- {gap}" for gap in gaps)
            parts.append("## 覆盖与缺口\n\n" + limitations)
            sections.append({"heading": "覆盖与缺口", "body": "\n".join(gaps), "citations": []})
        if _pdf_requested(query):
            pending = [item for item in result.validation.get("evidence_processing", [])
                       if item.get("status") != "complete"]
            if pending:
                self._check(result, "pdf-evidence-processing", "PDF export", "failed", "Evidence processing is incomplete.")
                parts.append("未生成 PDF：仍有检索原文未完成处理，不能交付完整研究报告。")
            elif result.status == "blocked" or (spec.financial and not valid_financial):
                self._check(result, "pdf-prerequisite", "PDF export", "failed", "No deliverable evidence or financial baseline.")
                parts.append("未生成 PDF：缺少可交付的有效证据或财务基线。")
            elif sections:
                title = "、".join(c["ticker"] or c["name"] for c in p["companies"]) + " " + spec.title
                exported = self._call("generate_pdf", {"title": title, "sections": sections}, result)
                if exported and isinstance(exported.get("file_path"), str) and exported["file_path"] and type(exported.get("size_bytes")) is int and exported["size_bytes"] > 0:
                    result.artifacts.append({"type": "pdf", "file_path": exported["file_path"], "size_bytes": exported["size_bytes"]})
                    parts.append("PDF 已生成，内容包括上述已取得结果及覆盖限制。")
                else:
                    result.status = "partial"
                    parts.append("PDF 导出失败；上方已取得的研究结果仍可查看。")
                    if exported is not None:
                        result.tool_calls[-1]["error"] = "PDF 导出未返回有效文件"
        prefix = "部分结果：以下仅覆盖已取得的年度数据或检索片段。" if result.status == "partial" else "暂未取得足以回答本请求的有效证据。" if result.status == "blocked" else ""
        result.answer = "\n\n".join(([prefix] if prefix else []) + parts)
        state["traces"] = deepcopy(result.tool_calls)
        state["result"] = result
        self._runs[id(result)] = state
        self._active = None
        return result

    @staticmethod
    def _stage_id(name, arguments):
        digest = hashlib.sha256(json.dumps(arguments, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]
        return "stage:" + name + ":" + digest

    def _call(self, name: str, arguments: dict, result: WorkflowResult) -> dict | None:
        stage_id = self._stage_id(name, arguments)
        state = self._active
        trace = {"name": name, "arguments": deepcopy(arguments), "error": None}
        cached = state["responses"].get(stage_id) if state else None
        if cached is not None:
            response = deepcopy(cached)
            trace["reused"] = True
        else:
            if state and state["allowed"] is not None and stage_id not in state["allowed"]:
                # A repaired baseline can create a new dependent search/PDF stage.
                # Previously failed unrelated stages must remain untouched.
                prior = any(self._stage_id(t["name"], t["arguments"]) == stage_id for t in state["traces"])
                if prior:
                    self._check(result, stage_id, name, "failed", "Stage was not selected for repair.", True)
                    trace["error"] = "工具执行失败或不可用"
                    result.tool_calls.append(trace)
                    return None
            try:
                response = self.tools.execute(name, arguments)
            except RunControlError:
                raise
            except Exception as exc:
                response = {"error": type(exc).__name__}
        result.tool_calls.append(trace)
        valid = isinstance(response, dict) and not response.get("error")
        if name == "rag" and isinstance(response, dict) and (valid or "evidence_processing" in response):
            progress = response.get("evidence_processing")
            if not isinstance(progress, dict):
                progress = {"status": "partial", "reason": "missing_processing_record",
                            "message": "检索结果缺少完整证据处理记录，未使用短引用替代。"}
            result.validation.setdefault("evidence_processing", []).append(
                deepcopy({key: value for key, value in progress.items() if key != "notes"}))
            covered = progress.get("status") == "complete"
            self._check(result, "evidence-processing:" + str(progress.get("result_id") or stage_id),
                        "Retrieved evidence processing", "passed" if covered else "failed",
                        "" if covered else progress.get("message") or "检索原文尚未全部处理。")
            valid = valid and covered
            if not covered:
                response = {**response, "error": progress.get("message") or "检索原文尚未全部处理。",
                            "repairable": False}
        if name == "generate_pdf" and valid:
            valid = (isinstance(response.get("file_path"), str) and bool(response["file_path"])
                     and type(response.get("size_bytes")) is int and response["size_bytes"] > 0)
        if not valid:
            trace["error"] = "工具执行失败或不可用"
            error = str(response.get("error", "")) if isinstance(response, dict) else ""
            permanent = (isinstance(response, dict) and response.get("repairable") is False) or bool(re.search(
                r"invalid arguments|unknown tool|not supported|unsupported|not implemented|not found|no data|"
                r"ValueError|TypeError|PermissionError|不支持|未配置|参数无效|数据不存在", error, re.I))
            self._check(result, stage_id, name, "failed", "Tool stage failed or returned an invalid response.", not permanent)
            return None
        if state is not None:
            state["responses"][stage_id] = deepcopy(response)
        self._check(result, stage_id, name, "passed")
        return response

    @staticmethod
    def _financial_shape(value: dict, company: dict, p: dict) -> bool:
        if not isinstance(value.get("answer"), str) or not value["answer"].strip():
            return False
        if value.get("ticker") != company["ticker"] or not isinstance(value.get("periods"), list) or not isinstance(value.get("facts"), list):
            return False
        if p["as_of"] and value.get("as_of") != p["as_of"]:
            return False
        if not isinstance(value.get("sections"), list) or not value["sections"]:
            return False
        if any(not isinstance(item, dict) or not isinstance(item.get("heading"), str)
               or not isinstance(item.get("body"), str) for item in value["sections"]):
            return False
        try:
            _iso_date(value.get("as_of"))
            return all(isinstance(period, dict) and _iso_date(period.get("start")) <= _iso_date(period.get("end"))
                       for period in value["periods"])
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _financial_coverage(value: dict, p: dict, result: WorkflowResult) -> tuple[bool, bool]:
        facts = [row for row in value["facts"] if isinstance(row, dict)]
        calculations = value.get("calculations") or {}
        calculated = calculations.get("results", []) if isinstance(calculations, dict) else []
        calculated = [row for row in calculated if isinstance(row, dict)]
        valid_facts = [row for row in facts if row.get("status") == "ok" and row.get("value") is not None and row.get("source_url")]
        valid_calculated = [row for row in calculated if row.get("status") == "ok" and row.get("value") is not None
                            and isinstance(row.get("inputs"), list) and row["inputs"]
                            and all(isinstance(fact, dict) and fact.get("status") == "ok" and fact.get("source_url") for fact in row["inputs"])]
        end_dates = {period["end"] for period in value["periods"]}
        complete = (len(end_dates) == p["years"]
                    and all(any(row.get("metric") == metric and row.get("period_end") == end for row in valid_facts)
                            for end in end_dates for metric in p["fact_metrics"])
                    and all(any(row.get("metric") == metric and row.get("period_end") == end for row in valid_calculated)
                            for end in end_dates for metric in p["metrics"]))
        evidence = list(valid_facts)
        for row in valid_calculated:
            evidence.extend(row["inputs"])
        seen = {(item["source"], item["text"]) for item in result.citations}
        for fact in evidence:
            text = (f"{value['ticker']} {fact.get('metric')}；期间 {fact.get('period_start') or '期末'} 至 {fact.get('period_end')}；"
                    f"值 {fact.get('value')} {fact.get('unit', 'USD')}；status={fact.get('status')}")
            pair = (fact["source_url"], text)
            if pair in seen:
                continue
            seen.add(pair)
            result.citations.append({"id": len(result.citations) + 1, "source": pair[0], "text": text})
            result.evidence_used.append(text)
            result.validation.setdefault("evidence", []).append({"source": pair[0], "text": text})
        return bool(valid_facts or valid_calculated), complete

    @staticmethod
    def _search_plan(skill_id: str, p: dict, runs: list[tuple[dict, dict]]) -> list[dict]:
        """Only code decides the count, order and purpose of KB calls."""
        searches = []
        run_by_ticker = {company["ticker"]: value for company, value in runs}

        def add(company: dict, heading: str, topic: str, *, filing: dict | None = None):
            value = run_by_ticker.get(company["ticker"])
            periods = list(p["document_periods"])
            if value and value["periods"]:
                periods = [value["periods"][0]["end"]]
            if filing:
                periods = [filing["period"]]
            identity = " ".join(filter(None, [company["name"], company["ticker"]]))
            # This tool ranks source text, rather than answering a prompt.
            # Rendering instructions dilute lexical and semantic relevance;
            # company, period, filing and cutoff checks remain in select_citations.
            terms = [identity, *periods, topic, p["focus"]]
            if p["as_of"]:
                terms.append(f"披露截止 {p['as_of']}")
            if skill_id == "company-event-timeline":
                terms.extend([p["date_start"], p["date_end"]])
            if filing:
                terms.extend([filing["form"], filing["identifier"]])
            query = " ".join(term for term in terms if term)
            searches.append({"company": company, "heading": heading, "query": query, "periods": periods,
                             "identity": filing["identifier"] if filing else None, "form": filing["form"] if filing else None})

        for company in p["companies"]:
            label = company["ticker"] or company["name"]
            if skill_id == "earnings-change-explanation":
                # A missing financial baseline cannot supply invented periods.
                if company["ticker"] in run_by_ticker:
                    add(company, f"{label} 业绩原因资料", "MD&A 年度营收 净利润 利润率变化 管理层说明")
            elif skill_id == "peer-company-comparison" and p["explanation_requested"]:
                add(company, f"{label} 业务差异资料", "业务模式 收入结构 年度业绩变化")
            elif skill_id == "cash-flow-quality" and p["explanation_requested"]:
                if company["ticker"] in run_by_ticker:
                    add(company, f"{label} 现金流差异资料", "经营现金流 净利润差异 营运资本 税款")
            elif skill_id == "company-risk-review":
                add(company, f"{label} 风险披露", "风险因素 经营风险 监管风险 供应链风险 财务暴露")
            elif skill_id == "company-business-overview":
                add(company, f"{label} 业务资料", "主要产品 服务 付费客户 收费方式 销售渠道 主要市场")
            elif skill_id == "financial-disclosure-analysis":
                add(company, f"{label} 财务披露资料", "财务报表附注 会计政策 MD&A 管理层讨论")
            elif skill_id == "company-event-timeline":
                add(company, f"{label} 事件资料", "公司公告 新闻事件 事件状态 发生日期 公告日期")
            elif skill_id == "filing-change-comparison":
                for position, filing in zip(("旧版", "新版"), p["filings"]):
                    add(company, f"{label} {position} {filing['period']} 片段", "风险因素 MD&A 披露变化", filing=filing)
            elif skill_id == "debt-liquidity-review":
                add(company, f"{label} 债务披露", "债务定义 债务到期 偿付安排")
                add(company, f"{label} 流动性披露", "现金可用性 受限现金 授信条件 融资契约")
            elif skill_id == "company-research-brief":
                add(company, f"{label} 业务资料", "公司业务 收入来源 产品 客户")
                add(company, f"{label} 风险披露", "经营风险 监管风险")
                if p["explanation_requested"]:
                    add(company, f"{label} 业绩说明", "MD&A 年度业绩变化 管理层说明")
        return searches

    @staticmethod
    def _append_evidence(search: dict, evidence: list[dict], result: WorkflowResult,
                         parts: list[str], sections: list[dict]) -> None:
        heading = search["heading"]
        bodies, pdf_bodies, sources = [], [], []
        for item in evidence:
            duplicate = next((c for c in result.citations if c["source"] == item["source"] and c["text"] == item["text"]), None)
            if duplicate:
                citation = duplicate
            else:
                citation = {"id": len(result.citations) + 1, "source": item["source"], "text": item["text"]}
                result.citations.append(citation)
                result.evidence_used.append(item["text"])
            # Preserve provenance separately from the generated note. Team and
            # acceptance consumers keep exact quotes as their evidence channel.
            if item not in result.validation.setdefault("evidence", []):
                result.validation["evidence"].append(deepcopy(item))
            source = item["source"].replace("\n", " ")
            label = f"[{citation['id']}] {source}"
            public_date = "、".join(item["publication_dates"]) or "未核验"
            summary = item.get("summary", "")
            bodies.append(f"引用 [{citation['id']}] · 公开日期：{public_date}\n\n"
                          + ("处理笔记：\n\n" + quote_markdown(summary) + "\n\n原文：\n\n" if summary else "")
                          + quote_markdown(item["text"]))
            pdf_bodies.append(f"{label}；公开日期：{public_date}\n"
                              + (f"处理笔记：{summary}\n原文：" if summary else "") + item['text'])
            sources.append(label)
        note = "以下为分批处理的来源笔记及精确原文引用；笔记是模型归纳，不是财务计算器核验结果，也不证明因果或最新性。"
        parts.append(f"## {heading}\n\n{note}\n\n" + "\n\n".join(bodies))
        sections.append({"heading": heading, "body": note + "\n\n" + "\n\n".join(pdf_bodies), "citations": sources})
