---
name: sec-annual-financial-analysis
description: Use for one company financial amount or percentage lookup: revenue, net income, assets, equity, cash, revenue/net-income YoY growth or net margin. 适用于单家公司财务查询、同比和净利率。经营现金流与利润并列、经营现金流率查询使用 cash-flow-quality；余额加债务到期说明使用 debt-liquidity-review；多公司对比、变化原因使用对应意图。季度或TTM查询仍按财务查询意图路由，由执行层说明能力限制。
---

# 公司年度财务分析

将自然语言问题转为可追溯的财务表格。模型识别查询范围；工作流程代码负责补齐基期、取数、计算和呈现，避免模型改写数字或错标财年。

## 适用范围与分流

- 本 skill 回答“多少、增长多少、利润率多少”。“为什么变化”交给[业绩变化归因](earnings-change-explanation.md)；多公司并列研究用[公司对比](peer-company-comparison.md)。这些链接是流程参考，不是可调用工具或自动加载指令。
- 当前能力：`tool_supported`，已有年度财务流程可执行；结果仍取决于 SEC 对该公司的字段覆盖。工具返回成功不等于全部指标可用。
- 仅列出已完成财年，不把最近披露的季度冒充年度；不扩展成估值、买卖建议或未经用户要求的报告。

## 运行入口

自动模式通过 Jev 路由选中本文件；显式 ReAct 按 `REACT_SKILL_FILES` 加载。财务请求调用 `analyze_financials(ticker, years, fact_metrics, metrics, as_of?)`；原 `get_financials` 和 `calculate_metrics` 由工作流程内部顺序调用。

- `ticker`：明确的美国股票代码；公司名称有歧义时先确认主体。
- `years`：用户要展示的最近完整财年数（1–10），不自行加基期。未指定年数时采用工具 schema 给出的默认展示年数。
- `fact_metrics`：用户要看的原始财务字段，可为空；可选 `revenue`、`net_income`、`assets`、`equity`、`cash`、`operating_cash_flow`。
- `metrics`：用户要求的计算指标，可为空，见下表。只查原始金额时传空数组。两个指标数组不能同时为空。
- `as_of`：仅在用户明确指定披露截止日时传入，格式 `YYYY-MM-DD`。否则省略，由工具使用 UTC 当天。它不是财年选择器，不能为补基期而改动。

用户指定“2020—2022 财年”时，当前入口没有起止财年选择参数，不能将 `as_of` 猜成 2022 年末，也不能把最近三年充作所需区间。明确该选择能力缺失；若用户同时提供披露截止日，仍要核对实际返回期间是否覆盖请求。公司或期间有歧义时先澄清，不默认 AAPL。

| 用户需求 | `metrics` |
| --- | --- |
| 营收同比 | `revenue_growth_yoy` |
| 净利润同比 | `net_income_growth_yoy` |
| 净利率 | `net_margin` |
| 经营现金流利润率 | `operating_cash_flow_margin` |

同一次请求合并该公司的所需字段和指标，不为每个指标单独取数。`get_financials` 和 `calculate_metrics` 是内部步骤，当前 ReAct 不向模型暴露这两个工具；不要直接调用它们。

## 工作流程保证

1. 按计算指标补齐所需基础字段。有同比时尝试获取展示年数加一的年度数据，并由计算器验证相邻期间连续性；数据源有缺口时不保证补齐。仅金额或利润率时不额外取基期。
2. 以同一披露截止日调用 `get_financials`，将返回的 `dataset_id` 原样交给 `calculate_metrics`。仅金额请求跳过计算。补取后必须使用重新返回的快照计算。
3. 逐项检查数据和计算的状态、币种、期间、源概念与公告版本；`missing`、`ambiguous`、`unavailable` 和 `error` 不当作零，按实际原因显示不可用。
4. 只展示用户要求的财年；额外基期不混入结果。取数上限为 10 年，十年同比的最早一年可能缺少基期，明确说明覆盖限制。
5. 直接用工具结果生成 `answer` 表格和 PDF 纯文本 `sections`。主表可能使用 USD、万美元或亿美元，单位随表保留；精确原值、公式和来源保留在展开详情中。百分数已经乘过 100，不重复缩放。

财年取 `period_end`；紧凑表头可直接用结束日期，详情保留“截至 YYYY-MM-DD 的财年”和完整区间。期间发生额保留 `period_start`；资产、权益、现金是期末余额，事实级开始日期为 null 时不补填。引用使用实际事实或计算输入的 `source_url`。

## 回答与扩展

- `answer` 包含公司、披露截止日、实际财年区间、金额、指标、公式、来源和限制。执行器直接采用这份确定性财务结果，不再让模型改写年份、数字或来源。
- 需要解释变化原因、风险或展望时，另调用 `search_knowledge_base` 获取文字证据。执行器单独保留检索回答与引用；该文字证据没有经过财务计算器的数值校验，不能凭财务变化推断业务原因。
- 用户明确要 PDF 时，完成取数和必要的检索后调用 `generate_pdf`，仅传标题和可选文件名。执行器使用工作流程的原始 `sections` 和检索证据填充正文，避免模型重新抄写财务数字。未要求导出或明确拒绝导出时，不调用 PDF 工具。
- 工具失败时只修正可识别的参数错误后再尝试一次；同一失败参数不重复调用。此为 skill 的行为要求，执行器当前只有总轮数限制，并没有请求去重保证。密钥与 SEC 请求身份只从本地配置读取。

## 结果验收

模型侧收到 `answer`、`dataset_id`、`ticker`、`as_of`，依据 `answer` 中的期间、状态和来源决定是否需要澄清或检索。`periods`、`facts`、`calculations`、`steps` 保存在服务端完整 trace 中，供开发者验收；不要假定模型能直接读取这些被执行器省略的字段。

- 完整：所需期间、字段和指标都有合格证据，答案保留工具结果。
- 部分：有效结果照常展示，同时保留缺年、缺基期、口径冲突或不可用原因；零值与缺失值分开。
- 阻塞：公司未确定、请求不受支持或取数失败；说明缺少什么，不输出替代数字。

这些是任务验收状态，不是现有 API 新增的返回字段。工具中的 `ok` 是数据与计算校验结果，不代表对公司财报作了审计。

## 数据边界

仅支持 SEC Company Facts 中的年度、全公司、10-K / 10-K/A、US-GAAP、美元数据，不支持季度、TTM、实时股价或预测。版本策略为 `latest_filed_as_of`：历史期间可能使用截止日前后续公告中的修订数，不能称为最初披露值。

## 示例

用户：“苹果最近三个完整财年的营收、净利润、各年同比和净利率是多少？”

调用 `analyze_financials`：

```json
{
  "ticker": "AAPL",
  "years": 3,
  "fact_metrics": ["revenue", "net_income"],
  "metrics": ["revenue_growth_yoy", "net_income_growth_yoy", "net_margin"]
}
```

流程内部获取四年数据、计算后仅展示三年。用户指定历史披露截止日时才加入 `as_of`；不要把示例公司或年份作为其他查询的默认值。

边界验收：

- “查询截至 2025-02-01 已披露的三年营收”：使用该 `as_of`，仅 `fact_metrics=["revenue"]`、`metrics=[]`；披露日晚于截止日的记录不能进入答案。
- “十年营收同比”：`years=10`，保留最早一年可能无基期的限制，不降成九年却声称完成。
- “净利润去年为负，今年同比是多少”：保留计算器对非正基期的不可用判断，不自行更改分母口径。
- “苹果本季度利润／未来三年预测”：说明本流程仅有年度已披露值，不把季度、TTM 或预测映射为年度参数。

## 开源参考与本项目改动

本文件在原有 SEC 工作流程基础上，以中文重新组织了下列开源方法；未安装上游插件或导入其工具代码。

- [Anthropic：SEC 报表提取参考](https://github.com/anthropics/financial-services/blob/60565064557ca77b12f62aa7877f365d111c129d/plugins/vertical-plugins/financial-analysis/skills/3-statement-model/references/sec-filings.md)，Apache-2.0：借鉴币种/量纲核验、真实财年和修订数标注；本项目收窄为 SEC Company Facts 的年度 US-GAAP USD 字段，通过不可变快照计算，移除 Excel、季度和预测依赖。
- [FinRobot：`ReportAnalysisUtils.analyze_income_stmt`](https://github.com/AI4Finance-Foundation/FinRobot/blob/63e1884a42ea7b729551a5424b4bd6a65af636e0/finrobot_autogen/finrobot/functional/analyzer.py)，Apache-2.0：借鉴历史报表与比率联合阅读；替换其行情服务数据和自由撰写数字的路径，使用本项目确定性工具。上游版权与许可证见 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。

## 实现入口

- [财务工作流程](../app/agent/tools/financial_analysis.py)
- [取数工具](../app/agent/tools/financials.py) · [指标计算工具](../app/agent/tools/financial_metrics.py)
- [SEC 数据适配](../app/finance/sec.py) · [不可变快照存储](../app/finance/store.py)
- [Skill 加载](../app/agent/skills.py) · [ReAct 执行器](../app/agent/react_executor.py)
