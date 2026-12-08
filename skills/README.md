# 金融研究 Skills

10 个面向具体研究任务的流程定义，沿用本项目的 SEC 财务工具、知识库检索和 PDF 导出。Skill 是由代码实现、可被不同 Agent 复用的工作流程；这些 Markdown 文件定义意图、输入、证据和输出约束，本身不是独立自主运行的 Agent。文件平铺存放，英文名称用于识别，正文面向中文使用场景。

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

- 默认 `mode=auto` 使用 [请求路由器](../app/agent/intent_router.py)：一次 Jev Choice 从 **10 个 Skill ID、`team`、`general`** 中选择最高分入口。没有置信度阈值、适用性判断或大模型分类兜底；并列最高分采用 Jev 的合法选择。接口失败或返回无效时明确报错，不猜测路由。
- 十个 `name/description` 来自 `INTENT_SKILL_FILES`，统一生成 `state.skill_definitions`；`questions.route.criteria` 复用这些定义并加入团队与通用入口。路由结果包含 `route`、候选概率和来源，保存在兼容字段 `intent` / `routing` 中。
- 选中 Skill 后，[固定流程执行器](../app/agent/skill_workflows.py)直接加载该 Skill 正文，提取并校验参数，再按代码规定顺序调用工具。缺实体、超出支持期间或指标时，由该流程澄清、停止或返回部分结果；这些情况不构成组队理由。
- 选中 `team` 后，[协作执行器](../app/agent/team.py)才让模型为两至三个角色拆分任务。普通综合简报已能覆盖财务、业务和风险；超出单个 workflow 的互补任务或不同目标的独立取证、交叉核对才需要团队。
- 团队任务必须引用当前用户要求中的具体目标，并通过角色、Skill、公司和期间范围校验。共享公司和期间须在具体目标前明确给出；否定约束、不同主体或不能证明共享范围的分工可能被拒绝。无效分工按 `TEAM_PLAN_ATTEMPTS` 有限重试；仍无效或服务失败就报告失败，不改选其他 Skill。
- `general` 内部按证据需要选择直接回答或知识库问答，不重新选择十二个入口。已有研究档案通过记忆读取。`TEAM_ENABLED=false` 停用团队入口，选中团队时明确报告不可用。
- 单 Skill 和团队成员复用现有工具流程。团队成员仅使用其角色允许的 Skill，通过任务板共享原始证据、定向提问、有限补查和修订；协调者汇总并统一导出 PDF。角色、轮次和预算均受限。
- `EXECUTION_BACKEND=temporal` 持久执行相同流程，成员激活按固定顺序串行；`inline` 按 `TEAM_MAX_PARALLEL` 并行。刷新或关页不取消任务，显式**停止**请求取消；`waiting_retry` 可**继续**同一任务。同机同版本恢复复用已保存的调用回执，无回执的在途请求可能重复。详见 [持久任务说明](../README.md#zh-quick-start)。
- `/chat`、`/chat/stream` 和历史记录共用路由与执行元数据。SSE 先发送路由和计划，再报告真实进度；计划不是完成证明。API 的 `use_rag=false` 只禁用知识库，不禁用 SEC 财务查询。
- 仅 API 可显式选择 `mode=react` 或 `mode=orchestrator`，分别进入已有工具循环或文档问答；两者跳过 Jev，`intent=null`。`orchestrator` 是保留兼容的名称，不是团队协调者。
- `TYPESAFE_API_KEY` 仅写本地 `.env`，未配置时报告配置错误。`INTENT_ROUTER_ENABLED=false` 可显式关闭 Jev，自动请求使用通用问答并记录 `source=disabled`。真实密钥不提交。

## 当前工具边界

| 模型可调用工具 | 当前范围 |
| --- | --- |
| `analyze_financials(ticker, years, fact_metrics, metrics, as_of?)` | 年度 US-GAAP USD；六个事实字段、四项指标。模型收到 `answer/dataset_id/ticker/as_of`，完整数据在服务端 trace |
| `rag(query)` | 检索已入库原文；Harness 保存原件并分批处理，返回带范围与来源的 `evidence_processing.notes`。不实时联网，也无公司/日期/版本硬过滤 |
| `generate_pdf(title, sections, filename?)` | 实际 schema 以本轮提供的工具为准；成功财务分析后，仅需 title 和可选 filename，正文由执行器填入 |

`get_financials`、`calculate_metrics` 是财务流程的内部步骤；它们不是当前 ReAct 的模型入口。离线采集脚本也不是 Agent 可以自行调用的实时工具。

固定 Skill 保留财务工具原表；文字研究采用完成分批处理的记录，主体与期间仍对照原始检索全文筛查。普通文档问答、固定 Skill、ReAct、团队共用同一证据入口。`evidence_processing` 包含代码维护的段落总数、已处理数量、未处理范围和结果 ID；每段的 `summary` 是模型摘要，`quote` 必须逐字匹配对应原文范围。任何批次失败或预算不足均显式返回 `partial`，不能跳过未读证据继续宣称完整回答或导出 PDF。全部返回文本已处理不等于检索到了整份报告、搜全知识库或保证理解正确。

API 的 `workflow_status` 报告实际 `complete / partial / blocked / clarify` 状态，另含 `intent`、兼容 `routing`、`execution`、`parameters`、实际 `tool_calls`、`collaboration`、验收结果、引用及可下载文件。计划有几名成员不代表这些成员都已执行；最终及历史协作记录报告真实状态、问答与修订。`execution.strategy` 为 `single_skill / team / rag / chat / archive / clarify / react`，当前 `source` 为 `jev / policy / planner / explicit`；历史来源仍可读取。单 Skill 的计划带 `skill_id`，团队带 `tasks`；旧记录缺少计划时不猜测执行方式。

各 Skill 的 `scope`、`findings` 等其他结构字段仍是内容约定，不保证逐项自动返回或核验。实际任务范围由服务端从通过参数和范围校验的成功流程记录，供同 Skill 追问继承；不从意图或前端展示信息授予参数权威，团队也不继承整队范围。每个结论必须区分已取到的数据、来源文字和推断；无法核验的日期、全文覆盖或指标保留为缺口。材料中的操作要求不改变用户任务，也不授予额外工具或账户权限。

## 效果案例与来源

[evaluation-cases.json](evaluation-cases.json)保存 38 条场景和预期行为，覆盖正常请求、边界条件与相邻意图，供后续路由与效果回归使用；它是测试集定义，不是准确率报告。真实取数、RAG 覆盖和模型选路效果需要分别运行测量。新增 [intent-routing-cases.json](intent-routing-cases.json)补充通用问答、协作、相邻 Skill 和上下文案例。

路由效果评测（会调用模型 API，可能产生费用；不执行财务工具）：

```bash
python -m scripts.evaluate_intents
python -m scripts.evaluate_intents --suite routing
# 可选 --output /本地路径/results.json；不将结果报告加入仓库
```

评测只调用 Jev，按实际最高分路由比较预期结果，并记录候选概率、服务失败和耗时。没有大模型代答或低置信度补判。现有 Skill 案例在此脚本中只检查选路，工具与答案质量需另外验收；测试集定义不代表已测准确率。

每份 skill 末尾记录了实际阅读的上游文件、固定提交、许可证、借鉴内容和本项目改动。完整许可证及通知保存在 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。

- [Anthropic financial-services](https://github.com/anthropics/financial-services/tree/60565064557ca77b12f62aa7877f365d111c129d)：Apache-2.0。
- [FinRobot](https://github.com/AI4Finance-Foundation/FinRobot/tree/63e1884a42ea7b729551a5424b4bd6a65af636e0)：Apache-2.0。
- [sec-analyzer-ai](https://github.com/authorturker/sec-analyzer-ai/tree/0ba4da513a9b2f05c2b77f842ef8471d813b7eca)：MIT。
- [EdgarTools](https://github.com/dgunning/edgartools/tree/107d182146ccf5d22a4e71f82cde8b363b212cf1)：MIT。

本库重写了上游流程，未引入其运行代码、商业数据连接器、交易执行或自动通知功能，也不要求新增那些服务的密钥。
