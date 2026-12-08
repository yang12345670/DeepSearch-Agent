"""ReAct Executor — LLM-driven tool-use loop.

Flow:
    user query
      └► LLM (with tools=[rag, generate_pdf, ...])
           ├─► tool_calls ─► dispatch ─► tool_response ─► back to LLM
           └─► final content ─► return

Round budget is bounded by `max_rounds` (default 5). Each tool error is
captured into the tool_response so the LLM can decide to retry/abort.

Artifacts (e.g. generated PDF file paths) are collected separately so the
API layer can surface them to the frontend (download links etc.) without
parsing the LLM text.
"""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.contracts import ModelClient, ModelProviderError, ToolExecutor, RunControlError
from app.agent.financial_response import compose_financial_answer, financial_pdf_sections
from app.agent.skills import load_skill_instructions
from app.harness.memory.compaction import ContextOverflowError

from app.config import settings

logger = logging.getLogger(__name__)


DEFAULT_SYSTEM_PROMPT = settings.react_system_prompt


@dataclass
class ToolCallTrace:
    name: str
    arguments: Dict[str, Any]
    response: Dict[str, Any]
    error: Optional[str] = None


@dataclass
class ReActResult:
    answer: str
    rounds: int
    tool_calls: List[ToolCallTrace] = field(default_factory=list)
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    debug_trace: str = ""
    error: str = ""
    validation: dict = field(default_factory=dict)

    def __post_init__(self):
        checks = [{"id": "react.finished", "label": "工具执行完成",
                   "status": "failed" if self.truncated or self.error else "passed",
                   "reason": self.error or ("达到工具轮数上限" if self.truncated else "工具执行正常结束，回答覆盖由最终验收复核"),
                   "repairable": False}]
        evidence = []
        for i, call in enumerate(self.tool_calls):
            checks.append({"id": f"react.tool.{i}", "label": call.name,
                           "status": "failed" if call.error else "passed",
                           "reason": str(call.error or "工具已返回结果；不代表语义完整性"), "repairable": False})
            # Only source-bearing tool payloads; assistant content is never evidence.
            if call.name in {"analyze_financials", "get_financials", "calculate_metrics"} and not call.error:
                payload = call.response
                facts = list(payload.get("facts", []))
                calculations = payload.get("calculations", {})
                rows = calculations.get("results", []) if isinstance(calculations, dict) else []
                if call.name == "calculate_metrics":
                    rows = payload.get("results", [])
                for row in rows:
                    if isinstance(row, dict):
                        facts.extend(row.get("inputs", []))
                for fact in facts:
                    if not isinstance(fact, dict) or not fact.get("source_url"):
                        continue
                    grounded = {key: fact[key] for key in (
                        "ticker", "metric", "value", "unit", "period_start", "period_end",
                        "fiscal_year", "fiscal_period", "filed", "form", "accession", "status",
                    ) if key in fact}
                    if grounded:
                        item = {**fact, "source": str(fact["source_url"]),
                                "text": json.dumps(grounded, ensure_ascii=False)}
                        if item not in evidence:
                            evidence.append(item)
            if call.name == "rag" and not call.error:
                payload = call.response
                processing = payload.get('evidence_processing') or {}
                checks.append(dict(id=f'evidence-processing:{processing.get("result_id", i)}',
                                   label='证据分批处理', status='passed' if processing.get('status') == 'complete' else 'failed',
                                   reason=processing.get('message') or '未提供完整证据处理记录。', repairable=False))
                for note in processing.get('notes', []):
                    if isinstance(note, dict) and note.get('source') and note.get('quote'):
                        evidence.append({**note, 'text': note['quote'],
                                         'result_id': processing.get('result_id')})
        self.validation = {"kind": "react", "checks": checks, "evidence": evidence}



class ReActExecutor:
    """LLM-driven ReAct loop with pluggable tool registry."""

    def __init__(
        self,
        llm: ModelClient,
        *,
        tools: ToolExecutor,
        history_builder,
        max_rounds: Optional[int] = None,
        system_prompt: Optional[str] = None,
    ) -> None:
        self.llm = llm
        self.max_rounds = settings.react_max_rounds if max_rounds is None else max_rounds
        self.system_prompt = system_prompt
        self.tools = tools
        self.history_builder = history_builder
        # Keep low-level functions registered for callers; model-facing financial
        # execution uses the workflow so baseline selection cannot drift between calls.
        self._tools_schema = [
            tool for tool in self.tools.schemas()
            if tool["function"]["name"] not in {"get_financials", "calculate_metrics"}
        ]
        self._allowed_tools = {tool["function"]["name"] for tool in self._tools_schema}
        logger.info(
            "ReActExecutor ready: max_rounds=%d, tools=%s",
            self.max_rounds, [t["function"]["name"] for t in self._tools_schema],
        )

    def run(self, user_query: str, *, history: list[dict] | None = None, use_rag: bool = True,
            memory_context: str = '') -> ReActResult:
        system_prompt = self.system_prompt if self.system_prompt is not None else settings.react_system_prompt
        skills = load_skill_instructions()
        if skills:
            system_prompt += "\n\n" + skills
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
        ]
        messages.extend(self.history_builder(history))
        if memory_context:
            messages.append({'role': 'user', 'content': '用户记忆与历史研究参考（默认偏好、本次明确要求优先；档案不代表最新事实）：\n' + memory_context})
        messages.append({"role": "user", "content": user_query})
        tool_traces: List[ToolCallTrace] = []
        artifacts: List[Dict[str, Any]] = []
        debug_lines: List[str] = []
        pdf_requested = _pdf_requested(user_query)

        for round_idx in range(self.max_rounds):
            tools_schema = deepcopy(self._tools_schema)
            if not use_rag:
                tools_schema = [tool for tool in tools_schema if tool["function"]["name"] != "rag"]
            if not pdf_requested:
                tools_schema = [tool for tool in tools_schema if tool["function"]["name"] != "generate_pdf"]
            elif any(trace.name == "analyze_financials" and not trace.error for trace in tool_traces):
                for tool in tools_schema:
                    if tool["function"]["name"] == "generate_pdf":
                        tool["function"]["description"] = (
                            "Export the completed financial analysis and retrieved evidence to PDF. "
                            "Supply only a title and optional filename; the executor supplies all sections."
                        )
                        tool["function"]["parameters"] = {
                            "type": "object", "properties": {
                                "title": {"type": "string"}, "filename": {"type": "string"},
                            }, "required": ["title"], "additionalProperties": False,
                        }
            logger.info("ReAct round %d/%d", round_idx + 1, self.max_rounds)
            try:
                assistant_msg = self.llm.generate_with_tools(
                    messages=messages,
                    tools=tools_schema,
                )
            except NotImplementedError as e:
                logger.error("ReAct: provider does not support tool calling: %s", e)
                return ReActResult(
                    answer="\n\n".join(filter(None, (compose_financial_answer(tool_traces), f"[ReAct 不可用] {e}"))),
                    rounds=round_idx, error=str(e),
                    tool_calls=tool_traces, artifacts=artifacts,
                    debug_trace="\n".join(debug_lines + ["provider does not support tool calling"]),
                )
            except ContextOverflowError:
                message = '全部已处理证据与本轮工具上下文超过模型预算，未删减证据后继续生成完整结论。'
                return ReActResult(answer='\n\n'.join(filter(None, (compose_financial_answer(tool_traces), message))),
                                   rounds=round_idx, tool_calls=tool_traces, artifacts=[], error=message)
            except (RunControlError, ModelProviderError):
                raise
            except Exception as e:  # noqa: BLE001
                logger.exception("ReAct: LLM call failed")
                return ReActResult(
                    answer="\n\n".join(filter(None, (compose_financial_answer(tool_traces), f"[LLM 调用失败] {e}"))),
                    rounds=round_idx, error=str(e),
                    tool_calls=tool_traces, artifacts=artifacts,
                    debug_trace="\n".join(debug_lines + [f"llm error: {e}"]),
                )

            # Append assistant message (drop None fields so the SDK is happy)
            messages.append({k: v for k, v in assistant_msg.items() if v is not None})

            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls:
                # Final answer reached
                final_content = assistant_msg.get("content") or ""
                financial_content = compose_financial_answer(tool_traces)
                if financial_content is not None:
                    final_content = financial_content
                debug_lines.append(f"Round {round_idx + 1}: final answer ({len(final_content)} chars)")
                return ReActResult(
                    answer=final_content,
                    rounds=round_idx + 1,
                    tool_calls=tool_traces,
                    artifacts=artifacts,
                    debug_trace="\n".join(debug_lines),
                )

            # Execute each tool call, append tool response to messages
            debug_lines.append(
                f"Round {round_idx + 1}: {len(tool_calls)} tool call(s)"
            )
            # Gather evidence before PDF generation even if the model requests
            # dependent operations in the opposite order in the same batch.
            ordered_calls = sorted(tool_calls, key=lambda call: {
                "analyze_financials": 0, "generate_pdf": 2,
            }.get(call["function"]["name"], 1))
            for tc in ordered_calls:
                tc_id = tc["id"]
                fn_name = tc["function"]["name"]
                arg_str = tc["function"]["arguments"] or "{}"

                # Parse arguments JSON (LLM occasionally emits malformed JSON)
                try:
                    args = json.loads(arg_str)
                    if not isinstance(args, dict):
                        raise ValueError("tool arguments must be a JSON object")
                    parse_error: Optional[str] = None
                except (ValueError, TypeError) as e:
                    args = {}
                    parse_error = f"argument JSON parse error: {e}"

                # Dispatch
                if fn_name == "generate_pdf" and not pdf_requested:
                    response = {"error": "用户未要求 PDF 或报告导出，请直接回答问题"}
                elif fn_name == "rag" and not use_rag:
                    response = {"error": "本次请求关闭了知识库检索"}
                elif parse_error:
                    response = {"error": parse_error}
                else:
                    if fn_name not in self._allowed_tools:
                        response = {"error": f"Unknown tool: {fn_name}"}
                    else:
                        try:
                            if fn_name == "generate_pdf":
                                sections = financial_pdf_sections(tool_traces)
                                if sections is not None:
                                    args = {**args, "sections": sections}
                            response = self.tools.execute(fn_name, args)
                        except ValueError as exc:
                            response = {"error": str(exc)}

                tool_traces.append(ToolCallTrace(
                    name=fn_name,
                    arguments=args,
                    response=response,
                    error=parse_error or response.get("error"),
                ))
                if fn_name == "analyze_financials" and not response.get("error"):
                    for step in response.get("steps", []):
                        tool_traces.append(ToolCallTrace(
                            name=step["name"], arguments=step["arguments"],
                            response=step["response"], error=step.get("error"),
                        ))
                if fn_name == 'rag' and (response.get('evidence_processing') or {}).get('status') == 'partial':
                    message = response.get('error') or response['evidence_processing'].get('message') or '证据未完成处理。'
                    return ReActResult(
                        answer='\n\n'.join(filter(None, (compose_financial_answer(tool_traces), message))),
                        rounds=round_idx + 1, tool_calls=tool_traces, artifacts=[],
                        error=message)

                # Side effect: collect artifacts for the API layer
                if fn_name == "generate_pdf" and "file_path" in response:
                    artifacts.append({
                        "type": "pdf",
                        "file_path": response["file_path"],
                        "size_bytes": response.get("size_bytes"),
                    })

                debug_lines.append(
                    f"  - {fn_name}({_brief_args(args)}) "
                    f"→ {'ERR' if 'error' in response else 'OK'}"
                )
                if fn_name == "analyze_financials" and not response.get("error"):
                    for step in response.get("steps", []):
                        debug_lines.append(f"    - {step['name']}({_brief_args(step['arguments'])}) → OK")

                model_response = response
                project_result = getattr(self.tools, "project_result", None)
                if callable(project_result):
                    model_response = project_result(fn_name, args, response)
                elif fn_name == "analyze_financials" and not response.get("error"):
                    # The workflow already owns evidence, calculations and PDF
                    # sections; the model only needs the answer to choose follow-up tools.
                    model_response = {key: response[key] for key in ("answer", "dataset_id", "ticker", "as_of") if key in response}
                    if pdf_requested:
                        model_response["pdf_sections_available"] = bool(response.get("sections"))
                        model_response["pdf_instruction"] = "生成 PDF 时仅传 title；正文由执行器填入，无需抄写 sections。"

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": fn_name,
                    "content": json.dumps(model_response, ensure_ascii=False),
                })

        # Hit the round budget — return what we have
        logger.warning("ReAct hit max_rounds=%d, truncating", self.max_rounds)
        last_content = ""
        for m in reversed(messages):
            if m.get("role") == "assistant" and m.get("content"):
                last_content = m["content"]
                break
        return ReActResult(
            answer=(compose_financial_answer(tool_traces) or last_content
                    or "（达到最大工具调用轮数，未能给出最终回答）"),
            rounds=self.max_rounds,
            tool_calls=tool_traces,
            artifacts=artifacts,
            truncated=True,
            debug_trace="\n".join(debug_lines) + "\n[TRUNCATED at max_rounds]",
        )


def _brief_args(args: Dict[str, Any], max_len: int = 60) -> str:
    """Compact arg preview for logs."""
    s = json.dumps(args, ensure_ascii=False)
    return s if len(s) <= max_len else s[: max_len - 3] + "..."


def _pdf_requested(query: str) -> bool:
    """Expose file export only for an explicit request in the user's own text."""
    negative = (
        r"(?:不要|不需要|无需|不用|不必)\s*(?:生成|导出|制作|提供)?\s*(?:pdf|报告|简报|文件)"
        r"|(?:不要|不需要|无需|不用|不必)\s*导出"
        r"|\b(?:no|without)\s+(?:a\s+)?pdf\b"
        r"|\b(?:do not|don't)\s+export\b"
        r"|\b(?:do not|don't)\s+(?:generate|create|export|produce)\b.{0,30}\b(?:pdf|report|brief)\b"
    )
    if re.search(negative, query, re.IGNORECASE):
        return False
    return bool(re.search(
        r"(?<![A-Za-z])pdf(?![A-Za-z])|导出|(?:生成|制作|输出|写|整理).{0,20}(?:报告|简报)"
        r"|\b(?:create|generate|export|write|produce)\b.{0,40}\b(?:report|brief)\b",
        query, re.IGNORECASE,
    ))
