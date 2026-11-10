"""Composition root: only this module wires concrete Runtime into Agent/Harness."""
from __future__ import annotations

from functools import lru_cache
import uuid

from app.agent.dispatcher import AgentDispatcher
from app.agent.intent_router import IntentRouter
from app.agent.orchestrator import AgentOrchestrator
from app.agent.rag_agent import RAGAgent
from app.agent.react_executor import ReActExecutor
from app.agent.skill_workflows import SkillWorkflowExecutor
from app.harness.context import build_final_context
from app.harness.gateway import RetrievalGateway
from app.harness.history import prepared_history
from app.harness.memory import MemoryManager
from app.harness.runner import HarnessRunner
from app.runtime.models.client import LLMClient
from app.runtime.models.typesafe import TypesafeClient
from app.runtime.retrieval.filtering import filter_retrieved_docs
from app.runtime.retrieval.service import get_retrieval_service, reset_retrieval_service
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


def _agent_factory(model, tools, classifier):
    def orchestrator():
        rag = RAGAgent(RetrievalGateway(get_retrieval_service, model.state), model, context_builder=build_final_context,
                       filter_docs=filter_retrieved_docs)
        return AgentOrchestrator(model, rag)
    return AgentDispatcher(
        model=model,
        router_factory=lambda: IntentRouter(model, classifier=classifier, history_builder=prepared_history),
        workflows=SkillWorkflowExecutor(model, tools=tools, history_builder=prepared_history),
        orchestrator_factory=orchestrator,
        react_factory=lambda: ReActExecutor(model, tools=tools, history_builder=prepared_history),
    )


def create_runner(*, model=None, tools=None, classifier=None, memory=None, event_sink=None):
    # Run-scoped clients/gateways must never be cached across requests.
    return HarnessRunner(
        model=LLMClient() if model is None else model,
        tools=RegistryToolExecutor() if tools is None else tools,
        classifier=TypesafeClient() if classifier is None else classifier,
        memory=get_memory_manager() if memory is None else memory,
        agent_factory=_agent_factory, event_sink=event_sink, artifact_inspector=ArtifactInspector(),
    )


def reset_agent_pipeline():
    """Invalidate only shared immutable retrieval data after a KB rebuild."""
    reset_retrieval_service()
