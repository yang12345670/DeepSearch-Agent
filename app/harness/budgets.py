"""Ratio-based context policy shared by preparation, compaction and API guards.

The configured model window is the source of truth; model names do not imply
capacity. Generation ceilings remain API constraints, not memory-size defaults.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ContextBudgetPolicy:
    config: Any

    def output_reserve(self, *, structured: bool | None = None) -> int:
        """Reserve the window ratio or actual completion limit, whichever is larger."""
        c = self.config
        completion = (max(c.llm_max_tokens, c.structured_llm_max_tokens) if structured is None
                      else c.structured_llm_max_tokens if structured else c.llm_max_tokens)
        return max(int(c.context_window_tokens * c.token_output_reserve_ratio), completion)

    def headroom(self, fixed_tokens: int = 0) -> int:
        c = self.config
        return max(0, c.context_window_tokens - self.output_reserve() - fixed_tokens
                   - int(c.context_window_tokens * c.memory_fixed_reserve_ratio) - c.token_query_overhead)

    def history_tokens(self, fixed_tokens: int = 0, *, rag: bool = False) -> int:
        c = self.config
        ratio = min(c.memory_context_ratio, c.token_budget_history_ratio) if rag else c.memory_context_ratio
        return int(self.headroom(fixed_tokens) * ratio)

    def summary_tokens(self, history_budget: int) -> int:
        return max(0, min(int(history_budget * self.config.memory_summary_ratio),
                          self.config.structured_llm_max_tokens))

    def compaction_input_tokens(self, overhead_tokens: int) -> int:
        c = self.config
        available = c.context_window_tokens - self.output_reserve(structured=True) - overhead_tokens - c.token_query_overhead
        return max(0, min(int(c.context_window_tokens * c.memory_compaction_input_ratio), available))

    def tool_tokens(self, *, lookup: bool = False) -> int:
        c = self.config
        ratio = c.memory_lookup_ratio if lookup else c.memory_tool_inline_ratio
        available = c.context_window_tokens - self.output_reserve(structured=False) - c.token_query_overhead
        # Per-result allowance; the final gateway still checks the whole request.
        return max(0, min(int(c.context_window_tokens * ratio), available))

    def profile_tokens(self) -> int:
        return min(int(self.config.context_window_tokens * self.config.memory_profile_context_ratio), self.headroom())

    def archive_tokens(self) -> int:
        return min(int(self.config.context_window_tokens * self.config.memory_archive_context_ratio), self.headroom())
