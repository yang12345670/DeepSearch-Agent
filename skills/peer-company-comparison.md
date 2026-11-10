---
name: peer-company-comparison
description: Use for explicit comparisons of two or more companies on historical financial data, including revenue, earnings, growth, cash flow or margins. This multi-company intent takes precedence over single-company cash-flow or annual queries. 适用于多公司财务对比，即使公司跨行业也先按比较意图路由，执行时保留可比性限制、不做优劣排名；单公司跨年查询交给对应单公司流程。
---

# 同业公司比较

用同口径、可追溯的年度数据帮助用户比较指定公司，先检查可比性，再展示差异。
当前版本提供分公司财务结果和可选业务证据；不声称已实现统一对比表、行业排名或估值模型。

## 适用范围与路由边界

- 触发：比较 AAPL 与 MSFT 的年度营收、利润、增长或现金流率；已明确的同业名单。
- 只比较一家公司的多个年度：使用 `sec-annual-financial-analysis` 的规则，不需要本流程。
- 问“为什么增长不同”：本流程负责财务基线，文字解释遵循 `earnings-change-explanation` 的证据规则。
- 问谁更便宜、目标价、PE、EV/EBITDA、实时市值：当前工具缺少行情和估值字段，不能完成。
- 不自动把用户指定的公司认定为同业；跨行业、银行与非金融企业、集团与单一业务公司必须保留差异。
- 未提供比较对象而要求“找同行”时，先取得明确名单；不凭模型记忆生成权威同行集合。

## 输入约定

| 输入 | 处理方式 |
| --- | --- |
| 公司名单 | 至少两家，解析为明确 ticker；同名、母子公司或多种上市主体有歧义时澄清 |
| 展示年数 | `years` 为每家公司最近完整财年数，1–10；未指定采用工具默认值 |
| 比较维度 | 只选择用户需要的金额和四种已实现比率，避免无关指标堆叠 |
| 披露截止日 | 用户明确指定才传 `as_of`；各公司使用同一截止日，不拿它代替财年筛选 |
| 比较问题 | 区分规模、增长、利润率和业务结构；不能以营收规模替代经营效率 |

“最近三年”指每家公司各自的最近三个已披露完整财年，不保证日期重合。
当前不能精确指定一组历史财年；不要调早 `as_of` 伪装成历史期间选择。
较长名单按执行预算分批；不要因一家公司失败而重复抓取已经成功的其他公司。

## 实际可调用的工具

- `analyze_financials(ticker, years, fact_metrics, metrics, as_of?)`：每家公司独立调用一次。
- `search_knowledge_base(query)`：仅用于已入库的业务模式、收入结构或差异解释；没有实时网络搜索能力。
- `generate_pdf`：仅用户明确要求导出时使用，成功取数后只传标题和可选文件名。

可用原始字段：`revenue`、`net_income`、`assets`、`equity`、`cash`、`operating_cash_flow`。
可用计算指标：`revenue_growth_yoy`、`net_income_growth_yoy`、`net_margin`、`operating_cash_flow_margin`。
不用未暴露的 `get_financials`、`calculate_metrics`，也不把其他 skill 文件名当成工具。
只查金额时 `metrics=[]`；两个指标数组不可同时为空。

## 执行步骤

1. 明确公司名单和比较问题。主体或必要期间有歧义才澄清，不为常规排版反复询问。
2. 统一请求参数：每家公司相同的 `years`、指标集合及用户指定的 `as_of`。
3. 分公司调用 `analyze_financials`。同比所需前一基期由流程补取，不自行把 `years` 加一。
4. 阅读各结果的实际财年起止日期、披露截止日、单位、缺失原因及来源。
5. 财年结束日不同，保留各自日期；不得按表格列序号强行称为“同一自然年”。
6. 当某家公司缺少指标、历史长度不足、币种或会计范围不支持时，保留部分结果并标出限制。
7. 若用户还要求业务解释，再按公司和期间检索文字证据；查询词中的公司和日期不是数据库过滤器。
8. 检索返回内容需对应正确主体、期间和来源；不相关或无可靠引用时，不据此解释差异。
9. 保留每家公司的确定性 `answer` 和来源；PDF 由执行器组合各自 `sections`，不手工重抄数值。

未指定截止日的各次调用使用工具默认日期；若返回日期不同，明确不可作为同一披露时点比较。
“未检索到差异原因”不等于“两家公司没有业务差异”。

## 输出与覆盖契约

| 情况 | 当前允许交付 |
| --- | --- |
| 两家公司取数成功 | 两份具名、带真实财年日期的财务表和来源 |
| 一家公司部分缺数 | 已取得结果、缺失状态和对应原因；不删除失败公司掩盖覆盖率 |
| 有匹配的业务资料 | 独立的资料分析及引用，不声称经过财务计算器校验 |
| 缺少估值或季度数据 | 明确该项尚不支持，保留能够完成的年度部分 |

显式 ReAct 的最终回答组合器保留财务工具原文和检索回答，外层模型另写的综合表或排序不会自动保留。
因此不能把“已调用两家公司”宣传成“已生成统一对比分析”；统一期间对齐、统计和排名需要新增代码支持。
不人工计算均值、分位数、CAGR、利润率差值或估值倍数；不把缺失/不可计算当作零。
不同显示单位不能直接比较表内数字，必须结合指标名中的 USD、万美元或亿美元。
只说明已获取数据的覆盖范围，不据几项年度指标给出买卖结论或“最佳公司”。

## 验收示例

### 正常：明确两家公司和三个财年

用户：“比较苹果和微软最近三个完整财年的营收、营收同比和净利率。”

对 `AAPL` 和 `MSFT` 分别调用：

```json
{
  "ticker": "AAPL",
  "years": 3,
  "fact_metrics": ["revenue"],
  "metrics": ["revenue_growth_yoy", "net_margin"]
}
```

第二次只替换 ticker。通过条件：两家公司均有独立来源；同比基期不展示为第四年；不改写财年日期。
若财年截止日不同，不能合并成未经说明的“2025 年对比”。

### 边界：不完整数据与行业差异

用户：“比较 JPM 和 AAPL 最近三年的经营现金流率，看看谁经营更好。”

通过条件：请求的支持指标可以取数，但保留银行与非金融企业的业务和现金流可比性限制。
缺失营收概念或比率不可计算时如实返回；不把单项现金流率直接变成经营质量排名。

### 近似但不触发：单公司年度查询

用户：“苹果最近三年营收和去年比怎么样？”

通过条件：转用年度分析规则，仅调用 AAPL；不擅自添加 MSFT，也不做同行表。
如果改问“两家今天谁的 PE 更低”，明确实时估值能力未接入，不套用年度净利率回答。

## 开源借鉴与本项目改动

- [Anthropic comps-analysis，固定版本](https://github.com/anthropics/financial-services/blob/60565064557ca77b12f62aa7877f365d111c129d/plugins/vertical-plugins/financial-analysis/skills/comps-analysis/SKILL.md)，Apache-2.0。
- [FinRobot `get_competitors_analysis`，固定版本](https://github.com/AI4Finance-Foundation/FinRobot/blob/63e1884a42ea7b729551a5424b4bd6a65af636e0/finrobot_autogen/finrobot/functional/analyzer.py)，Apache-2.0。

借鉴：先定义比较对象和指标，再检查期间、来源、可比性与缺失数据。
改写：Excel/机构数据源/FMP 改为现有 SEC 流程和 Markdown；去掉未支持的行情、估值与统计。
没有沿用上游固定年份映射、把计算错误置零、固定估值阈值及“利润率必然依次递减”的规则。
本文件为中文场景改编，不包含上游示例数据；许可与归属见 [第三方说明](THIRD_PARTY_NOTICES.txt)。
