---
name: financial-disclosure-analysis
description: Use for qualitative interpretation of financial-statement notes, accounting policies, one-time items, tax disclosures or financial-performance discussion in MD&A. Documents handles ordinary interpretation; risk may assess explicitly requested uncertainty or misinterpretation of that financial/accounting subject. Business, supply-chain, competitive and regulatory risk uses company-risk-review even when sourced from filings or Risk Factors.
---

# 财务披露解读

依据用户指定公司和期间的已入库财务披露，解释已披露事项如何影响理解。结果由直接披露事实、有限解释和未解决问题组成；每项实质判断标注来源。这是团队内部能力，不增加公共意图路由。

## 适用范围

- 财务报表附注、会计政策、收入确认、减值、税项、一次性事项和管理层讨论中财务表现的定性解释。
- 一般附注解读由文档成员负责。风险成员仅在完整当前目标明确要求评估上述财务或会计事项的解释风险、不确定性或盈利解读误判时使用本能力；角色名称、凭空增加的风险目标或否定性限制不能授权。财务数字、业务介绍、附注误判风险三个独立目标分别交财务、文档和风险成员，保持原目标边界。
- 业务、经营、供应链、竞争和监管风险使用 company-risk-review，即使依据年报、风险因素（Risk Factors）或管理层讨论（MD&A）。能力由请求的主题和输出决定；材料属于披露文件或某个章节，不能把一般业务风险变成财务附注解读。
- 附注对经常性盈利判断的影响属于可支持的解释，不因它提到利润或税费就标为 unsupported_requests。
- 经营产品、客户与收费模式使用 company-business-overview；年度数字查取和工具支持的计算由财务成员执行；两份指定报告的逐项变化使用 filing-change-comparison。
- 不计算调整后利润、EPS、未支持比率，不估值、不预测、不声称完整审计、全文覆盖或已证明因果。

## 参数与取证

1. 保留完整任务中的公司、期间、披露截止日、关注点与否定性限制。相对期间照录，不推断未获授权的绝对财年；不得以财年结束日代替披露截止日。
2. 本能力为定性研究：fact_metrics=[]、metrics=[]、supported_financial_requested=false。explanation_requested=true；focus 写入完整具体解释目标。仅把真正无法完成的输出写入 unsupported_requests，资料尚未检索到属于证据缺口。
3. 将公司、期间和 focus 用于一次有界 rag 检索。只采用处理状态 complete 且原文通过公司、期间、来源、适用披露日期筛查的证据。检索禁止时直接报告未取证。
4. 已取得的财务工具表由财务成员保留。本能力不重复取数；文档中原样披露的金额可作为有来源的原文事实，不能伪称由财务工具重算，也不能自行加减生成调整后指标。

## 结果约定

每个解释写清：原文披露了什么、这对用户判断有什么有限影响、证据不支持哪些进一步结论。明确区分原文事实与解释；一个一次性事项影响报告利润，不能单独证明主营业务已经改善或恶化。没有直接证据就保留未知，不补写会计或税务结论。

例如“依据所得税附注解释一次性税费对经常性盈利判断的影响”，应引用原文对事项性质与报告利润影响的披露，解释为何仅凭该期净利润不足以判断持续经营表现；不计算剔除税费后的利润。

缺公司、期间或截止信息需要澄清时停止；原文缺失或范围不匹配时报告证据缺口。证据处理完成只说明返回文本已处理，不等于所有相关披露都已检索到。
