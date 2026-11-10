"""Compact settled tool exchanges during a live run without orphaning tool IDs."""
from __future__ import annotations
import json

from app.harness.context import count_tokens
from app.harness.budgets import ContextBudgetPolicy
from app.contracts import RunControlError
from app.harness.memory.compaction import ConversationCompactor, ContextOverflowError, serialized


def _groups(messages: list[dict]) -> list[list[dict]]:
    groups = []
    index = 0
    while index < len(messages):
        message = messages[index]
        calls = message.get('tool_calls') or []
        if message.get('role') == 'tool':
            raise ContextOverflowError('工具结果缺少对应调用，无法安全整理上下文。')
        group = [message]
        index += 1
        if calls:
            ids = [call.get('id') for call in calls]
            seen = []
            while index < len(messages) and messages[index].get('role') == 'tool':
                group.append(messages[index])
                seen.append(messages[index].get('tool_call_id'))
                index += 1
            if not all(ids) or len(set(ids)) != len(ids) or sorted(ids) != sorted(seen):
                raise ContextOverflowError('工具调用与结果尚未完整配对，无法压缩或发送上下文。')
        groups.append(group)
    return groups


def compact_inflight(messages: list[dict], tools: list[dict], model, config) -> list[dict]:
    # Validate even below pressure: no compaction may split a tool exchange.
    groups = _groups(messages)
    policy = ContextBudgetPolicy(config)
    reserve = policy.output_reserve(structured=False)
    available = config.context_window_tokens - reserve - config.token_query_overhead
    size = lambda value: count_tokens(json.dumps({'messages': value, 'tools': tools}, ensure_ascii=False))
    if size(messages) <= available * config.memory_compaction_trigger_ratio:
        return messages
    user_positions = [i for i, group in enumerate(groups) if group[0].get('role') == 'user']
    if not user_positions:
        return messages  # Final gateway guard will report an oversized fixed prompt.
    current = user_positions[-1]
    systems = [group for group in groups if group[0].get('role') in {'system', 'developer'}]
    protected = systems + [groups[current]]
    # Preserve the most recent settled exchange when there is room; all system
    # instructions and the active human question remain original and complete.
    recent = groups[current + 1:][-1:]
    chosen_ids = {id(group) for group in protected + recent}
    older = [group for group in groups if id(group) not in chosen_ids]
    if not older:
        return messages
    fixed = [m for group in protected + recent for m in group]
    limit = min(policy.summary_tokens(available),
                int(available * config.memory_compaction_target_ratio) - size(fixed) - 128)
    if limit < 128 and recent:
        older.extend(recent)
        recent = []
        fixed = [m for group in protected for m in group]
        limit = min(policy.summary_tokens(available),
                    int(available * config.memory_compaction_target_ratio) - size(fixed) - 128)
    if limit < 128:
        return messages
    source = [{'id': i + 1, 'role': m.get('role', 'assistant'), 'content': serialized(m)}
              for i, m in enumerate(m for group in older for m in group)]
    try:
        summary = ConversationCompactor(config).summarize(source, None, model, limit)
    except RunControlError:
        raise
    except Exception:
        if size(messages) <= available:
            return messages
        raise ContextOverflowError('运行中的上下文摘要失败，原始工具结果已保存，请重试。') from None
    compacted = ([m for group in systems for m in group]
                 + [{'role': 'assistant', 'content': '[本轮较早步骤摘要；精确结果使用 read_tool_result 回查]\n' + serialized(summary)}]
                 + groups[current] + [m for group in recent for m in group])
    if size(compacted) < size(messages) and size(compacted) <= available:
        return compacted
    return messages
