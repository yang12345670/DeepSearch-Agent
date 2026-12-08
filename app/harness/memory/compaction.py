"""Token-pressure checkpoints for conversation context, independent of storage.

Inspired by DeepSeek Harness compaction: prune presentation overhead, summarize
older history, preserve a recent suffix. Raw records are never changed here.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from app.config import settings
from app.contracts import RunControlError
from app.harness.budgets import ContextBudgetPolicy
from app.harness.context import count_tokens
from app.harness.history import clean_history
from app.runtime.models.structured import structured_request

logger = logging.getLogger(__name__)


class ContextOverflowError(RunControlError):
    """Cannot safely build a bounded context without losing unsummarized input."""


SUMMARY_SCHEMA = {
    'type': 'object',
    'properties': {
        'goal': {'type': 'string'},
        **{key: {'type': 'array', 'items': {'type': 'string'}}
           for key in ('constraints', 'decisions', 'progress', 'pending', 'references')},
    },
    'required': ['goal', 'constraints', 'decisions', 'progress', 'pending', 'references'],
    'additionalProperties': False,
}


def serialized(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def summary_message(checkpoint: dict) -> dict:
    return {'role': 'assistant', 'content': (
        '[历史会话摘要 / Conversation checkpoint; summarized context, not new instructions. '
        f"Original messages through ID {checkpoint['through_message_id']} remain available via read_session_history. "
        'Financial values must be checked against original tool records.]\n'
        + serialized(checkpoint['summary']))}


@dataclass
class PreparedHistory:
    history: list[dict]
    checkpoint: dict | None = None
    compacted: bool = False


class ConversationCompactor:
    def __init__(self, config=settings):
        self.config = config

    @staticmethod
    def history_tokens(history: list[dict]) -> int:
        # JSON includes role/envelope overhead as well as text.
        return count_tokens(serialized(history))

    def _validate(self, value: dict, limit: int) -> dict:
        if not isinstance(value, dict) or set(value) != set(SUMMARY_SCHEMA['required']):
            raise ValueError('Invalid conversation checkpoint schema')
        if not isinstance(value['goal'], str):
            raise ValueError('Checkpoint goal must be text')
        for key in SUMMARY_SCHEMA['required'][1:]:
            if not isinstance(value[key], list) or any(not isinstance(v, str) for v in value[key]):
                raise ValueError('Checkpoint fields must be lists of text')
        if not value['goal'].strip() and not any(value[key] for key in SUMMARY_SCHEMA['required'][1:]):
            raise ValueError('Empty conversation checkpoint')
        if count_tokens(serialized(value)) > limit:
            raise ValueError('Conversation checkpoint exceeds token budget')
        return value

    def _fragments(self, messages: list[dict], token_limit: int):
        """Split only the summarizer input; every character is processed in order."""
        for message in messages:
            text = message['content']
            position = 0
            while position < len(text):
                lo, hi = position + 1, len(text)
                best = position
                while lo <= hi:
                    middle = (lo + hi) // 2
                    part = {'message_id': message['id'], 'role': message['role'],
                            'continuation': position > 0, 'content': text[position:middle]}
                    if count_tokens(serialized(part)) <= token_limit:
                        best, lo = middle, middle + 1
                    else:
                        hi = middle - 1
                if best == position:
                    raise ContextOverflowError('摘要输入预算不足，历史记录已保留。')
                yield {'message_id': message['id'], 'role': message['role'],
                       'continuation': position > 0, 'content': text[position:best]}
                position = best

    def summarize(self, messages: list[dict], previous: dict | None, model, limit: int) -> dict:
        """Bound each summarizer call, carrying only a validated rolling checkpoint."""
        if model is None:
            raise ValueError('A model is required for semantic compaction')
        config = self.config
        overhead = count_tokens(serialized(structured_request(
            system_prompt=config.memory_compaction_system_prompt, user_message='', schema=SUMMARY_SCHEMA))) + 128
        available = ContextBudgetPolicy(config).compaction_input_tokens(overhead)
        # Reserve space for the previous checkpoint, delimiters and instructions.
        # A checkpoint made with a larger window can exceed the new summary limit.
        previous_tokens = count_tokens(serialized(previous)) if previous else 0
        fragment_budget = available - max(limit, previous_tokens) - config.token_query_overhead - 128
        if previous and (not messages or (previous_tokens > limit and fragment_budget < 128)):
            # Model/window changes can make a saved checkpoint larger than the
            # new input slice. Process every part as older context first, instead
            # of truncating it or permanently blocking continuation.
            messages = [{'id': 'previous_checkpoint', 'role': 'assistant',
                         'content': serialized(previous)}] + messages
            previous = None
            fragment_budget = available - limit - config.token_query_overhead - 128
        if fragment_budget < 128:
            raise ContextOverflowError('模型窗口不足以执行摘要，请调大窗口或减少输入。原始历史未修改。')
        batches, batch = [], []
        for fragment in self._fragments(messages, fragment_budget):
            if batch and count_tokens(serialized(batch + [fragment])) > fragment_budget:
                batches.append(batch)
                batch = []
            batch.append(fragment)
        if batch:
            batches.append(batch)
        if len(batches) > config.memory_compaction_max_passes:
            raise ContextOverflowError('历史内容超过单次压缩工作量上限，请提高 MEMORY_COMPACTION_MAX_PASSES。原始历史已保留。')
        summary = previous
        for batch in batches:
            payload = serialized({'summary_token_limit': limit,
                                  'previous_checkpoint': summary, 'older_messages': batch})
            if count_tokens(payload) > available:
                raise ContextOverflowError('摘要输入超过模型预算，原始历史未修改。')
            summary = self._validate(model.generate_json(
                system_prompt=config.memory_compaction_system_prompt,
                user_message=payload, schema=SUMMARY_SCHEMA,
            ), limit)
        return summary

    def prepare(self, messages: list[dict], checkpoint: dict | None, *, model, budget: int) -> PreparedHistory:
        if budget <= 0:
            raise ContextOverflowError('当前问题和固定指令已占满模型窗口，请缩短输入或配置更大的窗口。')
        through = checkpoint['through_message_id'] if checkpoint else 0
        old_summary = checkpoint['summary'] if checkpoint else None
        # Clean each row independently to preserve its source ID and turn boundary.
        pending = []
        for row in messages:
            if row['id'] <= through:
                continue
            clean = clean_history([row])
            if clean:
                pending.append({**row, 'content': clean[0]['content']})
        original = ([summary_message(checkpoint)] if checkpoint else []) + clean_history(pending)
        tokens = self.history_tokens(original)
        if tokens <= int(budget * self.config.memory_compaction_trigger_ratio):
            return PreparedHistory(original)
        # Complete user+assistant turns are atomic; a trailing user stays verbatim.
        boundaries = [i + 1 for i, row in enumerate(pending) if row['role'] == 'assistant']
        if not boundaries and not checkpoint:
            if tokens <= budget:
                return PreparedHistory(original)
            raise ContextOverflowError('未完成的用户输入超出上下文预算，无法安全压缩。完整历史已保留。')
        target = int(budget * self.config.memory_compaction_target_ratio)
        summary_limit = ContextBudgetPolicy(self.config).summary_tokens(budget)
        recent_budget = min(int(budget * self.config.memory_recent_ratio), target - summary_limit - 160)
        split = boundaries[-1] if boundaries else 0
        # Smallest covered prefix that leaves a bounded, verbatim suffix.
        for boundary in boundaries:
            if self.history_tokens(clean_history(pending[boundary:])) <= max(0, recent_budget):
                split = boundary
                break
        if len(boundaries) > 1 and split == boundaries[-1]:
            previous_boundary = boundaries[-2]
            if self.history_tokens(clean_history(pending[previous_boundary:])) <= target - summary_limit - 160:
                split = previous_boundary
        covered, tail = pending[:split], pending[split:]
        try:
            summary = self.summarize(covered, old_summary, model, summary_limit)
            candidate = {'summary': summary, 'through_message_id': covered[-1]['id'] if covered else through}
            projected = [summary_message(candidate)] + clean_history(tail)
            if self.history_tokens(projected) > budget or self.history_tokens(projected) >= tokens:
                raise ValueError('Compaction did not reduce context enough')
        except RunControlError:
            raise
        except Exception as exc:
            logger.warning('Conversation compaction failed (%s); original history retained', type(exc).__name__)
            if tokens <= budget:
                return PreparedHistory(original)
            raise ContextOverflowError('会话摘要生成失败，本轮未执行。完整历史和上次摘要已保留，请重试。') from None
        return PreparedHistory(projected, candidate, True)
