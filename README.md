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
  <a href="#zh-public-https">公开 HTTPS</a> &nbsp;·&nbsp;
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
flowchart TD
    Q["用户问题＋必要上下文"] --> J["Jev 一次路由<br/>10 个 Skill / team / general"]
    J --> X["执行选中的流程<br/>单 Skill · 多 Agent · 通用问答"]
    X --> E["需要知识库时，统一调用 rag<br/>保存完整结果与回查 ID"]
    E --> P["Harness 自动分批读证据<br/>按原文范围记录完成进度"]
    P --> C{"证据全部处理完成？"}
    C -->|"是"| A["全部处理记录进入回答<br/>验收通过后交付／导出"]
    C -->|"否：预算不足或失败"| F["明确标记部分完成<br/>保留剩余范围，不交付完整报告"]
```

不需要知识库的聊天和纯 SEC 计算直接进入各自验收；上图的证据步骤适用于发生 `rag` 调用的任务。

默认主线：**用户问题 → Jev 从 12 个入口中选最高分 → 执行 → 结果验收**。候选为十个现有 Skill、`team` 和 `general`。选中 Skill 就直接运行对应 workflow；选中 `team` 才拆分成员任务；选中 `general` 进入通用问答。知识库检索在需要时使用 BM25 与向量混合检索、融合和重排。

| 使用方式 | 工作流程 | 入口 |
| --- | --- | --- |
| **自动研究（默认）** | Jev 最高分入口 → Skill / 团队协作 / 通用问答 | 网页仅使用此模式；API 使用 `mode=auto` |
| **显式文档问答** | 统一 `rag` → 分批处理全部返回证据 → 基于处理记录回答 | 仅 API，`mode=orchestrator` 为保留兼容的模式名 |
| **显式 ReAct 工具调用** | LLM 动态选择工具 → 执行 → 返回结果 | 仅 API，`mode=react` |

`/chat` 与 `/chat/stream` 共用执行逻辑，支持追问上下文、引用、聊天记录和 PDF 下载。SSE 先报告路由与执行计划，再发送实际阶段、工具和成员进度，完成后交付完整回答。网页分别展示请求路由、执行方式和实际状态；旧记录缺少执行计划时显示未知，不推断为单 Skill 或团队。网页不再提供 RAG 开关：系统按任务选择直接回答或知识库问答，知识库上传入口保留。API 的 `use_rag=false` 仍可明确禁止知识库检索，不影响 SEC 财务取数。

Jev 每次只回答一个 Choice 问题：`route`。代码校验返回格式和概率，再采用最高分候选；并列最高分时采用 Jev 返回的合法选择。没有置信度阈值，也不调用大模型重新分类。缺少密钥、接口失败或返回无效时明确报错，本次不执行研究工具。概率用于记录和评测，不代表结果正确率。

十个 Skill 的业务定义只在目录描述中维护一份，构造 `state.skill_definitions`；`questions.route.criteria` 复用这十条定义并加入 `team`、`general` 两个入口。缺少公司、期间或资料不构成组队理由，参数和证据检查留在具体执行流程内。

<details>
<summary>执行策略与分工范围</summary>

选中某个 Skill ID 后直接运行对应 workflow。选中 `team` 后，模型为两至三个角色分配目标和 Skill，代码校验后执行。普通综合简报已能覆盖财务、业务和风险，不因主题多就组队；不同目标的独立取证和交叉复核，或超出单个工作流的互补任务，才构成协作依据。

团队分工须对应本次请求中的具体原文主题，并匹配角色允许的 Skill、公司和期间。校验经有限重试仍未通过，或拆分服务失败时明确报告失败；不另选一个 Skill，也不宣称完成多人协作。有效分工简述保存在 `execution.decision_summary`，可在页面“查看执行计划”和 Trace 的 `execution.planned` 中查看。

当前团队范围校验要求共享公司和期间在具体目标前明确给出；带否定约束、不同子目标使用不同主体或无法证明范围共享的请求可能被拒绝，避免扩大研究范围。这些检查不保证路由完全正确。

`general` 内部根据回答是否需要资料，选择直接对话或知识库问答；这一步不重新选择十二个路由入口。档案查询继续使用已有记忆读取。`TEAM_ENABLED=false` 时，选中团队入口会报告不可用。`TEAM_PLAN_ATTEMPTS` 限制无效分工的重试；取消、根任务截止时间与预算耗尽仍直接生效。

</details>

<details>
<summary>API：路由、计划与实际执行</summary>

`/chat`、SSE 最终结果和聊天历史使用相同元数据：

| 字段 | 含义 |
| --- | --- |
| `intent` | 原始路由结果：`route`、`source`、`probabilities`、`top_probability`、`reason_code`；后续执行不改写它。字段名为 API 兼容保留，显式模式为 `null` |
| `routing` | `intent` 的兼容别名，保留给已有客户端 |
| `execution` | 执行计划：`strategy`、`source`、`reason_code` 和可选的 `decision_summary`；单 Skill 带 `skill_id`，团队带 `tasks` |
| `workflow_status` | 实际结果：`complete`、`partial`、`blocked` 或 `clarify` |
| `tool_calls` / `collaboration` | 实际工具调用，以及团队实际成员状态、补证与修订；计划成员数不代表已执行成员数 |
| `acceptance` | 覆盖检查、缺口与补救结果；不等同于外部事实审计 |

`execution.strategy` 为 `single_skill / team / rag / chat / archive / clarify / react`。当前 `source` 使用 `jev / policy / planner / explicit`，分别表示路由选择、系统规则、通用回答内部判断和显式 API 模式；历史记录中的旧来源仍可读取。团队的每条 `tasks` 包含 `agent`（`finance / documents / risk`）、`skill_id` 与 `objective`。计划确定后保留原样，实际完成情况另行报告。SSE 在执行前发送 `intent` 和 `execution` 事件，并保留兼容的 `routing` 事件。公开元数据不包含原始规划提示词或内部推理过程；历史计划仍可查看。

`mode=orchestrator` 是文档问答的旧 API 名称，对应 `DocumentQAOrchestrator`；它不指团队协调者，也不再做额外的问题拆分、词项验证或重写循环。旧类名 `AgentOrchestrator` 仍作为兼容别名。显式 `orchestrator` 和 `react` 均跳过 Jev 与团队规划；前者关闭 RAG 后使用普通聊天，后者仅在明确指定 `mode=react` 时进入工具循环。

</details>


<details>
<summary>多 Agent 协作：分工、补证与修订</summary>

路由选择团队并通过分工校验后，协调者从财务、文档和风险角色中分配两至三个成员。成员有各自的模型上下文和允许使用的工具，通过已有 Skill 取数或检索，再将原始证据登记到同一次运行的任务板。遇到需要另一位成员解释或补证的问题，可以定向提问；接收方检查已有来源，必要时追加一次其角色允许的 Skill，回复后由提问方修订判断。

Skill 是由代码定义、可被不同 Agent 复用的工作流程；`skills/*.md` 记录意图、输入和证据约束，本身不是独立运行的自主 Agent。团队只在已注册角色、Skill 和预算内协作，不会自动创造新工具或启动通用自主 Agent 群。

团队文档成员另可使用 `financial-disclosure-analysis` 解读财报附注、会计政策和一次性事项；明确要求评估这些披露中的风险时，风险成员也可使用该能力；它由 `TEAM_SKILL_FILES` 注册，不增加 Jev 的 12 个路由选项。验收逐段检查原文支持、来源归属和推理；`HARNESS_REVIEW_*` 单独配置审查模型、推理强度、输出上限与超时，调用仍计入原任务预算。

**分工 → 成员研究 → 定向追问与回复 → 修订 → 汇总验收**

`inline` 默认最多同时运行两个成员；`temporal` 为保持重放顺序，按固定顺序串行执行成员激活。默认最多两轮补证；没有实际缺口时跳过追问。所有成员共享根任务的调用预算、超时与取消信号。财务表格由代码保留，模型整理有来源支持的文字；PDF 由协调者统一导出。网页先展示计划与简要执行进度，完成后及历史记录中可展开协作问答，点击补证与修订旁的来源编号查看证据。

任务、消息、证据保存在当前用户会话的 SQLite 记录中；成员草稿不单独写入长期记忆，根任务只提交一轮最终对话。部分来源缺失时明确标注缺项。`temporal` 支持同机、同版本重启后的团队恢复，边界见下方持久任务说明；`inline` 保留原有请求生命周期。

`.env.example` 的 `TEAM_*` 配置控制启用、分工重试、并行数、轮次、子成员预算和上下文窗口占比。`TEAM_ENABLED=false` 停用团队入口；不会把团队请求改成其他路由。使用金融文档研究前仍需先将公告入库。

</details>

<details>
<summary>架构：Agent / Harness / Runtime</summary>

| 层 | 目录 | 职责 |
| --- | --- | --- |
| Agent | `app/agent/` | Jev 路由、团队分工与研究判断、十个 Skill、显式 ReAct / RAG 编排 |
| Harness | `app/harness/` | 会话、`memory/`、团队调度、任务板与消息、共享预算、验收与事件 |
| Runtime | `app/runtime/` | 模型与 Jev 接口、检索、SEC、计算、PDF、存储适配 |

`app/contracts/` 定义跨层接口，`app/bootstrap.py` 组装依赖；HTTP 与下载地址转换留在 `app/api/`。Agent 通过注入的接口调用能力，Runtime 不反向启动 Agent。Runtime 的 `rag` 只检索证据；普通问答、固定 Skill、ReAct 与团队都经过同一个 Harness 工具入口。原始结果先保存，代码再按原文范围切批，要求每批返回全部指定段落的摘要和可核对引句。完成进度由代码维护，模型不能自行宣称读完。全部处理记录必须进入下游回答；预算不足、修复后批次仍无效或仍有未处理段落时明确标记部分完成，禁止以完整报告或 PDF 交付。处理完成只覆盖本次返回的文本，不代表搜全知识库或证明模型理解无误。

证据批次失败后保留已成功的段落，只修复缺失或无效的部分，最多额外尝试两次（`EVIDENCE_REFINE_MAX_ATTEMPTS=2`，设为 `0` 可关闭）。可恢复的模型调用失败也受同一尝试上限约束；认证、配置错误不重试。每次修复仍受原任务的调用、时间与上下文预算限制，未补齐时明确返回部分结果并阻止完整 PDF。只有模型服务实际返回额度不足，才提示联系管理员充值 API 额度；系统内部调用、时间或批次上限只提示任务预算限制，不提示缴费。

每次请求返回 `run_id`。Jev、模型、检索和工具调用经过 Harness 记录耗时与状态；模型提供的 token 用量随事件记录。`HARNESS_MAX_CALLS` 限制单次运行的调用次数；模型和 SEC 请求使用各自的客户端超时，沙箱执行同时响应 Harness 的取消与截止时间。

财务指标计算和 PDF 排版由 `app/runtime/sandbox/` 调用独立 Docker 容器执行。容器不联网、不挂载宿主目录，使用非 root 用户、只读根目录和受限临时空间；每次只通过标准输入接收本次任务数据。默认 1 CPU、512 MB 内存、64 个进程，计算 30 秒、PDF 60 秒，单服务进程最多并行 2 个容器；超时、取消或输出超限会终止并删除容器。SEC 取数和模型调用仍在后端。后端核对快照、结果结构、来源和 PDF 字节完整性，再保存到用户目录，不重复计算指标。Docker 不可用时工具明确失败，不回退到宿主执行。

首次运行这些工具前，准备本地 Docker Engine，在 `.env` 配置 `SANDBOX_DOCKER_HOST` 的 Unix socket，然后构建工具镜像：

```bash
python -m scripts.build_sandbox
```

Mac 可使用 Colima：`colima start deepsearch-sandbox --runtime docker --vm-type vz --cpus 2 --memory 2 --disk 10 --mount none --activate=false --ssh-config=false --port-forwarder none --binfmt=false`，socket 为 `unix:///Users/<你的用户名>/.colima/deepsearch-sandbox/docker.sock`。重启电脑后先运行 `colima start deepsearch-sandbox`，再启动项目。所有资源参数在 `.env.example` 的 `SANDBOX_*` 中；实际凭证和本机配置只保存在 `.env`。修改 `sandbox_worker/` 后需要重新构建镜像。该沙箱只运行固定计算和排版代码，不提供任意 Python/Shell 执行。

返回前，Harness 汇总执行检查，并核对回答覆盖范围、原始证据和导出文件，标记为完成、部分完成、未完成或待澄清。可补救的失败步骤最多追加一轮，复用成功结果，沿用同一运行预算；`HARNESS_REPAIR_MAX_ROUNDS=0` 可关闭补救。验收输入预算由 `HARNESS_ACCEPTANCE_INPUT_RATIO` 按模型窗口比例控制；验收不可用或超时不会冒充通过。页面和历史记录可展开查看缺口与补救情况。未通过完整验收的研究档案可保留，但其长期研究摘要只进入候选状态。模型核对不是外部事实审计，财务口径检查仍由代码完成。

聊天消息和结构化任务范围在 SQLite 中一起提交；兼容旧聊天记录。后续参数继承使用实际成功且通过校验的 Skill 范围，不从意图或展示用计划猜测；团队只保留一个合格主要成员的范围，不继承整队范围。`temporal` 通过 SQLite 会话占用、任务文件锁与代际校验协调同机 API 和 Worker；`inline` 只在服务进程内串行化同一会话。当前持久执行面向单机，不支持跨主机共享这些本地锁和存储，也不提供通用代码沙箱。

Memory 逻辑位于 `app/harness/memory/`，存储适配位于 `app/runtime/storage/`。长期记忆以 `data/memory/wiki/` 中的主题 Markdown 页为准，保存结构化事实、来源、版本与关联主题；`wiki-index.sqlite3` 只是可重建索引。原始聊天、财务证据、研究档案和后台任务保存在 `data/chat.db`。后台从新对话与已验证结果逐步整理六类记忆：偏好、用户背景、研究方向、项目与约束、历史研究结论、分析经验。旧库需在暂停写入并备份后显式迁移，不会在启动时批量重学历史聊天。

在网页顶部打开 **我的记忆**，可查看六类内容、来源、整理进度与版本，编辑正文和有效期，锁定、暂停、忘记或导出 Markdown。页面编辑和自动沉淀经过同一个服务更新 Wiki 文件；人工修改默认锁定，冲突时保留草稿。偏好内保留全局、财报分析、公司研究、概念解释四个场景，本次要求优先，场景未设置时继承全局。普通稳定自述可自动保存；推断需多次独立支持，不足时显示为待核实。引用、临时要求和模型自己的回答不作为用户自述。忘记后屏蔽旧证据重放；彻底清除记忆不会顺带删除原始聊天。本地模式使用默认用户，公开模式按入口验证的身份区分用户。

完整问答提交时，在同一事务中按用户与会话累计唯一 `run_id`，无需额外计数器。默认满 10 轮，或首轮等待满 30 分钟，即封存本批并进入后台队列；后续问答进入下一批，重复提交和重试不重复计数。`MEMORY_CONSOLIDATION_TURN_THRESHOLD` 与 `MEMORY_JOB_MAX_WAIT_SECONDS` 可配置轮数和等待上限，新批次读取当前配置；页面显示累计轮数和最迟入队时间。研究档案由独立任务及时保存，不等待提炼；原始聊天不会因提炼被删除。后台按既有 Worker 并发领取任务，队列积压时实际开始处理可能晚于入队时间。失败可重试、重启可继续，大批次仍可能按证据预算拆分为多次模型调用。后台使用独立调用预算，输入/输出比例分别由 `MEMORY_CONSOLIDATION_INPUT_RATIO`、`MEMORY_CONSOLIDATION_OUTPUT_RATIO` 控制；可以在页面暂停全部或某类学习。有效记忆接入普通聊天、RAG、固定 Skill 和 ReAct；历史研究摘要带来源与日期，新的财务计算仍重新取数。运行中的来源删除和策略变更会在写入时再次校验。直接用编辑器改文件需先暂停写入，再经维护导入校验；不要同时绕过服务改文件。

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
<summary>持久任务：Temporal、停止与重启恢复</summary>

模板默认 `EXECUTION_BACKEND=inline`。要启用持久任务，在本机 `.env` 设置 `EXECUTION_BACKEND=temporal`、`SERVER_RELOAD=false`，并保持 `MEMORY_WIKI_ENABLED=true`（最终对话、档案与后台整理任务需要同一持久提交）。安装 Temporal CLI 并确认 `TEMPORAL_BINARY` 可执行。在项目根目录、同一 Python 环境中分别运行三个进程：

```bash
# 终端 1：持久 Temporal 服务
python -m scripts.start_temporal
# 终端 2：研究 Worker
python -m scripts.temporal_worker
# 终端 3：API 与网页
python main.py
```

Temporal 服务默认监听 `127.0.0.1:7233`，管理 UI 监听 `127.0.0.1:8233`；启动脚本只接受回环地址，以 `TEMPORAL_DB_PATH`（默认 `data/temporal/history.db`）保存 CLI 服务历史。公开 HTTPS 时，第三个进程改用 `python -m scripts.serve_public`，前两个进程仍单独运行；只公开经过认证的应用入口。保留 Temporal 数据库及应用数据，API 只提交和观察任务，Worker 执行研究。服务暂时不可用时任务保持排队，不回退到 inline。这是单机 CLI 开发服务，三个进程需长期运行；电脑重启后应手动启动，项目不提供操作系统开机自启保证。

网页提交后跟踪同一任务。刷新、关页、断线或 API 重启不会取消任务；重新打开会话会接回进度或已保存的结果。**停止**才会请求取消，执行中的能力退出前显示“正在停止”。自动重试耗尽后，只有 `waiting_retry` 显示**继续**；它沿用同一任务、已保存步骤和剩余预算，不重置调用次数或时间额度。继续次数和等待时间由 `TEMPORAL_MAX_MANUAL_RESUMES`、`TEMPORAL_WAIT_RETRY_SECONDS` 限制，完成、失败或取消的终态任务不能继续。任务的 `execution_status` 与答案的 `workflow_status`（完整、部分、受阻或待澄清）分别表示执行生命周期和交付完整度。

同机、相同代码与兼容配置下，Worker 或 Temporal 重启后自动恢复未结束任务。恢复边界是模型、分类、检索和工具调用的持久回执；已保存成功结果会复用，最终对话和发布文件按任务去重。进程中断时尚无回执的外部请求可能再次发送，工具内部未完成的工作也可能重做，不能据此承诺外部操作恰好执行一次。上下文和非秘密研究配置被冻结；代码或配置变化会阻止不兼容重放，应先结束旧任务再部署。

API：`POST /tasks` 使用 `client_request_id` 去重，网络重试须复用该标识；`GET /tasks/{task_id}?after=N` 读取状态及增量事件，`GET /tasks?session_id=...` 发现会话任务；`POST /tasks/{task_id}/cancel` 请求停止；`POST /tasks/{task_id}/resume` 提交 `expected_generation` 和唯一 `command_id`。所有操作使用当前认证身份。`/chat` 和 `/chat/stream` 观察同一持久执行服务；JSON 等待超时或等待继续时返回 HTTP 202 与任务引用。

</details>

<details>
<summary>Opik：查看完整执行链路</summary>

按 [本机 Opik 启动说明](containers/opik/README.md) 启动管理服务，在私有 `.env` 设置 `OPIK_ENABLED=true`，重启 API 和 Temporal Worker。管理页面为 [localhost:5173](http://127.0.0.1:5173)，项目名默认 `deepsearch-agent`，只供服务器本机访问，不经过公开隧道。

每次任务对应一条 Trace，展开可查看请求路由、执行策略、Agent 研究/互评/补查/修订、Skill、模型、检索、SEC 取数、计算/PDF 沙箱、记忆和验收。真实模型调用记录 Token；费用由 Opik 对支持的模型估算，不等同于供应商账单。后台记忆沉淀单独记录，并关联来源任务。网页答案中的“任务编号”对应 Trace 的 `metadata.run_id`。

默认只采集运行元数据。需要排查输入输出时，在本机 `.env` 设置 `OPIK_CAPTURE_CONTENT=true`；内容会脱敏、限制长度，密钥和认证信息始终过滤。Trace 是独立的运维记录，聊天删除不会自动删除 Opik 中的记录；含内容的 Trace 仅应保留在受控环境。

```bash
python -m app.runtime.observability                  # 查看待发送、失败、丢弃数量
python -m app.runtime.observability --flush          # 限时重发已脱敏的本地记录
python -m app.runtime.observability --run-id TASK_ID # 获取对应 Trace 链接
```

观测服务故障不会重跑模型或工具；独立本地队列恢复后补发。Temporal 的真实重试形成新的尝试记录，已保存回执的复用只标记为 replay，不重复计入 Token。任务最终状态以实际持久提交为准。队列有容量上限，磁盘不可写或容量耗尽时可能丢失观测记录，使用上述命令检查状态。`.env` 与 `data/observability/` 不提交。

</details>

<details>
<summary>链路 RSI：离线实验与版本选择</summary>

RSI 在离线实验中调整团队执行链路：成员之间的研究依赖、互评条件，以及最终验收失败后的定向修复。Jev 路由、金融计算、权限和证据校验保持固定。用户明确要求互相核对时，不会为了减少调用而删除这一步。

```mermaid
flowchart LR
    A[开发用例与失败记录] --> B[模型提出候选链路]
    B --> C[固定数据对照评测]
    C --> D{独立验证与测试通过?}
    D -->|是| E[保留候选版本]
    D -->|否| F[保留原链路与失败记录]
```

```bash
python -m scripts.evolve_team --cases benchmarks/team-workflows.json \
  --output data/evolution/experiment-01 --live
```

`--live` 会调用 `.env` 配置的模型；`RSI_*` 配置控制候选数量、请求预算和调用次数增幅。这里的成本门槛以**调用次数**计，不等同美元费用。每个请求发送前扣减实验预算。`--parent-strategy <hash>` 可复用同一输出目录里的开发集实验经验；验证集、测试集结果不会交给提案模型。

可追加 `--trace-feedback /path/development-opik.json` 导入开发阶段的 Opik 失败记录。导出包需包含 `source: "opik"`、`split: "development"`、`project_name`、`traces`，可选 `spans`；程序只保留失败阶段、缺项 ID、调用次数和 trace 引用，丢弃对话正文。不会自动扫描所有用户的 traces。复用旧策略时要求开发集完全一致，防止换分组后把已见过的题当成测试题。Opik 中的 `workflow.selected`、`workflow.research_layer`、`workflow.targeted_repair` 可查看实际版本与步骤。

默认只评测、保存版本。显式添加 `--promote` 后，也只有通过质量、回归、预算及**正常测试用例改善**的候选才能原子切换。`TEAM_WORKFLOW_VERSION=active` 使用已通过门槛的版本，无已选版本时使用原链路；设为 `baseline` 可回到原链路。运行中的任务保存完整版本快照，切换不会改变其恢复行为。代码更新仍遵守原有 Temporal 版本一致性检查。

本仓库的小型评测集使用固定的历史 Apple 财务快照与 10-K 原文节选（文件哈希、页码和节选位置见 [数据来源](benchmarks/fixtures/apple-fy2024/provenance.json)），并标注了人为制造的汇总漏项。每条回答另经独立的来源支持、因果方向与归因检查；运行时自评通过不等于实验通过。评估调用单独记账并计入总预算，优化器只看到开发题目、汇总指标与通用失败阶段计数（如执行、覆盖、来源支持），不读取具体缺失主题、评审详解或预期答案。它覆盖实际 Harness、Skill、协作、验收及修复，但固定了路由和取数，未测试实时数据、检索排名或 Docker 隔离。模拟模型的测试只能证明工程闭环，不能证明真实模型收益；测试集通过也不代表跨公司普遍改善。这是受约束的链路优化，尚未证明优化器本身持续变强。

</details>

<details>
<summary>运行说明：模型、记忆与存储</summary>

- 服务启动时自动检查语料并更新索引；首次使用需要下载 embedding / reranker 模型。
- 修改分块或 embedding 配置后，运行 `python scripts/ingest_docs.py` 重建索引；长期记忆请使用新的 `MEMORY_INDEX_DIR`。
- 没有配置可用模型时，自动研究无法执行工具；普通问答只提供本地兜底响应。
- SQLite 保存聊天记录并提供网页追问上下文；本地模式无需 Redis，公开账号登录模式使用 Redis 管理会话。原有记忆模块仍可选用 Redis，地址由 `REDIS_URL` 配置。

</details>


<details>
<summary>统一配置：修改 .env 后重启服务</summary>

所有运行参数和提示词集中在 `.env`，完整默认值见 [`.env.example`](.env.example)，由 [`app/config.py`](app/config.py) 统一读取和校验。优先级为：**进程环境变量 → `.env` → `.env.example`**。

| 配置组 | 常用配置项 |
| --- | --- |
| 服务与前端 | `SERVER_HOST`、`SERVER_PORT`、`CORS_ALLOW_ORIGINS` |
| 模型与检索 | `LLM_*`、`EMBEDDING_*`、`CHUNK_SIZE`、`RAG_*`、`HYBRID_*` |
| Agent 与记忆 | `HARNESS_*`、`REACT_MAX_ROUNDS`、`TOKEN_*`、`SHORT_TERM_*`、`MEMORY_*` |
| 金融数据与存储 | `EDGAR_*`、`SEC_*`、`ALPHAVANTAGE_*`、`FINANCE_*`、`CHAT_DB_PATH`、`PDF_EXPORTS_DIR` |
| 提示词 | `REACT_SYSTEM_PROMPT`、`RAG_SYSTEM_PROMPT`、`PLANNER_SYSTEM_PROMPT` 等 |

列表支持 JSON 数组或逗号分隔。提示词可在引号内跨行书写，请保留输出标签和模板占位符。`API_BASE_URL` 留空表示网页连接同源后端；浏览器只接收前端必要配置与当前登录身份。`.env` 不提交到 Git。

</details>

<a id="zh-public-https"></a>
## 公开 HTTPS

### 免费演示：ngrok + 项目账号登录

使用 ngrok 免费账号分配的固定开发域名，无需购买域名。在 macOS 上安装 `brew install ngrok redis`，从 [ngrok 控制台](https://dashboard.ngrok.com/get-started/your-authtoken) 获取现有 Authtoken；将配置只写入本地 `.env`：

```dotenv
PUBLIC_ACCESS_MODE=ngrok
PUBLIC_ORIGIN=https://your-assigned-name.ngrok-free.dev
NGROK_AUTHTOKEN=your-ngrok-authtoken
NGROK_ORIGIN_SECRET=replace-with-a-random-secret-of-at-least-32-characters
AUTH_MODE=password
AUTH_REDIS_MANAGED=true
AUTH_REDIS_URL=redis://127.0.0.1:6381/0
AUTH_SESSION_TTL_SECONDS=1800
SERVER_HOST=127.0.0.1
SERVER_PORT=8000
SERVER_RELOAD=false
API_BASE_URL=
```

用 `python -c 'import secrets; print(secrets.token_urlsafe(48))'` 生成 `NGROK_ORIGIN_SECRET`，将结果保存到 `.env`。先创建账号，密码在终端隐藏输入；启动命令见下方：

```bash
python -m scripts.manage_users create yang
# 忘记密码时在服务器上重设；旧会话随即失效
python -m scripts.manage_users reset-password yang
```

登录需要用户名、密码和图片验证码。验证码默认 6 位、不区分大小写、2 分钟有效，提交一次即失效；换图会作废上一张。图片获取有独立的 IP 和全局限流，原有登录限流继续生效。验证码用于增加自动化攻击成本。参数见 `.env.example` 中的 `AUTH_CAPTCHA_*`。

账号保存在本地 SQLite，密码只保存 Argon2id 哈希。浏览器使用 `Secure`、`HttpOnly` Cookie；Redis 只存随机会话凭证的 SHA-256 摘要，默认登录 30 分钟后过期，不滑动续期。同一账号新登录会使旧设备的下一次请求失效，已经受理的研究任务可完成。退出登录撤销当前会话。登录限流、同源校验和 CSRF 校验在调用 Agent 前执行。

启动器管理独立的本机 Redis（默认端口 6381、无持久化）、后端和隧道；全部停止或 Redis 重启后需要重新登录，账号和聊天仍保留。ngrok 只负责 HTTPS 转发，后台只监听本机，并验证隧道注入的私密请求头。当前账号由服务器管理员创建，不开放注册和邮箱找回。配置均在 `.env`；账号库、`.env` 和 `.secrets/` 不提交。

如需沿用 Google 登录，设 `AUTH_MODE=edge` 并配置 `NGROK_ALLOWED_EMAILS` 邮箱列表。项目账号与 Google 身份不会自动合并；已有用户迁移可由管理员在创建账号时显式指定 `--user-id`，须先核实原数据归属。

项目账号登录不使用 ngrok OAuth；流量和请求数仍受免费额度限制。第一次访问可能需要点击 ngrok 的 **Visit** 提示。额度以 [ngrok 官方说明](https://ngrok.com/docs/pricing-limits/free-plan-limits/) 为准。电脑休眠、断网或进程停止后，网站无法访问。该免费入口不包含模型 API 费用。

<details>
<summary><strong>可选：Cloudflare + 自有域名</strong></summary>


需要 Cloudflare 账号及活跃域名，并安装 `cloudflared` 2025.4.0 或更高版本。在 macOS 上可运行 `brew install cloudflared`。网页通过 SSE 接收进度，因此使用命名 Tunnel。 [Cloudflare Quick Tunnel 限制](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

1. 在 Cloudflare Zero Trust 为整个站点主机名（例如 `search.example.com`）创建自托管 Access 应用，启用邮件一次性 PIN 或已配置的身份提供方。用 Allow 规则指定获准邮箱，记录团队域名与该应用的 Audience（AUD）。 [Access 应用设置](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)
2. 创建远程托管的命名 Tunnel，将同一主机名指向 `http://127.0.0.1:8000`。保留原始 `Host`。将 Tunnel token 通过本地编辑器保存到仓库外的独立文件，使用 `chmod 600` 设置权限。 [创建 Tunnel](https://developers.cloudflare.com/tunnel/get-started/)
3. 在本机 `.env` 中填写以下配置，替换示例域名、AUD 和文件路径。若更改 `SERVER_PORT`，同步更新 Tunnel 的服务地址。

```dotenv
PUBLIC_ACCESS_MODE=cloudflare
AUTH_MODE=edge
PUBLIC_ORIGIN=https://search.example.com
CLOUDFLARE_ACCESS_ISSUER=https://your-team.cloudflareaccess.com
CLOUDFLARE_ACCESS_AUDIENCE=your-application-aud
CLOUDFLARE_TUNNEL_TOKEN_FILE=/absolute/path/to/tunnel-token
SERVER_HOST=127.0.0.1
SERVER_PORT=8000
SERVER_RELOAD=false
API_BASE_URL=
```

</details>

```bash
python -m scripts.serve_public --check
python -m scripts.serve_public
```

Tunnel 连接后，打开 `PUBLIC_ORIGIN` 登录。启动器确认未认证的回环请求收到 HTTP 401，再启动 Tunnel。按 Ctrl+C 会停止启动器管理的全部进程。公开模式按身份隔离会话、上传和导出，并限制请求次数和每个用户的 Markdown 上传存储用量。本地和公开登录模式均由 `MEMORY_AUTO_LEARNING_ENABLED` 控制后台自动学习，并遵守各用户及记忆类别的开关。研究档案和来源快照继续保存；自动提炼使用独立的后台预算，生成的长期记忆可在记忆页面查看和修改。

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
| `rag` | 查找已入库公告和新闻中的风险、业务变化与解释 |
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
    "mode": "auto"
  }'
```

Agent 调用 `analyze_financials`，由代码依次执行 `get_financials` 和 `calculate_metrics`，共用同一份数据快照。展示三个财年的同比时，会自动获取第四年作为基期；数据不足时明确说明原因。财务数字和财年日期直接由工具生成，PDF 也复用同一结果。

流程说明保存在 [`skills/sec-annual-financial-analysis.md`](skills/sec-annual-financial-analysis.md)。自动模式从 `INTENT_SKILL_FILES` 白名单读取意图候选定义；执行单 Skill 或团队成员任务时，只加载实际使用的 Skill 正文。显式 ReAct 模式使用 `REACT_SKILL_FILES`。SEC 响应缓存一小时，计算快照保存在本地 `data/financial_cache/`，不提交到 Git。

[金融研究 Skill 目录](skills/README.md)收录 10 个场景的流程、开源来源和效果案例，并逐项说明现有工具覆盖与待补能力。默认自动路由覆盖这十个已注册流程；缺少资料或工具不支持的内容返回明确缺口，不代表完整研究能力。

`TYPESAFE_API_KEY` 只填本地 `.env`；未配置时明确报告配置错误。`INTENT_ROUTER_ENABLED=false` 可显式关闭 Jev，自动请求进入通用问答并记录 `source=disabled`。所有默认配置见 `.env.example`，真实密钥不提交。

只评测 Jev 路由、不执行财务工具：`python -m scripts.evaluate_intents`。输出记录实际路由和候选概率；不使用大模型代答。详见 [Skill 目录](skills/README.md)。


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

完成金融资料采集后，调用自动研究 API：

```bash
curl http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "根据知识库总结 AAPL 的主要风险，并生成带来源引用的 PDF 简报。",
    "session_id": "research-aapl",
    "mode": "auto"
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
  <a href="#en-public-https">Public HTTPS</a> &nbsp;·&nbsp;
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
flowchart TD
    Q["Question + relevant context"] --> J["One Jev decision<br/>10 Skills / team / general"]
    J --> X["Run the selected path<br/>Skill · team · general QA"]
    X --> E["When sources are needed, call shared rag<br/>Save originals and lookup ID"]
    E --> P["Harness reads evidence in batches<br/>Code tracks completed source ranges"]
    P --> C{"All returned evidence processed?"}
    C -->|"Yes"| A["Pass all notes to the answer<br/>Accept, then deliver / export"]
    C -->|"No: budget or batch failure"| F["Explicit partial result<br/>Keep unread ranges; no complete report"]
```

Chat and SEC-only calculations go directly to their own acceptance checks. The evidence steps above apply to tasks that call `rag`.

Default path: **question → highest-scoring Jev route → execute → acceptance checks**. The twelve entries are ten existing Skills, `team`, and `general`. A Skill ID runs its workflow directly; `team` invokes task decomposition; `general` enters general QA. Knowledge-base requests use BM25 and vector retrieval, fusion and reranking when needed.

| Mode | Workflow | Endpoint |
| --- | --- | --- |
| **Automatic research (default)** | Highest-scoring Jev route → Skill / team / general QA | The web UI uses only this mode; API: `mode=auto` |
| **Explicit document Q&A** | Shared `rag` → batch-process all returned evidence → grounded answer | API only; `mode=orchestrator` is the retained legacy name |
| **Explicit ReAct tools** | LLM dynamically selects tools → execute → return results | API only; `mode=react` |

`/chat` and `/chat/stream` share execution, follow-up context, citations and PDF downloads. SSE reports the route and execution plan before actual stage, tool and member progress, then delivers the complete answer. The UI separates the route, execution method and actual status. Old records without a plan show an unknown execution method rather than an inferred single Skill or team. The web UI has no RAG toggle: execution selects direct answers or knowledge-base QA for the task, while document upload remains available. API clients can still explicitly deny knowledge retrieval with `use_rag=false`; SEC financial tools remain available.

Jev answers one Choice question, `route`. Code validates the response and selects the highest-scoring entry; a tied maximum uses the valid choice returned by Jev. There is no confidence threshold or LLM reclassification. Missing credentials, provider failures and malformed responses produce an explicit error before research tools run. Scores support inspection and evaluation; they are not measured answer accuracy.

The ten Skill descriptions are maintained once in the catalog and populate `state.skill_definitions`. `questions.route.criteria` reuses them and adds the `team` and `general` entries. Missing companies, periods or data do not justify a team; individual workflows validate parameters and evidence.

<details>
<summary>Execution and assignment scope</summary>

Selecting a Skill ID runs that workflow directly. Selecting `team` asks a model to assign tasks to two or three roles, then code validates scope. An ordinary company brief already covers financials, business and risks; multiple topics alone do not justify a team. Independent evidence gathering and cross-review across distinct goals, or complementary tasks beyond one workflow, can justify collaboration.

Assignments must quote concrete goals from the current request and respect role-allowed Skills, companies and periods. Failed validation after bounded retries, or a decomposition service failure, is reported explicitly; it does not select another Skill or claim completed teamwork. The accepted task summary appears in `execution.decision_summary`, the execution-plan details and the `execution.planned` trace event.

The team scope check requires shared company and period context before concrete goals. Requests with detected negation, different companies for individual goals, or unproven shared scope may be rejected rather than expanded. These checks do not guarantee perfect routing.

Within `general`, execution chooses direct chat or knowledge-base QA according to the evidence needed; it does not reselect among the twelve routes. Archive queries retain existing memory reads. `TEAM_ENABLED=false` makes the team entry unavailable. `TEAM_PLAN_ATTEMPTS` bounds retries for invalid assignments. Cancellation, root deadlines and exhausted budgets still propagate.

</details>

<details>
<summary>API: route, plan and actual execution</summary>

`/chat`, the final SSE result and chat history share these metadata fields:

| Field | Meaning |
| --- | --- |
| `intent` | Original route result: `route`, `source`, `probabilities`, `top_probability`, and `reason_code`; execution never rewrites it. The field name is retained for API compatibility; explicit modes use `null` |
| `routing` | Compatibility alias of `intent` for existing clients |
| `execution` | Plan with `strategy`, `source`, `reason_code`, and optional `decision_summary`; single Skills include `skill_id`, teams include `tasks` |
| `workflow_status` | Actual result: `complete`, `partial`, `blocked` or `clarify` |
| `tool_calls` / `collaboration` | Actual tool calls and team member states, evidence exchanges and revisions; planned members are not counted as executed members |
| `acceptance` | Coverage checks, gaps and repair outcomes; not an independent factual audit |

`execution.strategy` is `single_skill / team / rag / chat / archive / clarify / react`. Current sources are `jev / policy / planner / explicit`, representing the route, system rules, the internal general-answer decision, or an explicit API mode; older source values remain readable in history. Each team task contains `agent` (`finance / documents / risk`), `skill_id`, and `objective`. Plans remain unchanged after selection; actual completion is reported separately. SSE emits `intent` and `execution`, plus the compatibility `routing` event. Public metadata excludes raw planning prompts and internal reasoning; historical plans remain readable.

`mode=orchestrator` is the legacy API name for document Q&A, implemented by `DocumentQAOrchestrator`; it does not mean the team coordinator and no longer runs an extra query planner, lexical verifier or refinement loop. `AgentOrchestrator` remains a compatibility class alias. Explicit `orchestrator` and `react` both bypass Jev and team planning. The former uses chat when RAG is off; the latter enters the tool loop only when explicitly requested with `mode=react`.

</details>


<details>
<summary>Multi-agent collaboration: research, questions and revision</summary>

After routing selects a team and assignments pass scope checks, the coordinator assigns two or three finance, documents or risk specialists with private model contexts and scoped tools. They run existing Skills and register original evidence in one run-scoped task board. A member can ask a named teammate for clarification or evidence. The recipient checks shared sources, runs a Skill allowed for its role if needed, then replies so the requester can revise its assessment.

A Skill is a workflow implemented in code and reused by Agents. `skills/*.md` defines intent, input and evidence constraints; each file is not a standalone autonomous Agent. Collaboration stays within registered roles, Skills and budgets. It does not create new tools or a universal autonomous swarm.

The documents specialist also has a team-only `financial-disclosure-analysis` capability for filing notes, accounting policies and one-time items; the risk specialist may use it for explicitly requested risk assessments based on those disclosures. `TEAM_SKILL_FILES` registers it without changing Jev’s 12 routes. Acceptance audits each block for source support, attribution and reasoning. `HARNESS_REVIEW_*` configures its model, reasoning effort, output cap and timeout; the call still shares the original task budget.

**Assign → member research → ask and reply → revise → synthesize and check**

`inline` allows two simultaneous activations by default; `temporal` serializes member activations in a fixed order for replay. Both default to at most two peer rounds; sufficient evidence can end the exchange early. Members share the root call budget, deadline and cancellation. Code preserves financial tables, models organize supported prose, and only the coordinator exports the PDF. The UI first shows the plan and compact execution progress; final and historical answers expose full collaboration exchanges with source links.

Tasks, messages and evidence belong to the current user/session in SQLite. Member drafts are not separate long-term memory turns; the root commits one final conversation turn. Missing evidence is reported explicitly. `temporal` supports team recovery after a same-host, same-version restart within the boundaries below; `inline` keeps the original request lifecycle.

`TEAM_*` in `.env.example` controls enablement, decomposition retries, concurrency, rounds, child budgets and the context-window ratio. `TEAM_ENABLED=false` disables the team entry without silently rerouting team requests. Filing-based research still requires ingested financial documents.

</details>

<details>
<summary>Architecture: Agent / Harness / Runtime</summary>

| Layer | Directory | Responsibility |
| --- | --- | --- |
| Agent | `app/agent/` | Jev routing, specialist assignments and research decisions, ten Skills, explicit ReAct / RAG orchestration |
| Harness | `app/harness/` | Sessions, `memory/`, team scheduling, task board and messages, shared budgets, acceptance and events |
| Runtime | `app/runtime/` | Model/Jev clients, retrieval, SEC, calculations, PDF and storage adapters |

`app/contracts/` defines shared ports; `app/bootstrap.py` wires dependencies. HTTP presentation and download URLs stay in `app/api/`. Agent uses injected capabilities; Runtime never starts an Agent. Runtime `rag` only retrieves evidence. Ordinary QA, fixed Skills, ReAct and team members share one Harness tool entry. It saves originals, splits exact source ranges into batches, and requires notes and verifiable quotes for every assigned segment. Code owns completion progress. All completed notes must reach the downstream answer; budget exhaustion, unrepaired invalid batches or unread segments produce an explicit partial result and block delivery as a complete report or PDF. Completion covers the returned text, not exhaustive corpus retrieval or guaranteed model understanding.

Failed evidence batches retain successful segments and refine only missing or invalid ones, with at most two additional attempts (`EVIDENCE_REFINE_MAX_ATTEMPTS=2`; set `0` to disable). Recoverable model failures can use the same bounded attempts; authentication and configuration errors are not retried. Every attempt shares the original call, time and context limits; unresolved evidence remains explicitly partial and blocks a complete PDF. An actual provider quota error asks the user to contact the administrator to top up API credits. Internal call, time or batch limits are reported as task limits, never as a request to pay.

Each request returns a `run_id`. Harness records Jev, model, retrieval and tool timing/status, plus token usage when the model client supplies it. `HARNESS_MAX_CALLS` bounds calls per run. Model and SEC requests retain their client timeouts; sandbox execution also observes Harness cancellation and deadlines.

`app/runtime/sandbox/` runs financial calculations and PDF rendering in separate, disposable Docker containers. Each runs without networking or host mounts, as a non-root user with a read-only filesystem and bounded scratch space. Only the current task input arrives through stdin. Defaults: 1 CPU, 512 MB RAM, 64 processes, 30 seconds for calculations, 60 seconds for PDFs, and two concurrent containers per service process. Timeout, cancellation and excessive output terminate and remove the container. SEC retrieval and model calls stay on the backend. The host checks snapshot identity, result structure, evidence and PDF byte integrity before publishing to the owner's export directory; it does not repeat financial arithmetic. Docker failures never fall back to host execution.

Before using these tools, prepare a local Docker Engine, configure its Unix socket as `SANDBOX_DOCKER_HOST` in `.env`, and build the tool image:

```bash
python -m scripts.build_sandbox
```

On macOS, use `colima start deepsearch-sandbox --runtime docker --vm-type vz --cpus 2 --memory 2 --disk 10 --mount none --activate=false --ssh-config=false --port-forwarder none --binfmt=false`. Its socket is `unix:///Users/<your-user>/.colima/deepsearch-sandbox/docker.sock`. After rebooting, run `colima start deepsearch-sandbox` before starting the app. Resource settings are documented as `SANDBOX_*` in `.env.example`; credentials and machine settings stay in local `.env`. Rebuild the image after changing `sandbox_worker/`. This sandbox runs fixed calculation/rendering code, not arbitrary Python or shell commands.

Before delivery, Harness combines execution checks with answer coverage, original evidence and exported-file checks. Results are complete, partial, blocked or awaiting clarification. Repairable steps receive at most one extra round by default, reusing successful results within the same run budget; set `HARNESS_REPAIR_MAX_ROUNDS=0` to disable repairs. `HARNESS_ACCEPTANCE_INPUT_RATIO` scales review input to the model context window. Unavailable or timed-out reviews remain unverified. The UI and chat history expose gaps and repair outcomes. Research archives remain available, but summaries without complete acceptance enter long-term memory as candidates. Model review is not an independent factual audit; financial scope checks remain deterministic.

Messages and structured task scope commit together in SQLite, with legacy-history compatibility. Follow-up parameters come from an actual successful, validated Skill scope, never inferred from intent or a display plan. A team can retain one validated primary member's scope, not the whole team's scope. `temporal` coordinates API and Worker processes on one host through SQLite session occupancy, task file locks and generation checks; `inline` serializes a session only within one service process. Durable execution currently targets one host, without cross-host sharing of these local locks and stores or a general code sandbox.

Memory policies live in `app/harness/memory/`, with adapters in `app/runtime/storage/`. Topic Markdown pages under `data/memory/wiki/` are the source of truth for structured facts, evidence, revisions and related topics. `wiki-index.sqlite3` is rebuildable. Original chats, financial evidence, research archives and durable background jobs remain in `data/chat.db`. New conversations and verified results feed six categories: preferences, background, research interests, projects and constraints, historical research, and analysis experience. Legacy migration requires paused writes and a backup; startup does not automatically relearn old conversations.

Open **我的记忆 (My memory)** to inspect all six categories, evidence, progress and revisions; edit content and validity dates; lock, pause, forget or export Markdown. Manual edits and automatic consolidation update the same Wiki files through one service. Edits lock the selected value by default, and conflicts preserve drafts. Preferences retain global, financial-analysis, company-research and concept-explanation scopes. Current instructions take priority, with global inheritance where a scope has no override. Stable self-statements may activate directly; inferred patterns need independent support and otherwise remain candidates. Quotes, temporary requests and model answers are not user self-statements. Forgetting blocks replay of old evidence; erasing a memory does not also delete its original chat. Local mode uses a default user. Public mode separates users by the identity verified at the public entry point.

Completed turns are collected per user and session in the chat transaction, using unique run IDs without a separate counter. A batch is sealed and queued at 10 turns or 30 minutes after its first turn, whichever comes first. Subsequent turns start a new batch; duplicate commits and retries do not count again. Configure new batches with `MEMORY_CONSOLIDATION_TURN_THRESHOLD` and `MEMORY_JOB_MAX_WAIT_SECONDS`; the memory panel shows turn progress and the queue deadline. Independent archive jobs save research snapshots promptly without waiting for consolidation. Consolidation does not delete original chats. Existing workers drain the queue with bounded concurrency, so a backlog can delay execution beyond the queue deadline. Jobs retry failures and recover after restart; large batches may split into multiple model calls to respect evidence budgets. Background calls have independent budgets, controlled by `MEMORY_CONSOLIDATION_INPUT_RATIO` and `MEMORY_CONSOLIDATION_OUTPUT_RATIO`; learning can be paused globally or per category. Active memory is consumed by ordinary chat, RAG, fixed Skills and ReAct. Historical summaries retain dates and sources; new financial calculations still fetch source data. Source deletion and policy changes are revalidated at write time. External file editing requires paused writes followed by explicit maintenance import and validation.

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
<summary>Durable tasks: Temporal, Stop and restart recovery</summary>

The template defaults to `EXECUTION_BACKEND=inline`. To enable durable tasks, set `EXECUTION_BACKEND=temporal` and `SERVER_RELOAD=false` in local `.env`. Keep `MEMORY_WIKI_ENABLED=true`, required for the durable commit of final turns, archives and background memory jobs. Install Temporal CLI and ensure `TEMPORAL_BINARY` is executable. From the project root, using the same Python environment, run three separate processes:

```bash
# Terminal 1: persistent Temporal service
python -m scripts.start_temporal
# Terminal 2: research Worker
python -m scripts.temporal_worker
# Terminal 3: API and web UI
python main.py
```

Temporal defaults to `127.0.0.1:7233`, with its management UI on `127.0.0.1:8233`. The launcher accepts only loopback addresses and stores CLI history at `TEMPORAL_DB_PATH` (default `data/temporal/history.db`). For public HTTPS, replace the third command with `python -m scripts.serve_public` and keep the first two processes running separately; expose only the authenticated application. Retain both Temporal and application data. The API submits and observes tasks; the Worker executes research. An unavailable service leaves tasks queued without falling back to inline execution. This uses the single-host CLI development service; keep all three processes running and restart them manually after reboot. The project does not provide OS boot-time startup.

The page follows the same task after submission. Refreshing, closing the page, disconnecting or restarting the API does not cancel it; reopening the session reattaches to progress or the saved result. **Stop** requests cancellation, with “stopping” shown until the active capability exits. After automatic retries are exhausted, **Continue** is available only in `waiting_retry`. It reuses the task, saved steps and remaining budget, without resetting call counts or time allowance. `TEMPORAL_MAX_MANUAL_RESUMES` and `TEMPORAL_WAIT_RETRY_SECONDS` bound continuation count and waiting time. Completed, failed and cancelled tasks cannot continue. Task `execution_status` describes the execution lifecycle; answer `workflow_status` separately describes delivery completeness.

Unfinished tasks recover automatically after Worker or Temporal restarts on the same host with the same code and compatible settings. Recovery uses durable receipts at model, classifier, retrieval and tool-call boundaries. Saved successful results are reused, and final turns and published files use task identities for deduplication. An external request whose receipt was not saved before interruption may be sent again; interrupted work inside a tool may repeat. This does not guarantee exactly-once external operations. Context and nonsecret research settings are frozen. Changed code or settings block incompatible replay; finish old tasks before deploying changes.

API: `POST /tasks` deduplicates by `client_request_id`, which must be reused for network retries. `GET /tasks/{task_id}?after=N` returns status and incremental events; `GET /tasks?session_id=...` discovers session tasks. `POST /tasks/{task_id}/cancel` requests Stop; `POST /tasks/{task_id}/resume` takes `expected_generation` and a unique `command_id`. All operations use the authenticated owner. `/chat` and `/chat/stream` observe the same durable execution service; JSON returns HTTP 202 with a task reference on its wait timeout or while awaiting Continue.

</details>

<details>
<summary>Opik: inspect the execution trace</summary>

Follow the [local Opik setup](containers/opik/README.md), enable `OPIK_ENABLED=true` in private `.env`, and restart the API and Temporal Worker. The dashboard is [localhost:5173](http://127.0.0.1:5173); the default project is `deepsearch-agent`. It is bound to loopback and stays outside the public tunnel.

One trace follows each task through intent routing, execution planning, specialist research/review/follow-up/revision, Skills, models, retrieval, SEC data, calculation/PDF sandboxes, memory and acceptance. Actual LLM calls include token usage; supported-model costs are Opik estimates, not provider invoices. Background memory work has separate traces linked to source runs. The answer's task ID matches `metadata.run_id`.

Metadata-only capture is the default. Enable `OPIK_CAPTURE_CONTENT=true` locally to inspect redacted, length-limited inputs and outputs. Credentials are always filtered. Traces are separate operational records: deleting a conversation does not delete its Opik traces. Keep content-bearing traces in a controlled environment.

```bash
python -m app.runtime.observability
python -m app.runtime.observability --flush
python -m app.runtime.observability --run-id TASK_ID
```

Telemetry failures never re-execute business calls. A separate local outbox retries delivery when Opik recovers. Temporal retries get separate attempts under the same root trace; cached receipts create replay markers without duplicate token usage. Final status follows the committed task. The queue is bounded; full queues or unavailable storage can drop telemetry, so inspect the operational counters. `.env` and `data/observability/` remain untracked.

</details>

<details>
<summary>Workflow RSI: offline experiments and version selection</summary>

Offline experiments can change research dependencies, peer-review conditions, and targeted repair after final acceptance fails. Jev routing, financial formulas, permissions and evidence checks stay fixed. Explicitly requested peer checks cannot be removed to save calls.

```bash
python -m scripts.evolve_team --cases benchmarks/team-workflows.json \
  --output data/evolution/experiment-01 --live
```

The model proposes a restricted workflow manifest using development results. Candidates run against fixed evidence, then separate validation and test cases. No holdout feedback reaches the proposer. `RSI_*` settings control limits; the cost gate measures **request counts**, not dollars. Every request consumes budget before it starts. `--parent-strategy <hash>` reuses development-only lessons stored in the same output directory.

Optional `--trace-feedback /path/development-opik.json` accepts an explicit export with `source: "opik"`, `split: "development"`, `project_name`, `traces`, and optional `spans`. Only bounded failure stages, gap IDs, call counts and trace references reach the proposer; conversation prose is discarded. It never scans all users' traces. Parent-strategy reuse requires an identical development set, preventing previously seen questions from becoming a new holdout. Runtime Opik spans include `workflow.selected`, `workflow.research_layer`, and `workflow.targeted_repair`.

Evaluation saves versions without activation. Explicit `--promote` also requires quality, regression, budget and **natural-test improvement** gates. `TEAM_WORKFLOW_VERSION=active` reads the selected version, falling back to baseline when none exists; use `baseline` to roll back. Submitted tasks pin the entire manifest for retries. Existing Temporal code-version compatibility checks still apply.

The small historical Apple corpus includes a financial snapshot, verbatim 10-K excerpts with file hashes and page/offset provenance ([provenance](benchmarks/fixtures/apple-fy2024/provenance.json)), and labelled synthetic synthesis omissions. A separate evaluator checks source support, causal direction and attribution; runtime self-approval is insufficient. Evaluation calls are metered separately and count toward the total budget. The optimizer sees only development questions, aggregate metrics and generic failure-stage counts (such as execution, coverage and source support), excluding missing topic identifiers, detailed audits and expected answers. The actual Harness, Skills, collaboration, acceptance and repair execute; routing, source retrieval and calculations use fixed evidence adapters. It does not benchmark retrieval ranking, fresh data or Docker isolation. Scripted model tests demonstrate integration, not live-model gains or cross-company generality. This is constrained workflow optimization; recursive improvement of the optimizer itself remains unproven.

</details>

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
| Server and browser | `SERVER_HOST`, `SERVER_PORT`, `CORS_ALLOW_ORIGINS` |
| Models and retrieval | `LLM_*`, `EMBEDDING_*`, `CHUNK_SIZE`, `RAG_*`, `HYBRID_*` |
| Agent and memory | `HARNESS_*`, `REACT_MAX_ROUNDS`, `TOKEN_*`, `SHORT_TERM_*`, `MEMORY_*` |
| Finance and storage | `EDGAR_*`, `SEC_*`, `ALPHAVANTAGE_*`, `FINANCE_*`, `CHAT_DB_PATH`, `PDF_EXPORTS_DIR` |
| Prompts | `REACT_SYSTEM_PROMPT`, `RAG_SYSTEM_PROMPT`, `PLANNER_SYSTEM_PROMPT`, and others |

Lists accept JSON arrays or comma-separated values. Quoted prompts can span lines; preserve output tags and template placeholders. Leave `API_BASE_URL` empty for same-origin requests. The browser receives only the public API address and default RAG toggle. `.env` stays out of Git.

</details>

<a id="en-public-https"></a>
## Public HTTPS

### Free demo: ngrok + project accounts

Use the fixed dev domain assigned to a free ngrok account; no domain purchase is needed. On macOS, install `brew install ngrok redis`, retrieve your existing Authtoken from the [ngrok dashboard](https://dashboard.ngrok.com/get-started/your-authtoken), and store these settings only in your local `.env`:

```dotenv
PUBLIC_ACCESS_MODE=ngrok
PUBLIC_ORIGIN=https://your-assigned-name.ngrok-free.dev
NGROK_AUTHTOKEN=your-ngrok-authtoken
NGROK_ORIGIN_SECRET=replace-with-a-random-secret-of-at-least-32-characters
AUTH_MODE=password
AUTH_REDIS_MANAGED=true
AUTH_REDIS_URL=redis://127.0.0.1:6381/0
AUTH_SESSION_TTL_SECONDS=1800
SERVER_HOST=127.0.0.1
SERVER_PORT=8000
SERVER_RELOAD=false
API_BASE_URL=
```

Generate `NGROK_ORIGIN_SECRET` with `python -c 'import secrets; print(secrets.token_urlsafe(48))'` and save the result in `.env`. Create an account with a hidden terminal password prompt, then use the startup commands below:

```bash
python -m scripts.manage_users create yang
# Reset a forgotten password on the server; existing sessions become invalid
python -m scripts.manage_users reset-password yang
```

Login requires a username, password and image CAPTCHA. By default, codes contain six characters, are case-insensitive, expire after two minutes and can be submitted only once. Refreshing invalidates the previous challenge. Challenge issuance has separate IP and global rate limits; existing login throttling remains active. This adds friction to automated attacks. See `AUTH_CAPTCHA_*` in `.env.example` for configuration.

Accounts live in SQLite with Argon2id password hashes. A `Secure`, `HttpOnly` cookie carries a random session credential; Redis stores only its SHA-256 digest. Sessions expire 30 minutes after login by default, without sliding renewal. A new login invalidates the old device on its next request; admitted research tasks can finish. Logout revokes the current session. Login throttling, same-origin checks and CSRF validation run before Agent work.

The launcher supervises a dedicated loopback Redis (port 6381 by default, persistence disabled), the backend and the tunnel. Stopping the services or restarting Redis requires sign-in again; accounts and chats remain. ngrok forwards HTTPS, while the loopback backend verifies a private tunnel header. Accounts are administered locally; public signup and email recovery are not included. Settings live in `.env`; the account database, `.env` and `.secrets/` stay out of Git.

For Google sign-in, use `AUTH_MODE=edge` and set `NGROK_ALLOWED_EMAILS`. Native and Google identities are not linked automatically. To migrate existing data, an administrator can explicitly pass the verified original `--user-id` when creating the account.

Native login does not use ngrok OAuth; free traffic and request limits still apply. First-time visitors may see an ngrok **Visit** prompt. Check [ngrok’s current limits](https://ngrok.com/docs/pricing-limits/free-plan-limits/). The site is unavailable while this computer sleeps, loses connectivity or stops the processes. Model API charges remain separate.

<details>
<summary><strong>Alternative: Cloudflare + your own domain</strong></summary>


Use a Cloudflare account with an active domain and `cloudflared` 2025.4.0 or later. On macOS, run `brew install cloudflared`. Use a named Tunnel for the app’s SSE progress stream. [Cloudflare Quick Tunnel limitations](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

1. In Cloudflare Zero Trust, create a self-hosted Access application for the entire public hostname, such as `search.example.com`. Enable email one-time PIN or another configured identity provider. Add an Allow policy for the intended email addresses, then record the team domain and the application’s Audience (AUD). [Access application setup](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)
2. Create a remotely managed named Tunnel and route the same hostname to `http://127.0.0.1:8000`. Preserve the incoming `Host`. In a local editor, save the Tunnel token in a dedicated file outside the repository and apply `chmod 600`. [Create a Tunnel](https://developers.cloudflare.com/tunnel/get-started/)
3. Add these settings to the local `.env` and replace the example domain, AUD and file path. If you change `SERVER_PORT`, update the Tunnel service address to match.

```dotenv
PUBLIC_ACCESS_MODE=cloudflare
AUTH_MODE=edge
PUBLIC_ORIGIN=https://search.example.com
CLOUDFLARE_ACCESS_ISSUER=https://your-team.cloudflareaccess.com
CLOUDFLARE_ACCESS_AUDIENCE=your-application-aud
CLOUDFLARE_TUNNEL_TOKEN_FILE=/absolute/path/to/tunnel-token
SERVER_HOST=127.0.0.1
SERVER_PORT=8000
SERVER_RELOAD=false
API_BASE_URL=
```

</details>

```bash
python -m scripts.serve_public --check
python -m scripts.serve_public
```

Open `PUBLIC_ORIGIN` to sign in after the Tunnel connects. The launcher waits for the loopback backend to return HTTP 401 to an unauthenticated request before starting the Tunnel. Ctrl+C stops every process managed by the launcher. Public mode isolates sessions, uploads and exports by identity and applies request limits and a per-user Markdown upload storage limit. `MEMORY_AUTO_LEARNING_ENABLED` controls background automatic learning in both local and authenticated public modes, together with each user's category policies. Research archives and source snapshots still save. Consolidation uses a separate background budget, and users can inspect and edit the resulting long-term memories in the memory panel.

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
| `rag` | Find risks, business changes and explanations in ingested filings and news |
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
    "mode": "auto"
  }'
```

The agent calls `analyze_financials`, which runs `get_financials` and `calculate_metrics` in code using one snapshot. Displaying three years of growth automatically fetches a fourth year as the baseline; insufficient history is reported explicitly. The tool renders financial values and fiscal dates directly, and PDF exports reuse the same result.

The workflow instructions live in [`skills/sec-annual-financial-analysis.md`](skills/sec-annual-financial-analysis.md). Automatic mode reads intent candidates from the `INTENT_SKILL_FILES` allowlist. Single-Skill execution and each team member load only the Skills they actually use; explicit ReAct mode uses `REACT_SKILL_FILES`. SEC responses are cached for one hour; calculation snapshots stay in local `data/financial_cache/`, excluded from Git.

The [financial research skill catalog](skills/README.md) covers 10 workflows, their open-source references, acceptance cases, and current tool limitations. Automatic mode covers these ten registered workflows. Missing evidence and unsupported capabilities remain explicit gaps; this does not imply complete research coverage.

Set `TYPESAFE_API_KEY` only in local `.env`; missing credentials produce a configuration error. Explicitly setting `INTENT_ROUTER_ENABLED=false` bypasses Jev and uses general QA with `source=disabled`. Defaults live in `.env.example`; credentials stay out of Git.

Run Jev-only routing evaluation with `python -m scripts.evaluate_intents`. It records the selected route and candidate probabilities without financial tool execution or LLM reclassification.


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

After ingesting financial sources, call the automatic research API:

```bash
curl http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "Summarize AAPL risk factors from the knowledge base and create a PDF brief with source references.",
    "session_id": "research-aapl",
    "mode": "auto"
  }'
```

The response's `artifacts` field contains the server-side path of the generated file.

</details>
