"""HTTP presentation adapter; execution and persistence belong to Harness."""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from urllib.parse import quote

from app.api.schemas import ChatResponse
from app.bootstrap import create_runner
from app.config import settings
from app.contracts import RunRequest
from app.harness.events import LoggingEventSink


def public_progress(event):
    """Project only public activity names; never forward raw event attributes."""
    kinds = {
        'tool.started': ('tool', 'running'), 'tool.completed': ('tool', 'completed'),
        'tool.failed': ('tool', 'failed'), 'tool.rejected': ('tool', 'failed'),
        'team.member_started': ('member', 'running'), 'team.member_completed': ('member', 'completed'),
        'team.activation_failed': ('member', 'failed'),
        'team.question_sent': ('review', 'running'), 'team.reply_sent': ('review', 'running'),
        'team.assessment_revised': ('review', 'completed'),
        'team.synthesis_started': ('synthesis', 'running'),
        'evidence.processing': ('evidence', 'running'),
        'evidence.refinement_started': ('evidence', 'running'),
    }
    if event.kind not in kinds:
        return None
    phase, status = kinds[event.kind]
    result = {'phase': phase, 'status': status}
    if phase == 'evidence':
        result['status'] = {'complete': 'completed', 'partial': 'partial'}.get(event.attributes.get('status'), 'running')
        for key in ('processed_segments', 'total_segments', 'batches'):
            value = event.attributes.get(key)
            if type(value) is int and value >= 0:
                result[key] = value
        if event.kind == 'evidence.refinement_started':
            attempt, maximum = event.attributes.get('attempt'), event.attributes.get('max_attempts')
            if type(attempt) is int and type(maximum) is int and 0 < attempt <= maximum <= 2:
                result.update(refinement_attempt=attempt, refinement_max=maximum)
    agent = event.attributes.get('agent_id', event.attributes.get('sender'))
    if agent in {'finance', 'documents', 'risk'}:
        result['agent'] = agent
    tool = event.attributes.get('name')
    if phase == 'tool' and tool in {
            'analyze_financials', 'get_financials', 'calculate_metrics', 'rag', 'generate_pdf',
            'search_research_archive', 'read_research_archive', 'read_session_history', 'read_tool_result'}:
        result['tool'] = tool
    return result


class _ProgressSink:
    def __init__(self, publish):
        self.publish = publish
        self.log = LoggingEventSink()

    def emit(self, event):
        self.log.emit(event)
        progress = public_progress(event)
        if progress is not None:
            self.publish('progress', progress)


def _artifact(artifact, config):
    item = dict(artifact)
    item.pop("download_url", None)
    if item.get("type") != "pdf" or not isinstance(item.get("file_path"), str):
        return item
    try:
        root = Path(config.pdf_exports_dir).resolve()
        candidate = Path(item["file_path"])
        if not candidate.is_symlink():
            path = candidate.resolve(strict=True)
            if path.parent == root and path.suffix.lower() == ".pdf" and path.is_file():
                item["download_url"] = "/artifacts/" + quote(path.name, safe="")
    except (OSError, RuntimeError, ValueError):
        pass
    return item


def present_result(result, config=settings):
    data = asdict(result)
    # Execution is represented by the selected plan and observed capabilities,
    # never by raw model reasoning. Retain the deprecated key as null.
    data['debug_trace'] = None
    data["artifacts"] = [_artifact(item, config) for item in data["artifacts"]]
    return ChatResponse(**data)


def present_history(messages, config=settings):
    """Keep the existing browser history format, deriving URLs at the API boundary."""
    result = []
    def replace(match):
        try:
            value = json.loads(match.group(1))
            if not isinstance(value, dict):
                return match.group(0)
            if isinstance(value.get("artifacts"), list):
                value["artifacts"] = [_artifact(item, config) for item in value["artifacts"] if isinstance(item, dict)]
            payload = json.dumps(value, ensure_ascii=False).replace("-->", "--\\u003e")
            return f"<!--CHAT_METADATA:{payload}-->"
        except (TypeError, ValueError):
            return match.group(0)
    for message in messages:
        item = dict(message)
        # Database-only scope is never exposed to the frontend as an authority.
        item.pop("scope_json", None)
        item["content"] = re.sub(r"<!--CHAT_METADATA:([\s\S]*?)-->", replace, item.get("content", ""))
        result.append(item)
    return result


class RoutedChatService:
    def __init__(self, *, runner=None, config=settings, progress_sink=None):
        self.config = config
        kwargs = {'event_sink': _ProgressSink(progress_sink)} if progress_sink is not None else {}
        self.runner = create_runner(config=config, **kwargs) if runner is None else runner

    def events(self, request, *, cancellation=None):
        run_request = RunRequest(
            query=request.query, session_id=request.session_id or "default",
            user_id=request.user_id or "default", use_rag=request.use_rag, mode=request.mode,
        )
        yield from ((event, present_result(payload, config=self.config) if event == "result" else payload)
                    for event, payload in self.runner.events(run_request, cancellation=cancellation))

    def run(self, request):
        for event, payload in self.events(request):
            if event == "result":
                return payload
        raise RuntimeError("Chat run produced no result")
