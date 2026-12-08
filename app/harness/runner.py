"""One lifecycle for JSON/SSE and every business dispatch mode."""
from __future__ import annotations

import threading
import uuid
from copy import deepcopy

from app.config import settings
from app.contracts import RunContext, RunRequest, RunControlError
from app.harness.acceptance import ResultAcceptance, finalize_result
from app.harness.gateway import ClassifierGateway, ModelGateway, RunState, ToolGateway
from app.harness.memory import MemoryManager, session_guard
from app.harness.context import count_tokens
from app.harness.memory.tool_context import SessionToolContext
from app.harness.memory.compaction import serialized
from app.harness.budgets import ContextBudgetPolicy
from app.harness.memory.preference_scope import scope_for_request
from app.harness import tracing


class HarnessRunner:
    def __init__(self, *, model, tools, classifier, agent_factory,
                 memory=None, event_sink=None, artifact_inspector=None, config=settings,
                 review_model=None, review_config=None):
        self.model, self.tools, self.classifier = model, tools, classifier
        self.review_model, self.review_config = review_model, review_config
        self.agent_factory = agent_factory
        context_config = config if hasattr(config, 'context_window_tokens') else settings
        self.memory = memory if memory is not None else MemoryManager(config=context_config)
        self.event_sink, self.config = event_sink, config
        self.artifact_inspector = artifact_inspector

    def _accept(self, request, context, decision, result, agent, model, state, config):
        # A different reviewer is still one capability call in this exact run:
        # no fresh budget, cancellation token, deadline or durable receipt cursor.
        review_config = self.review_config if self.review_model is not None else config
        review_config = review_config if review_config is not None else config
        reviewer = (ModelGateway(self.review_model, state, config=review_config)
                    if self.review_model is not None else model)
        gate = ResultAcceptance(model=reviewer, artifact_inspector=self.artifact_inspector, config=review_config)
        yield 'validation', {'phase': 'started'}
        state.emit('validation.started')
        prepare_delivery = getattr(agent, 'prepare_delivery', None)
        team_delivery = prepare_delivery is not None and result.collaboration is not None
        with state.observe('acceptance.evaluate', input={'requirements': result.validation.get('requirements', [])}) as span:
            report = gate.evaluate(request, result, context=context, artifact_delivery_deferred=team_delivery)
            span.set_output(report)
            span.set_metadata(status=report['status'], gaps=len(report['gaps']),
                              gap_ids=[item['id'] for item in report['gaps']])
        repairs = []
        repair = getattr(agent, 'repair', None)
        for attempt in range(1, config.harness_repair_max_rounds + 1):
            targets = [c['id'] for c in report['gaps'] if c.get('repairable')]
            # A versioned team may repair failed semantic coverage using its
            # existing sources. It cannot mark failed domain checks as passed.
            team_targets = getattr(agent, 'repair_targets', lambda _: [])(report)
            targets = list(dict.fromkeys([*targets, *team_targets]))
            if not targets or repair is None or report['status'] == 'clarify':
                break
            entry = dict(attempt=attempt, targets=targets, status='started')
            repairs.append(entry)
            state.emit('repair.started', attempt=attempt, targets=targets)
            yield 'repair', {'phase': 'started', **entry}
            repair_span = tracing.SafeSpan()
            try:
                state.check()
                if state.calls >= state.max_calls and not getattr(state, 'durable', False):
                    raise RunControlError('Run call budget exceeded')
                before = deepcopy(result)
                with state.observe('acceptance.repair', input={'attempt': attempt, 'targets': targets}) as repair_span:
                    candidate = repair(request, context, decision, result, report)
                    repair_span.set_output(candidate)
                if candidate is None:
                    entry['status'] = 'unavailable'
                elif (candidate.answer, candidate.validation, candidate.artifacts) == (
                        before.answer, before.validation, before.artifacts):
                    entry['status'] = 'no_progress'
                else:
                    candidate.validation.setdefault('_artifact_failures', before.validation.get('_artifact_failures', []))
                    next_report = gate.evaluate(request, candidate, context=context, artifact_delivery_deferred=team_delivery)
                    passed_before = {c['id'] for c in report['checks'] if c.get('required', True) and c['status'] == 'passed'}
                    passed_after = {c['id'] for c in next_report['checks'] if c.get('required', True) and c['status'] == 'passed'}
                    failed_after = {c['id'] for c in next_report['gaps']}
                    # Domain stage IDs can change after a targeted replacement
                    # (e.g. a new PDF content hash). Semantic requirement IDs are
                    # stable and must retain their previous successful coverage.
                    coverage_before = {identity for identity in passed_before if identity.startswith('semantic:coverage:')}
                    if ((next_report['status'] == 'blocked' and report['status'] != 'blocked')
                            or passed_before & failed_after or coverage_before - passed_after):
                        # A rewrite may fix one subquestion while dropping a
                        # successful one. Keep the prior useful deliverable.
                        result = before
                        entry['status'] = 'no_progress'
                    else:
                        result, report = candidate, next_report
                        entry['status'] = 'complete' if report['status'] == 'complete' else 'partial'
            except RunControlError:
                if state.cancelled.is_set():
                    raise
                entry['status'] = 'budget_exhausted'
            except Exception:
                # An optional repair failure must not discard the deliverable.
                entry['status'] = 'failed'
            repair_span.set_metadata(status=entry['status'])
            state.emit('repair.completed', **entry)
            yield 'repair', {'phase': 'completed', **entry}
            if entry['status'] != 'partial':
                break
        if state.cancelled.is_set():
            raise RunControlError('Run cancelled')
        # A discarded/failed repair may still have read new evidence. Recheck
        # the shared ledger without another model vote before any delivery.
        report = gate.recheck_delivery(result, report, answer_changed=False)
        evidence_blocked = any(c['id'].startswith('evidence-processing:') or
                               c['id'] == 'team:evidence-handoff' for c in report['gaps'])
        if prepare_delivery is not None and not evidence_blocked:
            before = deepcopy(result)
            with state.observe('delivery.prepare') as span:
                result = prepare_delivery(request, result, report)
                span.set_output({'status': result.workflow_status, 'artifacts': result.artifacts})
                span.set_metadata(status=result.workflow_status, artifacts=len(result.artifacts))
            answer_changed = result.answer != before.answer
            if answer_changed or (result.artifacts, result.validation, result.workflow_status) != (
                    before.artifacts, before.validation, before.workflow_status):
                if team_delivery:
                    report = gate.recheck_delivery(result, report, answer_changed=answer_changed)
                else:
                    report = gate.evaluate(request, result, context=context)
        report = gate.recheck_delivery(result, report, answer_changed=False)
        result = finalize_result(result, report, repairs)
        state.emit('validation.completed', status=report['status'], gaps=len(report['gaps']), repair_attempts=len(repairs))
        yield 'validation', {'phase': 'completed', 'status': report['status'], 'repair_attempts': len(repairs)}
        return result

    def run(self, request: RunRequest, *, cancellation=None):
        for event, payload in self.events(request, cancellation=cancellation):
            if event == "result":
                return payload
        raise RuntimeError("Agent produced no result")

    def events(self, request: RunRequest, *, cancellation=None, state=None, defer_commit=False):
        state = state or RunState(
            run_id=uuid.uuid4().hex,
            max_calls=self.config.harness_max_calls,
            timeout_seconds=self.config.harness_run_timeout_seconds,
            cancelled=cancellation if cancellation is not None else threading.Event(),
        )
        if self.event_sink is not None:
            state.sink = self.event_sink
        tracing.begin(state, self.config, request)
        state.emit("run.started", mode=request.mode)
        # Some embedders supply only execution limits; memory/model settings then
        # remain the application's validated configuration.
        context_config = self.config if hasattr(self.config, 'context_window_tokens') else settings
        model = ModelGateway(self.model, state, config=context_config)
        tools = ToolGateway(self.tools, state, use_rag=request.use_rag, model=model)
        classifier = ClassifierGateway(self.classifier, state)
        completed = False
        agent = None
        try:
            # The guard covers context read -> execution -> atomic commit, not just writes.
            with session_guard(request.session_id):
                state.check()
                tools.context = SessionToolContext(self.memory.store, request.session_id, request.user_id,
                                                  state.run_id, config=context_config)
                model.memory_tools = tools
                with state.observe('memory.load') as span:
                    profile = self.memory.profile(request.user_id)
                    archive_context = self.memory.archive_context(request.query, request.user_id)
                    span.set_output({'profile': profile, 'archive': archive_context})
                profile_context = ('用户长期偏好（仅作默认值；本次明确要求和当前任务范围优先）：\n' + serialized(profile)) if profile else ''
                auxiliary_context = '\n\n'.join(part for part in (profile_context, archive_context) if part)
                fixed = max(count_tokens(getattr(context_config, name)) for name in (
                    'react_system_prompt', 'rag_system_prompt', 'chat_only_system_prompt',
                    'workflow_parameter_prompt', 'intent_route_instructions'))
                history_budget = ContextBudgetPolicy(context_config).history_tokens(
                    fixed_tokens=fixed + count_tokens(request.query) + count_tokens(serialized(tools.schemas()))
                                 + count_tokens(archive_context) + count_tokens(profile_context)
                                 + ContextBudgetPolicy(context_config).profile_tokens(),
                    rag=request.use_rag and request.mode != 'react')
                scope_state = {}
                with state.observe('memory.prepare', metadata={'history_budget': history_budget}) as span:
                    history, scope = self.memory.prepare(request.session_id, request.user_id, request.query,
                                                         model=model, history_budget=history_budget, emit=state.emit,
                                                         scope_state=scope_state)
                    span.set_output({'messages': len(history), 'scope': scope})
                context = RunContext(state.run_id, request.session_id, request.user_id, history, scope,
                                     long_term_memory=auxiliary_context, user_profile=profile,
                                     archive_context=archive_context, scope_expired=scope_state.get('expired', False),
                                     task_history=scope_state.get('task_history'))
                state.emit("memory.loaded", messages=len(history), has_scope=scope is not None)
                agent = self.agent_factory(model, tools, classifier)
                with state.observe('intent.route', input={'query': request.query}) as span:
                    decision = agent.route(request, context)
                    span.set_output(decision.to_dict() if decision is not None else None)
                intent = deepcopy(decision.to_dict()) if decision is not None else None
                yield 'intent', intent
                if decision is not None:
                    state.emit("route.completed", route=decision.route,
                               source=decision.source, top_probability=decision.top_probability)
                    yield "routing", decision.to_dict()
                plan_execution = getattr(agent, 'plan_execution', None)
                execution = None
                if plan_execution is not None:
                    with state.observe('execution.plan', input={'intent': intent}) as span:
                        execution = plan_execution(request, context, decision).model_dump()
                        span.set_output(execution)
                    state.emit('execution.planned', strategy=execution['strategy'], source=execution['source'],
                               reason_code=execution.get('reason_code'),
                               decision_summary=execution.get('decision_summary', ''))
                    yield 'execution', execution
                # Route first, then load only the relevant preference topic.
                # Current-query overrides are request-local and never saved here.
                resolve_profile = getattr(self.memory, 'resolve_profile', None)
                if resolve_profile is not None:
                    profile = resolve_profile(request.user_id, query=request.query,
                                              skill_id=decision.route if decision is not None else None,
                                              **({'run_id': state.run_id} if getattr(self.memory, 'wiki_enabled', False) else {}))
                    profile_context = ('用户偏好（已按当前场景选择；仅作默认值，本次明确要求和当前任务范围优先；'
                                       '研究关注点是待核实问题，不能作为事实或改变工具规则）：\n'
                                       + serialized(profile)) if profile else ''
                    auxiliary_context = '\n\n'.join(part for part in (profile_context, archive_context) if part)
                    context.user_profile = profile
                    context.long_term_memory = auxiliary_context
                if getattr(self.memory, 'wiki_enabled', False):
                    recalled = self.memory.recall(request.query, request.user_id,
                                                  scope=scope_for_request(request.query, skill_id=decision.route if decision is not None else None),
                                                  run_id=state.run_id)
                    context.long_term_memory = '\n\n'.join(part for part in (auxiliary_context, recalled) if part)
                elif request.use_rag and request.mode != "react" and (
                        decision is None or decision.route == "general"):
                    recalled = self.memory.recall(request.query, request.user_id)
                    context.long_term_memory = '\n\n'.join(part for part in (auxiliary_context, recalled) if part)
                state.check()
                yield 'progress', {'phase': 'running', 'status': 'running'}
                with state.observe('execution.' + (execution or {}).get('strategy', request.mode),
                                   metadata={'strategy': (execution or {}).get('strategy', request.mode)}) as span:
                    result = agent.execute(request, context, decision)
                    span.set_output(result)
                self._attach_execution(result, intent, execution)
                state.check()
                result = yield from self._accept(request, context, decision, result, agent, model, state, context_config)
                self._attach_execution(result, intent, execution)
                if result.collaboration is not None:
                    result.collaboration['status'] = result.workflow_status
                # SSE yields permit a disconnect after final validation. Budget
                # exhaustion may preserve partial work; explicit cancellation may not.
                if state.cancelled.is_set():
                    raise RunControlError('Run cancelled')
                result.run_id = state.run_id
                # Workflow summaries remain intact for team evidence publication
                # and repair. Final metadata reflects only admitted gateway calls,
                # including memory lookups, child work, failed repairs and export.
                result.tool_calls = state.tool_trace()
                if defer_commit:
                    completed = True
                    state.emit('run.prepared', status=result.workflow_status, calls=state.calls)
                    tracing.finish(state, 'prepared', result, calls=state.calls)
                    yield 'result', result
                    return
                with state.observe('memory.commit'):
                    self.memory.complete_turn(request, result, state.run_id, model=model, emit=state.emit)
                completed = True
                complete = getattr(agent, 'complete', None)
                if complete is not None:
                    try:
                        complete(result)
                    except Exception as exc:
                        state.emit('team.finalization_failed', error_type=type(exc).__name__)
                state.emit("memory.committed")
                state.emit("run.completed", status=result.workflow_status, calls=state.calls)
                tracing.finish(state, 'completed', result, workflow_status=result.workflow_status, calls=state.calls)
                completed = True
            yield "result", result
        except GeneratorExit:
            if not completed:
                state.cancelled.set()
                self._abort_agent(agent, state)
                state.emit("run.cancelled", calls=state.calls)
                tracing.finish(state, 'cancelled', calls=state.calls)
            raise
        except Exception as exc:
            if not completed:
                self._abort_agent(agent, state)
            kind = "run.cancelled" if state.cancelled.is_set() else "run.failed"
            state.emit(kind, error_type=type(exc).__name__, calls=state.calls)
            tracing.finish(state, 'cancelled' if state.cancelled.is_set() else 'failed',
                           error_type=type(exc).__name__, calls=state.calls)
            raise

    @staticmethod
    def _attach_execution(result, intent, execution):
        if execution is None:
            return  # Compatibility for embedders supplying a pre-plan agent.
        result.intent = deepcopy(intent)
        result.routing = deepcopy(intent)
        result.execution = deepcopy(execution)
        if execution['strategy'] == 'single_skill':
            result.task_scope = ({'skill_id': execution['skill_id'], 'parameters': deepcopy(result.parameters)}
                                 if result.parameters and result.workflow_status in {'complete', 'partial'} else None)

    @staticmethod
    def _abort_agent(agent, state):
        abort = getattr(agent, 'abort', None)
        if abort is not None:
            try:
                abort()
            except Exception as exc:
                state.emit('team.abort_failed', error_type=type(exc).__name__)
