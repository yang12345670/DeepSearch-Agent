"""Conservative grounding for optional plans; this does not classify user intent."""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import Field, ValidationError

from app.agent.skill_workflows import _pdf_requested, _cutoff_dates, _requested_year_count
from app.contracts.team import Assignment, TeamPlan


class PlanScopeError(ValueError):
    """An optional proposal cannot demonstrate authority for a requested task."""


class PlanCapabilityError(PlanScopeError):
    """A grounded task does not fit the chosen capability's supported output."""

    def __init__(self, skill_id, *, unsupported=False):
        super().__init__('Requested goal does not support this capability')
        self.skill_id = skill_id
        self.code = 'unsupported_task' if unsupported else 'capability_mismatch'


class GroundedAssignment(Assignment):
    request_quote: str = Field(min_length=2, max_length=1000, description=(
        'An exact, short, substantive substring of the CURRENT user query requesting this task. '
        'Quote the requested metric or topic, never just company, date, role or generic research wording. '
        'Each member needs the COMPLETE goal from a distinct clause or list item, not two words '
        'inside one goal. Shared company/period and request verbs may be omitted. Do not quote history.'))


class GroundedTeamPlan(TeamPlan):
    tasks: list[GroundedAssignment] = Field(max_length=3)
    scope_quotes: list[str] = Field(default_factory=list, max_length=8, description=(
        'Exact current-query company/ticker and fiscal-period strings shared by every task, for example '
        '["Apple Inc.（AAPL）", "最近一个完整财年"]. Only identities/periods, never other tasks or metrics. '
        'Omit disclosure-cutoff dates and phrases from scope_quotes, including 截至...已披露 or as of...; '
        'the executor supplies current_disclosure_cutoffs separately. Use [] for single.'))


class TeamDecomposition(GroundedTeamPlan):
    """New requests already chose team mode; this model only assigns work.

    GroundedTeamPlan remains readable for historical plans and scope validation.
    """

    strategy: Literal['team']
    response_mode: Literal['default'] = 'default'


# These are capability-boundary checks after planning, not routing gates. All
# team routes reach decomposition. Unknown wording fails closed rather than
# authorizing a model-invented topic or broad Skill defaults.
_CAPABILITY_CUES = {
    'sec-annual-financial-analysis': r'营收|营业收入|净利润|净利率|资产|权益|现金|财务|利润|收入|'
        r'\brevenue\b|\bincome\b|\bprofit\w*\b|\bmargin\w*\b|\bassets?\b|\bequity\b|\bcash\b|\bfinancial\w*\b',
    'peer-company-comparison': r'对比|比较|同业|同行|\bcompar\w*\b|\bpeers?\b|\bversus\b|\bvs\b',
    'cash-flow-quality': r'现金流|利润含金量|盈利质量|\bcash[ -]?flows?\b|\bearnings\s+quality\b',
    'earnings-change-explanation': r'归因|原因|变动|变化|为什么|盈利|业绩|税费|税项|所得税|'
        r'\bearnings\b|\bprofit\w*\b|\bchanges?\b|\bdrivers?\b|\bexplain\w*\b|\btax\w*\b',
    'debt-liquidity-review': r'债务|偿债|流动性|到期|\bdebt\b|\bliquidity\b|\bsolvency\b|\bmaturit\w*\b',
    'company-business-overview': r'业务|商业模式|产品|服务|客户|经营模式|市场|销售渠道|'
        r'\bbusiness\b|\boperations?\b|\bproducts?\b|\bservices?\b|\bcustomers?\b|\bmarkets?\b|'
        r'\brevenue\s+model\b',
    'financial-disclosure-analysis': r'附注|脚注|会计政策|财务披露|管理层讨论|经营讨论|税费|税项|所得税|减值|一次性|'
        r'\bfinancial\s+(?:statements?|disclosures?|notes?)\b|\baccounting\b|\bfootnotes?\b|'
        # An English section name alone identifies a source, not a financial
        # subject. Require both in the same affirmative goal fragment.
        r'(?=.*\b(?:MD&A|management.{0,8}discussion)\b)(?=.*\b(?:financial[ -]+(?:performance|results?)|'
        r'earnings|profits?|revenues?|margins?|cash[ -]?flows?|currency|exchange[ -]+rates?)\b)|'
        r'\btax\w*\b|\bimpairment\b|\bone.time\b',
    'company-risk-review': r'风险|供应链|监管|诉讼|不确定性|\brisks?\b|\bsupply\b|\bregulat\w*\b|'
        r'\blitigation\b|\buncertaint\w*\b|\bexposures?\b',
    'filing-change-comparison': r'披露.*(?:对照|比较|变化)|(?:版本|年报|季报|报告).*(?:对照|比较|差异|变化)|'
        r'\b(?:filings?|reports?|versions?|disclosures?)\b.*\b(?:compar\w*|changes?|differences?)\b|'
        r'\bcompar\w*\b.*\b(?:filings?|reports?|versions?|disclosures?)\b',
    'company-event-timeline': r'事件|时间线|时间轴|历程|\bevents?\b|\btimeline\b|\bchronolog\w*\b',
    'company-research-brief': r'研究简报|综合研究|公司研究|\bresearch\s+brief\b|\bcompany\s+research\b',
}
_NEGATED = re.compile(r"不要|不需要|无需|不得|不涉及|排除|\bexclude\b|\bwithout\b|\bdo\s+not\b|\bdon't\b|\bno\b", re.I)
_COMPANY_ONLY = re.compile(r'[\w .,&()（）-]+\s+(?:Inc\.?|Corp\.?|Corporation|Ltd\.?|plc)', re.I)
_COMPANY_SPAN = re.compile(r'\b[A-Z][A-Za-z0-9&.-]*(?:\s+[A-Z][A-Za-z0-9&.-]*)*\s+'
                           r'(?:Inc\.?|Corp\.?|Corporation|Ltd\.?|plc)\b')
_CLAUSE_BREAK = re.compile(r'[。！？!?；;\n：:]|\.(?=\s|$)|\btogether\s+with\b|'
                           r'\band\s+(?=review|analyze|explain|inspect|assess|compare|summarize|generate|export)\b', re.I)
_DISCLOSURE_UNSUPPORTED_OUTPUT = re.compile(
    r'预测|估值|目标价|计算|测算|推算|\b(?:forecast|predict|calculate|compute|estimate|value|project|valuation)\w*\b|'
    r'\b(?:price\s+target|target\s+price)\b', re.I)
_DISCLOSURE_ACTION = (
    r'解释|讨论|解读|说明|分析|评估|概述|审阅|检索|查询|预测|估值|计算|测算|推算|'
    r'\b(?:explain|interpret|discuss|analy[sz]e|review|summari[sz]e|read|inspect|assess|find|'
    r'forecast|predict|calculate|compute|estimate|value|project)\w*\b')
_GOAL_JOIN = re.compile(r'[,，]|但(?:是)?|并且|然后|同时|'
    r'(?:并|以及|和|再)(?=' + _DISCLOSURE_ACTION + r')|\b(?:but|then)\b|'
    r'\band\s+(?=' + _DISCLOSURE_ACTION + r')', re.I)
_NEGATIVE_GOAL = re.compile(r'^\s*(?:不(?!仅|但)|并非|而非|without\b|not\b|rather\s+than\b)', re.I)
_DISCLOSURE_RISK_GOAL = re.compile(
    r'风险|误判|误读|不确定性|\brisks?\b|\buncertaint\w*\b|\bmis(?:interpret|read|judg)\w*\b', re.I)
_RISK_ROLE_LABEL = re.compile(
    r'风险(?:成员|分析师|研究员|专员|专家|团队|小组|组|角色)|'
    r'\brisk[\s_-]+(?:analysts?|specialists?|members?|agents?|researchers?|reviewers?|roles?|team)\b|'
    r'\brisk\b(?=\s+(?:(?:to|should|please)\s+)*(?:解释|说明|解读|审阅|概述|'
    r'(?:explain|interpret|discuss|review|summari[sz]e|read|inspect)\b))|'
    r'(?:请|让|交给|\b(?:have|ask|let)\s+(?:the\s+)?)\s*(?:risk\b|风险)'
    r'(?=\s*(?:to\s+)?(?:' + _DISCLOSURE_ACTION + r'))', re.I)


def _capability_goals(quote):
    # Negation ends with its own joined clause. A later affirmative action must
    # still be checked; the untouched full quote remains the member objective.
    return [part.strip() for part in _GOAL_JOIN.split(quote)
            if part.strip() and not _NEGATIVE_GOAL.search(part)]


def _unsupported_disclosure_output(goal):
    # Check the requested action, not words inside its object. "Explain a
    # disclosed forecast/calculation" requests interpretation, not a new value.
    action = re.search(_DISCLOSURE_ACTION, goal, re.I)
    return bool(_DISCLOSURE_UNSUPPORTED_OUTPUT.search(action.group() if action else goal))


def validate_role_capability(role, skill_id, objective):
    """An internal shared Skill retains its narrower assigned-role boundary."""
    # Naming the requested assignee does not request that assignee's subject.
    # Only remove role labels for this check; preserve the original objective.
    goal_text = _RISK_ROLE_LABEL.sub(' ', objective)
    if (role == 'risk' and skill_id == 'financial-disclosure-analysis'
            and not any(_DISCLOSURE_RISK_GOAL.search(goal) for goal in _capability_goals(goal_text))):
        raise PlanCapabilityError(skill_id)


def _clauses(query):
    start = 0
    spans = []
    for match in _CLAUSE_BREAK.finditer(query):
        if match.group() == '.' and re.search(r'\b(?:Inc|Corp|Ltd|Co|plc)$', query[:match.start()], re.I):
            continue
        spans.append((start, match.start()))
        start = match.end()
    spans.append((start, len(query)))
    return spans


def _goal_text(text, scope_quotes):
    for quote in sorted(scope_quotes, key=len, reverse=True):
        text = text.replace(quote, ' ')
    text = re.sub(r'^\s*(?:[-*•]|[一二三四五六七八九十\d]+[、.)）])\s*', '', text)
    text = text.strip(' \t，,。.?？!！')
    leading = r'^(?:请|分别|研究|分析|说明|介绍|查看|查询|并且|以及|及|的|what\s+(?:is|are)\s+|how\s+much\s+|'
    leading += r'(?:please|explain|analyze|review|inspect|assess|summarize|show|find|give|compare|its|their|the|and)\s+)'
    while True:
        reduced = re.sub(leading, '', text, flags=re.I).lstrip()
        if reduced == text:
            break
        text = reduced
    text = re.sub(r'(?:是多少|有哪些|如何)$', '', text)
    return re.sub(r'\s+', ' ', text).strip().casefold()


def _shared_scope(quotes, query):
    result = []
    for quote in quotes:
        if not quote or len(quote) > 200 or quote != quote.strip() or quote not in query:
            raise PlanScopeError('Shared scope must quote current user context')
        if not any(quote in query[start:end] and not _NEGATED.search(query[start:end])
                   for start, end in _clauses(query)):
            raise PlanScopeError('Excluded context cannot authorize shared scope')
        entity = bool(re.fullmatch(r'(?:[A-Z][A-Za-z0-9.&-]*(?:\s+[A-Z][A-Za-z0-9.&-]*)*'
                                  r'(?:\s*[（(][A-Z][A-Z0-9.-]*[）)])?|[\u3400-\u9fff]{2,30}(?:公司|集团))', quote))
        period = bool(re.fullmatch(r'(?:(?:最近|过去|近)[一二两三四五六七八九十\d]+(?:个)?(?:完整)?财?年|'
                                  r'(?:FY\s*)?20\d{2}(?:财年|年)?|(?:the\s+)?(?:most\s+)?recent\s+'
                                  r'(?:one\s+)?(?:complete\s+)?(?:fiscal\s+)?year|'
                                  r'(?:last|past)\s+(?:\d+|one|two|three)\s+(?:complete\s+)?(?:fiscal\s+)?years?)', quote, re.I))
        cutoff = quote in _cutoff_dates(query)
        if not (entity or period or cutoff) or _NEGATED.search(quote):
            raise PlanScopeError('Shared context must contain only company or period scope')
        if quote not in result:
            result.append(quote)
    return result


def grounded_team_plan(raw, request, context) -> TeamPlan:
    try:
        if isinstance(raw, dict) and raw.get('strategy') == 'single':
            # A single decision grants no members. Discard harmless stray task
            # suggestions before validation, rather than asking a correction
            # call that could broaden a correct single decision into a team.
            # Every other field remains subject to the strict public schema.
            proposal = GroundedTeamPlan.model_validate({**raw, 'tasks': []})
        else:
            proposal = GroundedTeamPlan.model_validate(raw)
    except ValidationError as exc:
        if any('request_quote' in error['loc'] for error in exc.errors(include_input=False)):
            raise PlanScopeError('Each specialist requires a current requested goal') from None
        raise
    if proposal.inherit_scope and (context.scope_expired or not context.previous_scope):
        raise PlanScopeError('No active scope is available')
    if proposal.strategy == 'single':
        return TeamPlan(strategy='single', reason=proposal.reason,
                        inherit_scope=proposal.inherit_scope, tasks=[], response_mode=proposal.response_mode)
    # Negation can govern a following colon/list. This bounded guard does not
    # infer its grammatical reach; retain baseline for any excluded-topic query.
    if _NEGATED.search(request.query):
        raise PlanScopeError('Negated requests retain baseline execution')
    occupied = set()
    assignments = []
    scope_quotes = _shared_scope(proposal.scope_quotes, request.query)
    first_goal = min((request.query.find(task.request_quote) for task in proposal.tasks
                      if task.request_quote in request.query), default=0)
    # Shared context must precede the first requested goal. A company introduced
    # inside a later goal belongs to that goal, not automatically to every role.
    if any(quote not in request.query[:first_goal] for quote in scope_quotes):
        raise PlanScopeError('Per-goal context cannot become shared scope')
    clauses = _clauses(request.query)
    companies = [(match.start(), match.end()) for match in _COMPANY_SPAN.finditer(request.query)]
    shared_scope = '；'.join(scope_quotes)
    if not scope_quotes and not proposal.inherit_scope:
        raise PlanScopeError('Team assignments require shared company and period scope')
    if proposal.inherit_scope:
        parameters = context.previous_scope.get('parameters') or {}
        shared = {key: parameters[key] for key in (
            'companies', 'years', 'period', 'fiscal_years', 'document_periods', 'as_of', 'as_of_explicit'
        ) if key in parameters}
        shared_scope += '\n已验证的共享主体和期间：' + json.dumps(shared, ensure_ascii=False)
    requested_count = _requested_year_count(request.query)
    if requested_count is not None and _requested_year_count(shared_scope) != requested_count:
        raise PlanScopeError('The explicit annual count must remain shared scope')
    for task in proposal.tasks:
        quote = task.request_quote
        if (quote != quote.strip() or not _goal_text(quote, scope_quotes)
                or _COMPANY_ONLY.fullmatch(quote) or _pdf_requested(quote)
                or quote not in request.query):
            raise PlanScopeError('Requested goal does not support this capability')
        capability_goals = _capability_goals(quote)
        validate_role_capability(task.agent, task.skill_id, quote)
        if (task.skill_id == 'financial-disclosure-analysis'
                and any(_unsupported_disclosure_output(goal) for goal in capability_goals)):
            raise PlanCapabilityError(task.skill_id, unsupported=True)
        # The requested disclosure subject takes priority over incidental
        # references to business performance inside that explanatory task.
        if (task.skill_id == 'company-business-overview' and any(
                re.search(_CAPABILITY_CUES['financial-disclosure-analysis'], goal, re.I)
                for goal in capability_goals)):
            raise PlanCapabilityError(task.skill_id)
        cues = _CAPABILITY_CUES.get(task.skill_id)
        if not cues or not any(re.search(cues, goal, re.I) for goal in capability_goals):
            raise PlanCapabilityError(task.skill_id)
        accepted = None
        for occurrence in re.finditer(re.escape(quote), request.query):
            start, end = occurrence.span()
            if any(start < company_end and end > company_start for company_start, company_end in companies):
                continue
            for index, (clause_start, clause_end) in enumerate(clauses):
                clause = request.query[clause_start:clause_end]
                if (clause_start <= start and end <= clause_end and index not in occupied
                        and not _NEGATED.search(clause)
                        and _goal_text(clause, scope_quotes) == _goal_text(quote, scope_quotes)):
                    accepted = index
                    break
        if accepted is None:
            raise PlanScopeError('Each role requires its own complete affirmative goal clause')
        occupied.add(accepted)
        # Only verified shared entities/periods and this complete goal reach the
        # member's parameter extractor. Other members' tasks are never context.
        objective = (shared_scope + '；' if shared_scope else '') + quote
        requested_years = _requested_year_count(shared_scope)
        if requested_years is not None:
            objective += f'（年度数量：{requested_years}）'
        if len(objective) > 1950:
            raise PlanScopeError('Requested goal exceeds the bounded task context')
        assignments.append(Assignment(agent=task.agent, skill_id=task.skill_id, objective=objective))
    return TeamPlan(strategy='team', reason=proposal.reason,
                    inherit_scope=proposal.inherit_scope, tasks=assignments)
