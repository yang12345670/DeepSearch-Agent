"""Document answers consume the same processed rag evidence as Skills and teams.

Runtime retrieves originals; Harness stores and batch-processes them. This
consumer never silently truncates evidence, trusts model coverage declarations,
or starts a second retrieval/planner/refinement pipeline.
"""
from __future__ import annotations

import json

from app.agent.response_parser import parse_llm_response
from app.config import settings
from app.contracts.evidence import RAGResult, Citation
from app.harness.memory.compaction import ContextOverflowError


class RAGAgent:
    def __init__(self, tools, llm_client, *, config=settings) -> None:
        self.tools, self.llm, self.config = tools, llm_client, config

    def run(self, query: str, *, long_term_memory: str = "",
            short_term_memory: str = "") -> RAGResult:
        response = self.tools.execute("rag", {"query": query})
        processing = response.get("evidence_processing", {})
        notes = processing.get("notes", [])
        complete = (processing.get("status") == "complete"
                    and type(processing.get("total_segments")) is int
                    and processing.get("total_segments") == processing.get("processed_segments")
                    and not processing.get("remaining_refs")
                    and isinstance(notes, list)
                    and len(notes) == processing.get("total_segments"))
        valid_notes = (isinstance(notes, list) and all(
            isinstance(note, dict) and all(isinstance(note.get(field), str)
                for field in ("segment_id", "chunk_id", "source", "summary", "quote"))
            for note in notes))
        complete = complete and valid_notes and len({note['segment_id'] for note in notes}) == len(notes)
        validation = {"kind": "rag", "requirements": [query], "evidence": [], "checks": [],
                      "evidence_processing": processing}
        if response.get("error") or not complete:
            message = (response.get("error") or processing.get("message")
                       or "本次检索证据尚未全部处理，不能交付完整回答。原始结果已保留，可通过结果 ID 回查。")
            validation["checks"].append(self._check("rag.processing", query, False, message))
            return RAGResult(answer=str(message), validation=validation)
        validation["checks"].append(self._check("rag.processing", query, True, "全部返回证据已分批处理"))
        if not notes:
            message = "未检索到可用的来源证据，暂时无法依据资料回答这个问题。"
            validation["checks"].append(self._check("rag.evidence", query, False, message, repairable=True))
            return RAGResult(answer=message, validation=validation)

        # Every completed segment is handed to synthesis, including middle/tail
        # ranges. Raw documents remain in the result receipt for exact lookup.
        citations = [Citation(id=index + 1, source=note["source"], text=note["quote"])
                     for index, note in enumerate(notes)]
        evidence = [{**note, "result_id": processing.get("result_id"),
                     "text": note["quote"]} for note in notes]
        validation["evidence"] = evidence
        validation["checks"].append(self._check("rag.evidence", query, True, "已保留带原文范围与结果 ID 的处理记录"))
        payload = {"query": query, "long_term_memory": long_term_memory,
                   "conversation": short_term_memory,
                   "result_id": processing.get("result_id"),
                   "evidence": [{"citation_id": index + 1, **note} for index, note in enumerate(notes)]}
        user_message = ("## 用户问题、记忆与已完成处理的参考证据\n"
                        + json.dumps(payload, ensure_ascii=False)
                        + "\n\n参考证据编号：\n"
                        + "\n".join(f"[证据{i + 1}] {note['segment_id']}" for i, note in enumerate(notes)))
        try:
            # ModelGateway checks the entire prompt. Never drop a source to fit.
            raw = self.llm.generate_with_context(system_prompt=self.config.rag_system_prompt,
                                                 user_message=user_message)
        except ContextOverflowError:
            message = "证据已完成分批处理，但全部证据记录与本次上下文超过回答预算，未生成完整回答。原始结果与处理记录已保留。"
            validation["checks"].append(self._check("rag.context", query, False, message))
            return RAGResult(answer=message, citations=citations, validation=validation)
        debug_trace, answer, _ = parse_llm_response(raw)
        validation["checks"].append(self._check("rag.context", query, True, "全部处理记录已进入回答上下文"))
        return RAGResult(answer=answer, debug_trace=debug_trace, citations=citations,
                         evidence_used=[item["text"] for item in evidence],
                         used_chunk_ids=list(dict.fromkeys(note["chunk_id"] for note in notes)),
                         validation=validation)

    @staticmethod
    def _check(identifier, query, passed, reason, *, repairable=False):
        return {"id": identifier, "label": query, "requirement": query, "required": True,
                "status": "passed" if passed else "failed", "reason": reason,
                "repairable": repairable}
