"""Recognize intent, select an execution plan, then run the selected workflow."""
from __future__ import annotations

from dataclasses import asdict

from app.agent.response_parser import parse_llm_response
from app.agent.react_executor import _pdf_requested
from app.agent.execution_policy import attach_execution, baseline_execution, plan_general_response
from app.config import settings
from app.contracts import AgentResult, RunContext, RunRequest, ModelProviderError


class AgentDispatcher:
    def __init__(self, *, model, router_factory, workflows, orchestrator_factory, react_factory, config=settings):
        self.model, self.router_factory, self.workflows = model, router_factory, workflows
        self.orchestrator_factory, self.react_factory = orchestrator_factory, react_factory
        self.execution_plan = None
        self.config = config

    @staticmethod
    def _task_history(context: RunContext) -> list[dict]:
        if context.task_history is not None:
            return context.task_history
        return [] if context.scope_expired else context.history

    def route(self, request: RunRequest, context: RunContext):
        self.execution_plan = None
        self._workflow_result = None
        if request.mode == "auto":
            return self.router_factory().route(request.query, history=self._task_history(context))
        return None

    def plan_execution(self, request: RunRequest, context: RunContext, decision=None):
        if self.execution_plan is None:
            if request.mode == 'auto' and getattr(decision, 'route', None) == 'team':
                raise ModelProviderError('configuration')
            baseline = baseline_execution(request, decision, config=self.config)
            self.execution_plan = plan_general_response(request, context, baseline, self.model, self.config)
        return self.execution_plan

    def execute(self, request: RunRequest, context: RunContext, decision=None) -> AgentResult:
        # Compatibility for direct callers using the former route -> execute API.
        self.plan_execution(request, context, decision)
        result = self._execute(request, context, decision)
        if _pdf_requested(request.query):
            result.validation = {**result.validation, "requested_artifacts": ["pdf"]}
        return attach_execution(result, decision, self.execution_plan)

    def _execute(self, request: RunRequest, context: RunContext, decision=None) -> AgentResult:
        routing = decision.to_dict() if decision is not None else None
        strategy = self.execution_plan.strategy
        if strategy == 'archive':
            self.model.archive_lookup_requested = True
        if strategy == 'clarify':
            if self.execution_plan.reason_code == 'retrieval_not_allowed':
                question = self.config.retrieval_disabled_message
            elif self.execution_plan.reason_code == 'multiple_disclosure_cutoffs':
                question = '请明确本次协作研究使用哪一个披露截止日。'
            else:
                question = "请补充需要分析的公司、期间和具体任务。"
            return AgentResult(
                answer=question,
                mode=request.mode, routing=routing, workflow_status="clarify",
                validation={"kind": "clarify", "checks": []},
            )
        if strategy == 'single_skill':
            skill_id = self.execution_plan.skill_id
            scope = context.previous_scope or {}
            previous = scope.get("parameters") if scope.get("skill_id") == skill_id else None
            result = self.workflows.run(
                skill_id, request.query, history=self._task_history(context),
                use_rag=request.use_rag, previous_parameters=previous,
                user_profile=context.user_profile,
                memory_context=context.long_term_memory,
            )
            self._workflow_result = result
            return AgentResult(
                answer=result.answer, mode=request.mode, routing=routing,
                evidence_used=result.evidence_used, citations=result.citations,
                artifacts=result.artifacts, tool_calls=result.tool_calls,
                workflow_status=result.status, parameters=result.parameters,
                validation=getattr(result, "validation", {}),
            )
        if strategy == 'react':
            result = self.react_factory().run(request.query, history=context.history, use_rag=request.use_rag,
                                              memory_context=context.long_term_memory)
            return AgentResult(
                answer=result.answer, mode="react", debug_trace=result.debug_trace or None,
                artifacts=result.artifacts, validation=result.validation,
                citations=[{"id": i + 1, "source": item.get("source", "unknown"), "text": item.get("text", "")}
                           for i, item in enumerate(result.validation.get("evidence", []))],
                evidence_used=[item.get("text", "") for item in result.validation.get("evidence", [])],
                tool_calls=[{"name": call.name, "arguments": call.arguments, "error": call.error}
                            for call in result.tool_calls],
            )
        history = "\n\n".join(f"{message['role']}: {message['content']}" for message in context.history)
        if strategy in {'chat', 'archive'}:
            parts = ["## 对话历史\n" + history] if history else []
            if context.long_term_memory:
                parts.append('## 用户记忆与历史研究参考\n' + context.long_term_memory)
            parts.append("## 用户问题\n" + request.query.strip())
            raw = self.model.generate_with_context(
                system_prompt=settings.chat_only_system_prompt,
                user_message="\n\n".join(parts),
            ).strip()
            if "[FINAL_ANSWER]" in raw or "[DEBUG_TRACE_START]" in raw:
                _, answer, _ = parse_llm_response(raw)
            else:
                answer = raw
            return AgentResult(answer=answer, mode=request.mode, routing=routing,
                               validation={"kind": "chat", "requirements": [request.query], "checks": []})
        if strategy != 'rag':
            raise ValueError('Execution strategy requires the collaborative dispatcher')
        result = self.orchestrator_factory().run(
            request.query, long_term_context=context.long_term_memory, short_term_context=history,
        )
        return AgentResult(
            answer=result.answer, mode=request.mode, routing=routing,
            debug_trace=result.debug_trace or None, evidence_used=result.evidence_used,
            citations=[asdict(c) for c in result.citations], validation=result.validation,
        )

    def repair(self, request, context, decision, result, report):
        repaired = self._repair(request, context, decision, result, report)
        if repaired is not None and _pdf_requested(request.query):
            repaired.validation = {**repaired.validation, "requested_artifacts": ["pdf"]}
        if repaired is not None:
            attach_execution(repaired, decision, self.execution_plan)
        return repaired

    def _repair(self, request, context, decision, result, report):
        """Repair selected known stages only; never repeat routing or completed tools."""
        gaps = [gap for gap in report.get("gaps", []) if gap.get("repairable")]
        if not gaps:
            return None
        if self.execution_plan is not None and self.execution_plan.strategy == 'single_skill':
            previous = getattr(self, "_workflow_result", None)
            if previous is None:
                return None
            repaired = self.workflows.repair(previous, [gap["id"] for gap in gaps])
            if repaired is None:
                return None
            self._workflow_result = repaired
            return AgentResult(answer=repaired.answer, mode=result.mode, routing=result.routing,
                               evidence_used=repaired.evidence_used, citations=repaired.citations,
                               artifacts=repaired.artifacts, tool_calls=repaired.tool_calls,
                               workflow_status=repaired.status, parameters=repaired.parameters,
                               validation=repaired.validation)
        if result.validation.get("kind") != "rag":
            return None
        # One bounded targeted rerun uses the same shared retrieval/processing
        # entry. Replacing the document answer avoids a second legacy merge
        # pipeline that could silently omit evidence or preserve stale claims.
        allowed = {"rag.evidence", "semantic:support"}
        if not any(gap.get("id") in allowed or gap.get("id", "").startswith("semantic:coverage")
                   for gap in gaps):
            return None
        repaired = self.orchestrator_factory().run(
            request.query, long_term_context=context.long_term_memory,
            short_term_context="\n\n".join(f"{m['role']}: {m['content']}" for m in context.history),
        )
        return AgentResult(answer=repaired.answer, mode=result.mode, routing=result.routing,
                           debug_trace=repaired.debug_trace or None,
                           citations=[asdict(c) for c in repaired.citations],
                           evidence_used=repaired.evidence_used, artifacts=result.artifacts,
                           tool_calls=result.tool_calls, validation=repaired.validation)
