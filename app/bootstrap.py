"""Composition root: only this module wires concrete Runtime into Agent/Harness."""
from __future__ import annotations

from functools import lru_cache, partial
import uuid

from app.agent.dispatcher import AgentDispatcher
from app.agent.intent_router import IntentRouter
from app.agent.orchestrator import DocumentQAOrchestrator
from app.agent.rag_agent import RAGAgent
from app.agent.react_executor import ReActExecutor
from app.agent.skill_workflows import SkillWorkflowExecutor
from app.config import settings
from app.harness.history import prepared_history
from app.harness.memory import MemoryManager
from app.harness.runner import HarnessRunner
from app.runtime.models.client import LLMClient
from app.runtime.models.typesafe import TypesafeClient
from app.runtime.retrieval.service import reset_retrieval_service
from app.runtime.tools import RegistryToolExecutor
from app.runtime.artifacts import ArtifactInspector


@lru_cache(maxsize=1)
def get_memory_manager():
    return MemoryManager()


def create_memory_model(config):
    """Background consolidation has its own client, deadline and ratio budget."""
    from app.harness.gateway import ModelGateway, RunState
    window = config.memory_model_context_window_tokens or config.context_window_tokens
    output = max(1, int(window * config.memory_consolidation_output_ratio))
    background = config.model_copy(update={
        'context_window_tokens': window, 'llm_model_name': config.memory_model_name or config.llm_model_name,
        'llm_max_tokens': output, 'structured_llm_max_tokens': output,
        'structured_llm_timeout_seconds': min(config.structured_llm_timeout_seconds, config.memory_worker_timeout_seconds),
    })
    state = RunState('memory-' + uuid.uuid4().hex, max_calls=2,
                     timeout_seconds=config.memory_worker_timeout_seconds)
    return ModelGateway(LLMClient(config=background), state, config=background)


@lru_cache(maxsize=1)
def get_memory_worker():
    from app.harness.memory.consolidator import Consolidator
    from app.harness.memory.worker import MemoryWorker
    memory = get_memory_manager()
    config = memory.config
    consolidation_config = config.model_copy(update={
        'context_window_tokens': config.memory_model_context_window_tokens or config.context_window_tokens,
    })
    return MemoryWorker(memory.memory_jobs(), memory.memory_service(), Consolidator(consolidation_config),
                        lambda: create_memory_model(config), config)


def _agent_factory(model, tools, classifier, *, config, member_model_factory=None, member_tools_factory=None):
    def orchestrator():
        rag = RAGAgent(tools, model, config=config)
        return DocumentQAOrchestrator(model, rag, config=config)
    dispatcher = AgentDispatcher(
        model=model,
        config=config,
        router_factory=lambda: IntentRouter(classifier=classifier, history_builder=prepared_history, config=config),
        workflows=SkillWorkflowExecutor(model, tools=tools, history_builder=prepared_history),
        orchestrator_factory=orchestrator,
        react_factory=lambda: ReActExecutor(model, tools=tools, history_builder=prepared_history),
    )
    if not config.team_enabled:
        return dispatcher
    from app.agent.team import CollaborativeDispatcher, SpecialistAgent
    from app.harness.gateway import ModelGateway, ToolGateway
    from app.harness.team import TeamSession
    from app.harness.team_context import prepare_team_payload
    from app.harness.team_tools import MemberToolExecutor, MemberToolContext
    from app.runtime.storage.team_store import TeamStore
    from app.runtime.storage.workflow_store import resolve_team_workflow
    prepare = partial(prepare_team_payload, config=config)

    def team_factory(context):
        board = TeamStore(tools.context.store, context.session_id, context.user_id, context.run_id,
                          durable=getattr(model.state, 'durable', False))
        def member_factory(role, state, request, member_context):
            client = member_model_factory(role) if member_model_factory else LLMClient(config=config)
            executor = member_tools_factory(role) if member_tools_factory else RegistryToolExecutor(config=config)
            child_model = ModelGateway(client, state, config=config)
            child_tools = ToolGateway(MemberToolExecutor(executor, role), state, use_rag=request.use_rag,
                                      model=child_model)
            child_tools.context = MemberToolContext(tools.context.store, context.session_id, context.user_id,
                context.run_id, config=config, agent_id=role, team_store=board)
            child_model.memory_tools = child_tools
            # Member Skills receive the selected readonly defaults, not an API
            # for writing conversation turns, preferences or other agents' state.
            workflows = SkillWorkflowExecutor(child_model, tools=child_tools, history_builder=prepared_history)
            member = SpecialistAgent(role, child_model, workflows, config=config, prepare_payload=prepare)
            member.tool_context = child_tools.context
            return member
        return TeamSession(state=model.state, store=board, member_factory=member_factory,
                           root_tools=tools, config=config, workflow=resolve_team_workflow(config))
    return CollaborativeDispatcher(dispatcher, model, team_factory, config=config, prepare_payload=prepare)


def create_runner(*, model=None, tools=None, classifier=None, memory=None, event_sink=None, config=settings,
                  member_model_factory=None, member_tools_factory=None, review_model=None):
    """Production gets a dedicated reviewer; injected models remain self-contained.

    An embedding that injects ``model`` must explicitly inject ``review_model``
    to opt into a second provider. Never silently create a live client behind an
    offline/test model port.
    """
    # Run-scoped clients/gateways must never be cached across requests.
    from app.runtime.storage.workflow_store import pin_team_workflow
    config = pin_team_workflow(config)
    review_config = None
    if model is None or review_model is not None:
        review_config = config.model_copy(update={
            'llm_model_name': config.harness_review_model,
            'structured_llm_max_tokens': config.harness_review_max_tokens,
            'structured_llm_timeout_seconds': config.harness_review_timeout_seconds,
        })
        if review_model is None:
            review_model = LLMClient(config=review_config,
                                    reasoning_effort=config.harness_review_reasoning_effort)
    return HarnessRunner(
        model=LLMClient(config=config) if model is None else model,
        tools=RegistryToolExecutor(config=config) if tools is None else tools,
        classifier=TypesafeClient(config=config) if classifier is None else classifier,
        memory=get_memory_manager() if memory is None else memory,
        agent_factory=partial(_agent_factory, config=config, member_model_factory=member_model_factory,
                              member_tools_factory=member_tools_factory), event_sink=event_sink,
        artifact_inspector=ArtifactInspector(config=config), config=config,
        review_model=review_model, review_config=review_config,
    )


def reset_agent_pipeline():
    """Invalidate only shared immutable retrieval data after a KB rebuild."""
    reset_retrieval_service()
