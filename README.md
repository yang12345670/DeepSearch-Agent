<a id="zh-cn"></a>

<h1 align="center">DeepSearch Agent</h1>

<p align="center"><strong>从资料出发，给出有据可查的回答。</strong></p>
<p align="center">文档问答 &nbsp;·&nbsp; 公司研究 &nbsp;·&nbsp; PDF 简报</p>

<p align="center">
  <strong>简体中文</strong> &nbsp;|&nbsp; <a href="#en">English</a>
</p>

<p align="center">
  <a href="#zh-use-cases">使用场景</a> &nbsp;·&nbsp;
  <a href="#zh-workflow">工作流程</a> &nbsp;·&nbsp;
  <a href="#zh-quick-start">快速开始</a> &nbsp;·&nbsp;
  <a href="#zh-finance">金融研究</a>
</p>

---

<a id="zh-use-cases"></a>
## 使用场景

**文档问答** — 上传 Markdown，从已有资料中查询概念、流程与技术细节，查看回答对应的来源。

> 这套系统在什么条件下触发缓存失效？

**公司研究** — 采集公司公告与新闻摘要，整理风险、经营情况，或比较不同公司。

> 根据已入库的公告，比较 AAPL 和 MSFT 披露的主要风险。

**研究简报** — 在网页或 API 提问，由研究流程检索资料、组织章节，并按明确要求生成 PDF。

> 总结 AAPL 的主要风险，生成一份带来源引用的 PDF 简报。

默认知识库为 `data/docs/` 中的技术教材。公告解读需要先采集金融资料；结构化财务取数直接访问 SEC，无需提前入库。

<a id="zh-workflow"></a>
## 工作流程

```mermaid
flowchart LR
    S["本地文档<br/>公告 · 新闻摘要"] --> I["切分与向量化<br/>构建索引"]
    I --> R["混合检索<br/>BM25 + 向量<br/>融合与重排"]
    Q["用户问题"] --> R
    R --> A["LLM 生成<br/>回答与来源"]

    classDef input fill:#f1f5f9,stroke:#94a3b8,color:#0f172a
    classDef process fill:#eff6ff,stroke:#60a5fa,color:#1e3a8a
    classDef output fill:#ecfdf5,stroke:#34d399,color:#064e3b
    class S,Q input
    class I,R process
    class A output
```

默认主线：**用户问题 → Jev 意图识别 → 参数提取与校验 → 对应 Skill 的固定步骤 → 结果与来源**。上图是其中的知识库检索子流程。

| 使用方式 | 工作流程 | 入口 |
| --- | --- | --- |
| **自动研究（默认）** | Jev 选择 Skill → 校验参数 → 固定工具步骤；无匹配则普通问答 | 网页、`/chat`、`/chat/stream`，`mode=auto` |
| **文档问答** | 重写或拆分问题 → 检索 → 验证与汇总 | 同上，`mode=orchestrator` |
| **ReAct 工具调用** | LLM 动态选择工具 → 执行 → 返回结果 | 同上，`mode=react` |

普通接口与网页共用执行逻辑，支持追问上下文、引用、聊天记录和 PDF 下载。SSE 发送进度事件，工作流完成后发送完整回答，不模拟逐字生成。关闭 RAG 只禁止知识库检索，SEC 财务取数仍可用。

Jev 在一次请求里判断候选意图和适用性；默认最高候选概率、适用性均达到 `0.80` 才直接路由。适用性不超过 `0.20` 时普通问答，其余情况或接口异常由现有大模型分类一次；仍不明确则澄清。阈值在 `.env` 中配置，是初始策略，不代表已测准确率。


<details>
<summary>架构：Agent / Harness / Runtime</summary>

| 层 | 目录 | 职责 |
| --- | --- | --- |
| Agent | `app/agent/` | Jev 路由、参数与金融口径校验、十个 Skill、显式 ReAct / RAG 编排 |
| Harness | `app/harness/` | 会话、上下文、`memory/`、任务范围继承、调用预算与事件 |
| Runtime | `app/runtime/` | 模型与 Jev 接口、检索、SEC、计算、PDF、存储适配 |

`app/contracts/` 定义跨层接口，`app/bootstrap.py` 组装依赖；HTTP 与下载地址转换留在 `app/api/`。Agent 通过注入的接口调用能力，Runtime 不反向启动 Agent。知识库工具只返回证据。

每次请求返回 `run_id`。Jev、模型、检索和工具调用经过 Harness 记录耗时与状态；模型提供的 token 用量随事件记录。`HARNESS_MAX_CALLS` 限制单次运行的调用次数，`HARNESS_RUN_TIMEOUT_SECONDS` 是调用边界的协作式截止时间；进行中的同步 I/O 仍由各客户端超时控制。

返回前，Harness 汇总执行检查，并核对回答覆盖范围、原始证据和导出文件，标记为完成、部分完成、未完成或待澄清。可补救的失败步骤最多追加一轮，复用成功结果，沿用同一运行预算；`HARNESS_REPAIR_MAX_ROUNDS=0` 可关闭补救。验收输入预算由 `HARNESS_ACCEPTANCE_INPUT_RATIO` 按模型窗口比例控制；验收不可用或超时不会冒充通过。页面和历史记录可展开查看缺口与补救情况。未通过完整验收的研究档案可保留，但其长期研究摘要只进入候选状态。模型核对不是外部事实审计，财务口径检查仍由代码完成。

聊天消息和结构化任务范围在 SQLite 中一起提交；兼容旧聊天记录。同一会话在单个服务进程内串行执行，多 worker 部署需要额外的跨进程协调。这里还不包含持久化断点恢复或通用代码沙箱。

Memory 逻辑位于 `app/harness/memory/`，存储适配位于 `app/runtime/storage/`。长期记忆以 `data/memory/wiki/` 中的主题 Markdown 页为准，保存结构化事实、来源、版本与关联主题；`wiki-index.sqlite3` 只是可重建索引。原始聊天、财务证据、研究档案和后台任务保存在 `data/chat.db`。后台从新对话与已验证结果逐步整理六类记忆：偏好、用户背景、研究方向、项目与约束、历史研究结论、分析经验。旧库需在暂停写入并备份后显式迁移，不会在启动时批量重学历史聊天。

在网页顶部打开 **我的记忆**，可查看六类内容、来源、整理进度与版本，编辑正文和有效期，锁定、暂停、忘记或导出 Markdown。页面编辑和自动沉淀经过同一个服务更新 Wiki 文件；人工修改默认锁定，冲突时保留草稿。偏好内保留全局、财报分析、公司研究、概念解释四个场景，本次要求优先，场景未设置时继承全局。普通稳定自述可自动保存；推断需多次独立支持，不足时显示为待核实。引用、临时要求和模型自己的回答不作为用户自述。忘记后屏蔽旧证据重放；彻底清除记忆不会顺带删除原始聊天。当前网页使用本地 demo 的默认用户，尚未接入多人身份系统。

对话提交时同时持久化整理任务，默认空闲 30 秒后处理，持续对话最长等待 120 秒；失败可重试、重启可继续。后台使用独立调用预算，输入/输出比例分别由 `MEMORY_CONSOLIDATION_INPUT_RATIO`、`MEMORY_CONSOLIDATION_OUTPUT_RATIO` 控制；可以在页面暂停全部或某类学习。有效记忆接入普通聊天、RAG、固定 Skill 和 ReAct；历史研究摘要带来源与日期，新的财务计算仍重新取数。运行中的来源删除和策略变更会在写入时再次校验。直接用编辑器改文件需先暂停写入，再经维护导入校验；不要同时绕过服务改文件。

会话上下文参考 [DeepSeek Harness 的压缩机制](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/compaction/compaction-basic/README.md) 自行实现：历史预算默认占扣除指令、工具、问题与预留后的可用空间的 10%，由 `app/harness/budgets.py` 统一计算。使用量超过历史预算的 80% 时，将旧对话整理为任务摘要，目标降到 60%，优先保留近期完整轮次。超长历史分批摘要；摘要与覆盖到的消息 ID 一起写入 SQLite，重启后续用，完整原文不删除。压缩失败且原文无法容纳时，本轮明确报错，不静默丢弃历史。

工具原始结果也保存在当前会话。模型接收有预算限制的结构化视图，可用 `read_tool_result` 按字段、页码回查精确数值，用 `read_session_history` 回查原始对话；压缩后的普通问答和 ReAct 均可使用这两个只读工具。金融计算仍读取原始快照，摘要不作为数字依据。比例由 `.env` 的 `MEMORY_*_RATIO` 和 `TOKEN_OUTPUT_RESERVE_RATIO` 配置：摘要占历史预算 10%，近期原文优先占 25%；运行中的工具步骤摘要按当轮可用输入预算计算。摘要输入、工具视图、回查页面分别占模型窗口的 12.5%、2.5%、1.25%；安全余量占 3.2%，输出预留取窗口的 2% 与实际 API 输出上限中较大者。摘要也受 `STRUCTURED_LLM_MAX_TOKENS` 限制，所有请求在发送前检查总长度。更换模型时同步更新模型名、`TOKENIZER_MODEL_NAME`、`CONTEXT_WINDOW_TOKENS` 与输出上限，记忆预算自动重算；窗口大小不会仅凭模型名称自动识别。摘要会产生额外模型调用。SQLite 保存的是会话与证据，不是中断任务的自动重放。

完成或部分完成的金融 Skill 自动生成研究档案：记录公司、参数、状态、时间、回答、来源及本轮工具证据引用。`search_research_archive` 可跨当前用户的会话检索，`read_research_archive` 可按字段和分页读取历史回答或原始工具结果；普通聊天（包括关闭 RAG）与 ReAct 均可使用。档案只代表当时的研究，不替代新任务的实时取数。删除来源会话会同时删除对应档案。

例如：说“以后做财报分析默认看最近五年”，等待后台整理完成后，新会话会采用五年；明确问“最近三年”仍优先采用三年。说“我从事银行研究”可形成背景记忆。页面中的待核实内容不会自动注入回答。偏好与档案上下文按 `.env` 中的 `MEMORY_PROFILE_*`、`MEMORY_ARCHIVE_*` 配置限额；模型失败保留聊天并显示重试状态。推断偏好与兴趣按证据时间窗口重新判断资格，人工确认内容不因闲置过期，有效期仍会执行。

记忆时间策略由 `MEMORY_TEMPORAL_ENABLED` 控制。明确偏好不衰减；近期档案推荐默认使用 90 天半衰期，时间因素最多影响 30% 的相关性分数。历史检索默认不施加时间惩罚，可分别筛选档案创建日期和原始年度报表的结束年份。任务参数默认 24 小时后停止自动继承，路由与 Skill 解析只使用有效时间范围内的任务对话；完整聊天和原始证据仍可回查。参数见 `.env.example` 的 `MEMORY_TIME_BLEND`、`MEMORY_*_HALF_LIFE_DAYS`、`MEMORY_SCOPE_IDLE_SECONDS`，修改后重启服务。时间计算本身不调用模型，也不删除记录。

</details>

<a id="zh-quick-start"></a>
## 快速开始

需要 **Python 3.10+** 和可用的模型 API。以下命令在项目根目录执行，适用于 macOS / Linux。

### 1. 安装依赖

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 2. 配置环境

首次使用时复制配置模板；已有 `.env` 则直接编辑，保留原有密钥。

```bash
cp .env.example .env
```

在 `.env` 中填写模型配置。使用其他兼容服务时，修改地址和模型名。

```dotenv
LLM_PROVIDER=openai
LLM_API_KEY=your-api-key
LLM_MODEL_NAME=gpt-4o-mini
TYPESAFE_API_KEY=your-typesafe-api-key
# LLM_BASE_URL=https://api.openai.com/v1
CHUNKER_CLASSIFIER=rule
```

### 3. 启动服务

```bash
python main.py
```

后端同时提供网页，无需单独启动前端。以下链接使用默认端口，可通过 `SERVER_PORT` 修改。

**[打开网页 →](http://localhost:8000)** &nbsp; **[浏览 API →](http://localhost:8000/docs)**

<details>
<summary>运行说明：模型、记忆与存储</summary>

- 服务启动时自动检查语料并更新索引；首次使用需要下载 embedding / reranker 模型。
- 修改分块或 embedding 配置后，运行 `python scripts/ingest_docs.py` 重建索引；长期记忆请使用新的 `MEMORY_INDEX_DIR`。
- 没有配置可用模型时，自动研究无法执行工具；普通问答只提供本地兜底响应。
- SQLite 保存聊天记录并提供网页追问上下文，无需 Redis。原有记忆模块仍可选用 Redis，地址由 `REDIS_URL` 配置。

</details>


<details>
<summary>统一配置：修改 .env 后重启服务</summary>

所有运行参数和提示词集中在 `.env`，完整默认值见 [`.env.example`](.env.example)，由 [`app/config.py`](app/config.py) 统一读取和校验。优先级为：**进程环境变量 → `.env` → `.env.example`**。

| 配置组 | 常用配置项 |
| --- | --- |
| 服务与前端 | `SERVER_HOST`、`SERVER_PORT`、`CORS_ALLOW_ORIGINS`、`FRONTEND_USE_RAG` |
| 模型与检索 | `LLM_*`、`EMBEDDING_*`、`CHUNK_SIZE`、`RAG_*`、`HYBRID_*` |
| Agent 与记忆 | `HARNESS_*`、`REACT_MAX_ROUNDS`、`TOKEN_*`、`SHORT_TERM_*`、`MEMORY_*` |
| 金融数据与存储 | `EDGAR_*`、`SEC_*`、`ALPHAVANTAGE_*`、`FINANCE_*`、`CHAT_DB_PATH`、`PDF_EXPORTS_DIR` |
| 提示词 | `REACT_SYSTEM_PROMPT`、`RAG_SYSTEM_PROMPT`、`PLANNER_SYSTEM_PROMPT` 等 |

列表支持 JSON 数组或逗号分隔。提示词可在引号内跨行书写，请保留输出标签和模板占位符。`API_BASE_URL` 留空表示网页连接同源后端；浏览器只接收公开地址与 RAG 默认开关。`.env` 不提交到 Git。

</details>

<a id="zh-finance"></a>
## 金融研究

支持采集 **SEC EDGAR** 的 `10-K`、`10-Q`、`8-K`，以及 **Alpha Vantage** 的新闻摘要与情绪元数据。

### 财务取数与计算

**问题 → SEC 财务数据 → 指标计算 → 带公告来源的回答**。需要解释业务原因时，再结合知识库检索。

| 工具 | 用途 |
| --- | --- |
| `analyze_financials` | 财务分析入口：按展示年数自动补齐同比基期，顺序取数、计算，并生成带来源的财务表格 |
| `get_financials` | 获取营收、净利润、资产、股东权益、现金和经营现金流；返回财年、币种、公告链接和数据快照 ID |
| `calculate_metrics` | 读取该快照，计算营收同比、净利润同比、净利率和经营现金流／营收比率，返回公式与原始输入 |
| `search_knowledge_base` | 查找已入库公告和新闻中的风险、业务变化与解释 |
| `generate_pdf` | 把研究结果与引用整理成 PDF |

当前财务工具支持 **SEC 年度 US-GAAP 美元数据**，不包含季度、TTM、股价或预测。`as_of` 是披露截止日，默认今天；按截止日前的最新披露取值，可能包含后续修订。同比校验连续财年和指标定义，利润率要求同一公告版本；数据缺失、冲突或分母非正会返回原因，不会补零。

<details>
<summary><strong>示例：计算 AAPL 的增长率和净利率</strong></summary>

在 `.env` 配置 `EDGAR_USER_AGENT=Your Name your-email@example.com`，重启服务后调用：

```bash
curl http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "获取 AAPL 最近三个财年的营收和净利润，计算营收同比、净利润同比和净利率，标明实际财年及公告来源。",
    "session_id": "financials-aapl",
    "mode": "react"
  }'
```

Agent 调用 `analyze_financials`，由代码依次执行 `get_financials` 和 `calculate_metrics`，共用同一份数据快照。展示三个财年的同比时，会自动获取第四年作为基期；数据不足时明确说明原因。财务数字和财年日期直接由工具生成，PDF 也复用同一结果。

流程说明保存在 [`skills/sec-annual-financial-analysis.md`](skills/sec-annual-financial-analysis.md)。自动模式从 `INTENT_SKILL_FILES` 白名单读取候选定义，只给所选流程加载指令；显式 ReAct 模式使用 `REACT_SKILL_FILES`。SEC 响应缓存一小时，计算快照保存在本地 `data/financial_cache/`，不提交到 Git。

[金融研究 Skill 目录](skills/README.md)收录 10 个场景的流程、开源来源和效果案例，并逐项说明现有工具覆盖与待补能力。默认自动路由覆盖这十个已注册流程；缺少资料或工具不支持的内容返回明确缺口，不代表完整研究能力。

`TYPESAFE_API_KEY` 只填本地 `.env`；留空时使用一次大模型兜底，并在 API 的 `routing.source` 中标记。`INTENT_ROUTER_ENABLED=false` 可关闭自动路由。所有默认配置见 `.env.example`，真实密钥不提交。

只评测路由、不执行财务工具：`python -m scripts.evaluate_intents --provider jev`。显式 `--provider fallback` 单独评测大模型兜底；这类结果不算 Jev 准确率。详见 [Skill 目录](skills/README.md)。


</details>


<details>
<summary><strong>配置数据源并采集</strong></summary>

在 `.env` 中增加：

```dotenv
FINANCE_DOCS_DIR=data/docs_finance
DOCS_DIR=data/docs_finance
INDEX_DIR=data/index_finance
EDGAR_USER_AGENT=Your Name your-email@example.com
ALPHAVANTAGE_API_KEY=your-alphavantage-api-key
```

保持 `DOCS_DIR` 与 `FINANCE_DOCS_DIR` 一致，采集和服务使用同一个 `INDEX_DIR`。

```bash
python scripts/ingest_finance.py
python main.py
```

重新运行采集脚本可更新资料。已有文档仅需重建索引时，运行 `python scripts/ingest_docs.py`。修改配置后重启服务。

</details>

<details>
<summary><strong>示例：生成公司风险 PDF 简报</strong></summary>

完成金融资料采集后，调用 ReAct API：

```bash
curl http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "根据知识库总结 AAPL 的主要风险，并生成带来源引用的 PDF 简报。",
    "session_id": "research-aapl",
    "mode": "react"
  }'
```

响应中的 `artifacts` 包含生成文件的服务端路径。

</details>

---

<a id="en"></a>

<h1 align="center">DeepSearch Agent</h1>

<p align="center"><strong>Turn your sources into answers you can trace.</strong></p>
<p align="center">Document Q&A &nbsp;·&nbsp; Company research &nbsp;·&nbsp; PDF briefs</p>

<p align="center">
  <a href="#zh-cn">简体中文</a> &nbsp;|&nbsp; <strong>English</strong>
</p>

<p align="center">
  <a href="#en-use-cases">Use cases</a> &nbsp;·&nbsp;
  <a href="#en-workflow">How it works</a> &nbsp;·&nbsp;
  <a href="#en-quick-start">Quick start</a> &nbsp;·&nbsp;
  <a href="#en-finance">Financial research</a>
</p>

---

<a id="en-use-cases"></a>
## Use cases

**Document Q&A** — Upload Markdown, ask about concepts, procedures, and technical details, and inspect the sources behind each answer.

> Under what conditions does this system invalidate its cache?

**Company research** — Ingest company filings and news summaries to explore risks, business performance, or company comparisons.

> Compare the main risks disclosed by AAPL and MSFT in the ingested filings.

**Research briefs** — Ask through the web UI or API to retrieve evidence, organize sections, and explicitly request a PDF when needed.

> Summarize AAPL's main risks and create a PDF brief with source references.

The default corpus in `data/docs/` contains technical learning material. Ingest financial sources for narrative research; structured financial tools query SEC directly without prior ingestion.

<a id="en-workflow"></a>
## How it works

```mermaid
flowchart LR
    S["Documents<br/>Filings · News"] --> I["Chunk & embed<br/>Build index"]
    I --> R["Hybrid search<br/>BM25 + vectors<br/>Fuse & rerank"]
    Q["User question"] --> R
    R --> A["LLM generation<br/>Answer & sources"]

    classDef input fill:#f1f5f9,stroke:#94a3b8,color:#0f172a
    classDef process fill:#eff6ff,stroke:#60a5fa,color:#1e3a8a
    classDef output fill:#ecfdf5,stroke:#34d399,color:#064e3b
    class S,Q input
    class I,R process
    class A output
```

Default path: **question → Jev intent routing → parameter extraction and validation → selected skill workflow → result with sources**. The diagram above shows its retrieval subflow.

| Mode | Workflow | Endpoint |
| --- | --- | --- |
| **Automatic research (default)** | Select a skill → validate parameters → fixed tool steps; unmatched requests use general Q&A | Web UI, `/chat`, `/chat/stream`, `mode=auto` |
| **Document Q&A** | Rewrite or decompose → retrieve → verify → summarize | Same endpoints, `mode=orchestrator` |
| **ReAct tools** | LLM dynamically selects tools → execute → return results | Same endpoints, `mode=react` |

Both endpoints share routing, follow-up context, citations and PDF downloads. SSE emits progress followed by a complete workflow answer, without simulated token streaming. Disabling RAG skips knowledge-base searches; SEC financial retrieval remains available.

Jev evaluates intent and applicability in one request. Initially, both top probability and applicability must reach `0.80` to route directly; applicability at or below `0.20` goes to general Q&A. Uncertainty or API errors invoke the existing LLM classifier once; unresolved requests ask for clarification. Thresholds are configurable starting values, not measured accuracy.


<details>
<summary>Architecture: Agent / Harness / Runtime</summary>

| Layer | Directory | Responsibility |
| --- | --- | --- |
| Agent | `app/agent/` | Jev routing, parameter/domain validation, ten Skills, explicit ReAct / RAG orchestration |
| Harness | `app/harness/` | Sessions, context, `memory/`, validated scope inheritance, call budgets and events |
| Runtime | `app/runtime/` | Model/Jev clients, retrieval, SEC, calculations, PDF and storage adapters |

`app/contracts/` defines shared ports; `app/bootstrap.py` wires dependencies. HTTP presentation and download URLs stay in `app/api/`. Agent uses injected capabilities; Runtime never starts an Agent. The knowledge-base tool returns evidence only.

Each request returns a `run_id`. Harness records Jev, model, retrieval and tool timing/status, plus token usage when the model client supplies it. `HARNESS_MAX_CALLS` bounds calls per run. `HARNESS_RUN_TIMEOUT_SECONDS` is a cooperative deadline checked between calls; in-flight synchronous I/O retains its client timeout.

Before delivery, Harness combines execution checks with answer coverage, original evidence and exported-file checks. Results are complete, partial, blocked or awaiting clarification. Repairable steps receive at most one extra round by default, reusing successful results within the same run budget; set `HARNESS_REPAIR_MAX_ROUNDS=0` to disable repairs. `HARNESS_ACCEPTANCE_INPUT_RATIO` scales review input to the model context window. Unavailable or timed-out reviews remain unverified. The UI and chat history expose gaps and repair outcomes. Research archives remain available, but summaries without complete acceptance enter long-term memory as candidates. Model review is not an independent factual audit; financial scope checks remain deterministic.

Messages and structured task scope commit together in SQLite, with legacy-history compatibility. Turns within one session are serialized in a single service process; multiple workers need external coordination. Durable checkpoint recovery and a general code sandbox are not included.

Memory policies live in `app/harness/memory/`, with adapters in `app/runtime/storage/`. Topic Markdown pages under `data/memory/wiki/` are the source of truth for structured facts, evidence, revisions and related topics. `wiki-index.sqlite3` is rebuildable. Original chats, financial evidence, research archives and durable background jobs remain in `data/chat.db`. New conversations and verified results feed six categories: preferences, background, research interests, projects and constraints, historical research, and analysis experience. Legacy migration requires paused writes and a backup; startup does not automatically relearn old conversations.

Open **我的记忆 (My memory)** to inspect all six categories, evidence, progress and revisions; edit content and validity dates; lock, pause, forget or export Markdown. Manual edits and automatic consolidation update the same Wiki files through one service. Edits lock the selected value by default, and conflicts preserve drafts. Preferences retain global, financial-analysis, company-research and concept-explanation scopes. Current instructions take priority, with global inheritance where a scope has no override. Stable self-statements may activate directly; inferred patterns need independent support and otherwise remain candidates. Quotes, temporary requests and model answers are not user self-statements. Forgetting blocks replay of old evidence; erasing a memory does not also delete its original chat. This local demo does not yet provide multi-user authentication.

Chat commits persist consolidation jobs in the same transaction. Processing starts after 30 idle seconds by default, with a 120-second maximum scheduling delay during continued conversation. Jobs retry failures and recover after restart. Background calls have independent budgets, controlled by `MEMORY_CONSOLIDATION_INPUT_RATIO` and `MEMORY_CONSOLIDATION_OUTPUT_RATIO`; learning can be paused globally or per category. Active memory is consumed by ordinary chat, RAG, fixed Skills and ReAct. Historical summaries retain dates and sources; new financial calculations still fetch source data. Source deletion and policy changes are revalidated at write time. External file editing requires paused writes followed by explicit maintenance import and validation.

Conversation context uses a self-developed policy inspired by [DeepSeek Harness compaction](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/compaction/compaction-basic/README.md). History defaults to 10% of headroom after instructions, tools, the question and reserves, calculated centrally in `app/harness/budgets.py`. Above 80% of that history budget, older turns become a task checkpoint targeting 60%, with recent complete turns retained where they fit. Long inputs are summarized in batches. SQLite stores the checkpoint and covered message ID for restart recovery while preserving every original message. If compaction fails and the original cannot fit, the turn reports an error instead of silently discarding history.

Full tool results also remain in the session. Models receive bounded structured views and can use `read_tool_result` for exact field/page access or `read_session_history` for original messages. Compacted ordinary chat and ReAct both support these read-only tools. Financial calculations continue to use original snapshots, never summary numbers. Configure `MEMORY_*_RATIO` and `TOKEN_OUTPUT_RESERVE_RATIO` in `.env`: summaries use 10% of the history budget, with a preferred 25% for recent verbatim turns; live tool-step summaries instead use the current input budget. Summary input, tool views and lookup pages use 12.5%, 2.5% and 1.25% of the model window. Safety headroom is 3.2%; output reserve is the larger of 2% of the window and the actual API completion ceiling. Summaries also respect `STRUCTURED_LLM_MAX_TOKENS`, and every complete request is checked before sending. When switching models, update the model name, `TOKENIZER_MODEL_NAME`, `CONTEXT_WINDOW_TOKENS` and completion ceilings together; memory budgets recalculate automatically, but window size is not inferred from the model name. Summarization adds model calls. Persisted conversation and evidence do not provide automatic replay of interrupted tasks.

Completed and partially completed financial Skills automatically create historical research archives containing companies, parameters, status, time, answer, citations and links to the run’s exact tool evidence. `search_research_archive` searches across the same user’s sessions; `read_research_archive` pages through original answers or tool results. Ordinary chat (including RAG off) and ReAct support these read-only tools. Archives describe past research and never replace fresh source retrieval for a new financial analysis. Deleting a source session also deletes its archives.

For example, “Default financial analysis to the last five years” becomes a cross-session default after background processing; an explicit “last three years” still takes priority. “I work in banking research” can form background memory. Candidates remain visible without entering answers. Configure bounded profile/archive context with `MEMORY_PROFILE_*` and `MEMORY_ARCHIVE_*` in `.env`. Model failures preserve chats and expose retry status. Inferred preferences and interests are re-evaluated against their evidence window; manually confirmed facts do not expire simply through disuse, while explicit validity dates still apply.

`MEMORY_TEMPORAL_ENABLED` controls time weighting. Explicit preferences remain valid until changed. Recent archive recommendations use a 90-day half-life with at most a 30% relevance-score adjustment; historical lookup applies no age penalty. Filter archive creation dates separately from the end year of an actual annual financial period. Task parameters expire after 24 hours by default; routing and Skill extraction use task conversation within that window, while full chat history and original evidence remain available for lookup. Configure `MEMORY_TIME_BLEND`, `MEMORY_*_HALF_LIFE_DAYS`, and `MEMORY_SCOPE_IDLE_SECONDS` in `.env`, then restart. Time weighting requires no model calls and deletes no records.

</details>

<a id="en-quick-start"></a>
## Quick start

Requires **Python 3.10+** and a working model API. Run the following commands from the repository root on macOS / Linux.

### 1. Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 2. Configure the environment

For a new installation, copy the template. If `.env` already exists, edit it directly to preserve credentials.

```bash
cp .env.example .env
```

Set the model configuration in `.env`. Change the base URL and model name for another compatible service.

```dotenv
LLM_PROVIDER=openai
LLM_API_KEY=your-api-key
LLM_MODEL_NAME=gpt-4o-mini
TYPESAFE_API_KEY=your-typesafe-api-key
# LLM_BASE_URL=https://api.openai.com/v1
CHUNKER_CLASSIFIER=rule
```

### 3. Start the app

```bash
python main.py
```

The backend also serves the web UI. The links below use the default port; change it with `SERVER_PORT`.

**[Open the web UI →](http://localhost:8000)** &nbsp; **[Explore the API →](http://localhost:8000/docs)**

<details>
<summary>Runtime notes: models, memory, and storage</summary>

- Startup checks the corpus and updates its index. The first use downloads embedding / reranker models.
- After changing chunking or embedding settings, run `python scripts/ingest_docs.py` to rebuild the index; use a new `MEMORY_INDEX_DIR` for long-term memory.
- Without a working model configuration, automatic research stops instead of running tools; general Q&A only provides local fallback responses.
- SQLite stores chat history and supplies web-chat follow-up context without Redis. The existing memory module can optionally use Redis, configured through `REDIS_URL`.

</details>


<details>
<summary>Central configuration: edit .env and restart</summary>

Runtime settings and prompts live in `.env`. See [`.env.example`](.env.example) for all defaults; [`app/config.py`](app/config.py) loads and validates them. Precedence: **process environment → `.env` → `.env.example`**.

| Group | Common settings |
| --- | --- |
| Server and browser | `SERVER_HOST`, `SERVER_PORT`, `CORS_ALLOW_ORIGINS`, `FRONTEND_USE_RAG` |
| Models and retrieval | `LLM_*`, `EMBEDDING_*`, `CHUNK_SIZE`, `RAG_*`, `HYBRID_*` |
| Agent and memory | `HARNESS_*`, `REACT_MAX_ROUNDS`, `TOKEN_*`, `SHORT_TERM_*`, `MEMORY_*` |
| Finance and storage | `EDGAR_*`, `SEC_*`, `ALPHAVANTAGE_*`, `FINANCE_*`, `CHAT_DB_PATH`, `PDF_EXPORTS_DIR` |
| Prompts | `REACT_SYSTEM_PROMPT`, `RAG_SYSTEM_PROMPT`, `PLANNER_SYSTEM_PROMPT`, and others |

Lists accept JSON arrays or comma-separated values. Quoted prompts can span lines; preserve output tags and template placeholders. Leave `API_BASE_URL` empty for same-origin requests. The browser receives only the public API address and default RAG toggle. `.env` stays out of Git.

</details>

<a id="en-finance"></a>
## Financial research

Ingest **SEC EDGAR** `10-K`, `10-Q`, and `8-K` filings, plus **Alpha Vantage** news summaries and sentiment metadata.

### Financial data and calculations

**Question → SEC financial facts → Metric calculation → Answer with filing sources**. Combine with knowledge-base search to explain business changes.

| Tool | Purpose |
| --- | --- |
| `analyze_financials` | Financial workflow entry: add the growth baseline automatically, fetch and calculate in sequence, then render financial tables with sources |
| `get_financials` | Fetch revenue, net income, assets, stockholders’ equity, cash and operating cash flow, with fiscal periods, currency, filing links and a dataset ID |
| `calculate_metrics` | Read that snapshot to calculate revenue growth, net income growth, net margin and operating cash flow margin, with formulas and input evidence |
| `search_knowledge_base` | Find risks, business changes and explanations in ingested filings and news |
| `generate_pdf` | Export research findings and references as a PDF |

Financial tools currently support **SEC annual US-GAAP facts in USD**; quarterly data, TTM, prices and forecasts are excluded. `as_of` is the filing cutoff, defaulting to today. Values use the latest eligible disclosures and may include later revisions. Growth requires consecutive fiscal periods and matching concepts; margins require the same filing version. Missing or conflicting data and nonpositive denominators return a reason, never an assumed zero.

<details>
<summary><strong>Example: calculate AAPL growth and net margin</strong></summary>

Set `EDGAR_USER_AGENT=Your Name your-email@example.com` in `.env`, restart the server, then call:

```bash
curl http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "Fetch AAPL revenue and net income for the latest three fiscal years. Calculate revenue growth, net income growth and net margin, with actual fiscal dates and filing sources.",
    "session_id": "financials-aapl",
    "mode": "react"
  }'
```

The agent calls `analyze_financials`, which runs `get_financials` and `calculate_metrics` in code using one snapshot. Displaying three years of growth automatically fetches a fourth year as the baseline; insufficient history is reported explicitly. The tool renders financial values and fiscal dates directly, and PDF exports reuse the same result.

The workflow instructions live in [`skills/sec-annual-financial-analysis.md`](skills/sec-annual-financial-analysis.md). Automatic mode reads candidate definitions from the `INTENT_SKILL_FILES` allowlist and loads only the selected skill for execution; explicit ReAct mode uses `REACT_SKILL_FILES`. SEC responses are cached for one hour; calculation snapshots stay in local `data/financial_cache/`, excluded from Git.

The [financial research skill catalog](skills/README.md) covers 10 workflows, their open-source references, acceptance cases, and current tool limitations. Automatic mode covers these ten registered workflows. Missing evidence and unsupported capabilities remain explicit gaps; this does not imply complete research coverage.

Set `TYPESAFE_API_KEY` only in local `.env`. An empty key uses one LLM fallback, identified in `routing.source`. Set `INTENT_ROUTER_ENABLED=false` to disable routing. Defaults live in `.env.example`; credentials stay out of Git.

Run routing-only evaluation with `python -m scripts.evaluate_intents --provider jev`, or explicitly choose `--provider fallback` to evaluate the LLM fallback separately. Neither invokes financial tools; fallback results are not Jev accuracy measurements.


</details>


<details>
<summary><strong>Configure and ingest sources</strong></summary>

Add to `.env`:

```dotenv
FINANCE_DOCS_DIR=data/docs_finance
DOCS_DIR=data/docs_finance
INDEX_DIR=data/index_finance
EDGAR_USER_AGENT=Your Name your-email@example.com
ALPHAVANTAGE_API_KEY=your-alphavantage-api-key
```

Keep `DOCS_DIR` and `FINANCE_DOCS_DIR` aligned, and use the same `INDEX_DIR` for ingestion and serving.

```bash
python scripts/ingest_finance.py
python main.py
```

Rerun ingestion to refresh sources. To rebuild an index from existing documents, run `python scripts/ingest_docs.py`. Restart the service after changing its configuration.

</details>

<details>
<summary><strong>Example: generate a company risk PDF brief</strong></summary>

After ingesting financial sources, call the ReAct API:

```bash
curl http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "Summarize AAPL risk factors from the knowledge base and create a PDF brief with source references.",
    "session_id": "research-aapl",
    "mode": "react"
  }'
```

The response's `artifacts` field contains the server-side path of the generated file.

</details>
