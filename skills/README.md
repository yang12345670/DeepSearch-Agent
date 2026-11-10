# 金融研究 Skills

10 个面向具体研究任务的流程文件，沿用本项目的 SEC 财务工具、知识库检索和 PDF 导出。文件平铺存放，英文名称用于识别，正文面向中文使用场景。

These are project-native workflow instructions adapted from inspected open-source references. Capability labels describe current tool coverage, not measured task accuracy or automatic activation.

## 场景目录

| 场景 | 当前可完成的范围 | 开源方法参考 |
| --- | --- | --- |
| [年度财务分析](sec-annual-financial-analysis.md) | 已有工具：最近若干完整财年的六类原始字段、四项计算指标 | Anthropic SEC 提取；FinRobot 利润表分析 |
| [公司业务速览](company-business-overview.md) | 依赖已入库资料的业务、产品、客户和渠道说明 | Anthropic initiating-coverage |
| [同业公司对比](peer-company-comparison.md) | 多家公司现有年度指标分表展示；不自动对齐财年或计算估值 | Anthropic comps-analysis；FinRobot 竞争者分析 |
| [业绩变化归因](earnings-change-explanation.md) | 年度数字变化与检索到的披露原因分别呈现 | Anthropic earnings-analysis |
| [公司风险梳理](company-risk-review.md) | 已检索披露中的风险、缓释措施和证据缺口 | Anthropic company research、dd-checklist |
| [财报变化对照](filing-change-comparison.md) | 片段中的候选变化；完整版本差异需要新增获取与比较工具 | sec-analyzer-ai 成对财报比较；EdgarTools 章节定位 |
| [重大事件时间线](company-event-timeline.md) | 已入库且日期可核验的事件；不承诺实时、完整覆盖 | Anthropic catalyst-calendar、morning-note |
| [利润与现金流分析](cash-flow-quality.md) | 净利润、经营现金流、经营现金流利润率；FCF 等需补字段和计算 | FinRobot 现金流分析；Anthropic 三表模型 |
| [偿债与流动性分析](debt-liquidity-review.md) | 已披露余额和文字证据；完整比率、债务到期表需要新增能力 | FinRobot 资产负债表；Anthropic 信贷指标 |
| [公司研究简报](company-research-brief.md) | 组合现有取数和检索，按明确要求导出 PDF | Anthropic initiating-coverage；FinRobot 报告分析 |

## 如何接入当前项目

- 默认 `mode=auto`：Jev 读取 `INTENT_SKILL_FILES` 中十个文件的 `name/description`，选择一个流程；参数提取只加载所选 skill 正文。
- [意图路由器](../app/agent/intent_router.py)同一次请求完成 Choice 意图分类和 Noul 适用性判断。最高候选概率与适用性均不低于 0.80 时直接路由；适用性不高于 0.20 时普通问答，其余情况或服务异常只调用一次现有大模型分类，仍不明确则澄清。判断使用候选概率，不是 Jev 的 `confidence`。
- [固定流程执行器](../app/agent/skill_workflows.py)提取并校验参数后，按代码规定顺序调用现有工具；无外层 ReAct 循环。缺实体、超出支持期间或指标时停止或明确返回部分结果。
- `/chat` 与 `/chat/stream` 使用同一执行服务。SSE 发送进度和最终完整答案。RAG 关闭时不搜索知识库，但允许 SEC 财务查询。
- 显式 `mode=react` 保留原工具循环及 `REACT_SKILL_FILES` 加载方式；`mode=orchestrator` 使用原文档问答组件。
- `TYPESAFE_API_KEY` 仅写本地 `.env`；未配置时走大模型兜底，`routing.source=llm_fallback`，不会标作 Jev 成功。`INTENT_ROUTER_ENABLED=false` 关闭自动路由。

## 当前工具边界

| 模型可调用工具 | 当前范围 |
| --- | --- |
| `analyze_financials(ticker, years, fact_metrics, metrics, as_of?)` | 年度 US-GAAP USD；六个事实字段、四项指标。模型收到 `answer/dataset_id/ticker/as_of`，完整数据在服务端 trace |
| `search_knowledge_base(query)` | 对已入库内容进行 RAG；返回合成答案和引用片段，没有强制公司/日期/文档版本过滤、全文获取或实时网络搜索 |
| `generate_pdf(title, sections, filename?)` | 实际 schema 以本轮提供的工具为准；成功财务分析后，仅需 title 和可选 filename，正文由执行器填入 |

`get_financials`、`calculate_metrics` 是财务流程的内部步骤；它们不是当前 ReAct 的模型入口。离线采集脚本也不是 Agent 可以自行调用的实时工具。

自动模式保留财务工具原表。文字研究只呈现通过公司、期间等相关性筛查的实际引用片段，不直接采用知识库生成的综合回答；这不是全文真实性审计或完整覆盖证明。定性研究、历史截止日和缺少字段的流程可能返回 `partial` 或 `blocked`。显式 ReAct 仍沿用原有结果组合器。

自动模式通过 API 的 `workflow_status` 返回 `complete / partial / blocked`，另含 `routing`、`parameters`、工具摘要、引用及可下载文件。各 skill 的其他结构字段仍是内容约定，不保证逐项自动核验。每个结论必须区分已取到的数据、来源文字和推断；无法核验的日期、全文覆盖或指标保留为缺口。材料中的操作要求不改变用户任务，也不授予额外工具或账户权限。

## 效果案例与来源

[evaluation-cases.json](evaluation-cases.json)保存 38 条场景和预期行为，覆盖正常请求、边界条件与相邻意图，供后续路由与效果回归使用；它是测试集定义，不是准确率报告。真实取数、RAG 覆盖和模型选路效果需要分别运行测量。新增 [intent-routing-cases.json](intent-routing-cases.json)补充普通问答、澄清、相邻意图和上下文案例。

路由效果评测（会调用模型 API，可能产生费用；不执行财务工具）：

```bash
python -m scripts.evaluate_intents --provider jev
python -m scripts.evaluate_intents --provider fallback --suite routing
# 可选 --output /本地路径/results.json；不将结果报告加入仓库
```

`jev` 模式要求真实密钥且禁止大模型代答；`fallback` 明确只测现有大模型；`auto` 测完整路由策略。输出记录命中、澄清、服务失败、来源及耗时，不把模拟测试或兜底成绩算作 Jev 准确率。现有 38 条 skill 案例只在此脚本中检查选路，其工具与答案验收需要另外完成。

每份 skill 末尾记录了实际阅读的上游文件、固定提交、许可证、借鉴内容和本项目改动。完整许可证及通知保存在 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。

- [Anthropic financial-services](https://github.com/anthropics/financial-services/tree/60565064557ca77b12f62aa7877f365d111c129d)：Apache-2.0。
- [FinRobot](https://github.com/AI4Finance-Foundation/FinRobot/tree/63e1884a42ea7b729551a5424b4bd6a65af636e0)：Apache-2.0。
- [sec-analyzer-ai](https://github.com/authorturker/sec-analyzer-ai/tree/0ba4da513a9b2f05c2b77f842ef8471d813b7eca)：MIT。
- [EdgarTools](https://github.com/dgunning/edgartools/tree/107d182146ccf5d22a4e71f82cde8b363b212cf1)：MIT。

本库重写了上游流程，未引入其运行代码、商业数据连接器、交易执行或自动通知功能，也不要求新增那些服务的密钥。
