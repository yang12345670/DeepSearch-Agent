"""Code-owned coverage of complete retrieved text, before answer generation.

This processor does not retrieve, rank, or independently verify source truth.
It makes every returned character part of an assigned, source-linked reading
batch; failed or unaffordable batches remain explicitly pending.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter

from app.contracts import ModelProviderError, RunControlError
from app.harness.budgets import ContextBudgetPolicy
from app.harness.context import count_tokens
from app.harness.quote_candidates import exact_quote_candidates
from app.runtime.models.structured import structured_request


_MESSAGES = {
    'complete': '已逐批处理全部返回的证据；这不代表检索覆盖了全部资料。',
    'batch_limit': '达到本次证据处理批次上限，仍有原文未处理。',
    'call_budget': '剩余调用预算不足，已保留交付所需预算，仍有原文未处理。',
    'time_budget': '剩余运行时间不足，仍有原文未处理。',
    'input_budget': '问题或证据无法放入处理输入预算，原文和回查引用已保留。',
    'notes_budget': '全部证据摘要无法放入工具上下文预算，未静默省略证据。',
    'invalid_batch': '证据批次的返回格式、覆盖范围或原文引用不正确，该批未计为完成。',
    'invalid_evidence': '返回的原始证据格式不完整，不能确认全部原文已处理。',
    'provider_error': '证据处理模型调用失败，该批原文仍未处理。',
    'provider_quota': '模型服务商返回 API 额度或余额不足，请联系管理员充值 API 余额或检查计费额度后重试；已有证据和处理进度已保留。',
}
_NO_REFINE = {'quota', 'authentication', 'configuration', 'invalid_request'}
_INVALID_NOTE_FEEDBACK = 'Use the required fields, a concise nonempty summary, and an exact source quote within limits.'


def _json(value):
    # Match the gateway's whitespace rather than underestimating its envelope.
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class EvidenceProcessor:
    def __init__(self, model, state, config):
        self.model, self.state, self.config = model, state, config
        policy = ContextBudgetPolicy(config)
        self.input_limit = max(0, min(
            int(config.context_window_tokens * config.evidence_input_ratio),
            config.context_window_tokens - policy.output_reserve(structured=True)
            - config.token_query_overhead,
        ))
        self.notes_limit = max(0, int(policy.tool_tokens()
            * (1 - config.evidence_envelope_reserve_ratio)))

    def _schema(self, segments):
        # Quotes are source anchors, not summaries. Keep the full segment in
        # the input, but make altered punctuation/ellipses impossible on the
        # provider wire. One deduplicated enum avoids copying the row schema
        # per segment; _validate still enforces each selected anchor's origin.
        window = min(160, self.config.evidence_quote_max_chars)
        quotes = list(dict.fromkeys(
            quote for segment in segments
            for quote in exact_quote_candidates(segment['text'], window)))
        if not quotes:
            raise ValueError('Evidence segments have no non-whitespace quote anchor')
        return {
            'type': 'object', 'additionalProperties': False, 'required': ['notes'],
            'properties': {'notes': {
                'type': 'array', 'minItems': len(segments), 'maxItems': len(segments),
                'items': {
                    'type': 'object', 'additionalProperties': False,
                    'required': ['segment_id', 'summary', 'quote'],
                    'properties': {
                        'segment_id': {'type': 'string', 'enum': [s['segment_id'] for s in segments]},
                        'summary': {'type': 'string', 'minLength': 1,
                                    'maxLength': self.config.evidence_note_max_chars},
                        'quote': {'type': 'string', 'minLength': 1,
                                  'maxLength': self.config.evidence_quote_max_chars,
                                  'enum': quotes},
                    },
                },
            }},
        }

    def _request(self, query, segments, per_note_tokens=0, *, refinement=None):
        envelope = {'notes': [{'segment_id': s['segment_id'], 'summary': '', 'quote': ''}
                              for s in segments]}
        output_room = max(0, self.config.structured_llm_max_tokens - count_tokens(_json(envelope)))
        per_note_tokens = min(per_note_tokens, output_room // max(1, len(segments)))
        request = {
            'system_prompt': self.config.evidence_system_prompt,
            'user_message': _json({
                'query': query, 'segments': segments,
                'summary_max_chars': self.config.evidence_note_max_chars,
                'quote_max_chars': self.config.evidence_quote_max_chars,
                'summary_and_quote_token_budget_per_note': per_note_tokens,
            }),
            'schema': self._schema(segments),
        }
        if refinement is not None:
            payload = json.loads(request['user_message'])
            payload['refinement'] = refinement
            request['user_message'] = _json(payload)
        return request

    def _fits_input(self, request, *, reserve_tokens=0):
        value = structured_request(**request)
        return count_tokens(_json(value)) + self.config.token_query_overhead + reserve_tokens <= self.input_limit

    def _fits_batch(self, query, segments, per_note_tokens=0, *, reserve_tokens=0):
        if any(not exact_quote_candidates(segment['text'], min(160, self.config.evidence_quote_max_chars)) for segment in segments):
            return False
        # Reserve the largest code-owned feedback envelope before packing a
        # batch. Retrying the same source must not require a larger input budget.
        refinement = None
        if self.config.evidence_refine_max_attempts > 0:
            refinement = {
                'attempt': 2, 'max_attempts': 2,
                'validation_errors': [
                    {'segment_id': s['segment_id'], 'code': 'invalid_note',
                     'message': _INVALID_NOTE_FEEDBACK} for s in segments],
            }
        request = self._request(query, segments, per_note_tokens, refinement=refinement)
        return self._fits_input(request, reserve_tokens=reserve_tokens)

    @staticmethod
    def _reference(segment):
        return {key: segment[key] for key in ('segment_id', 'chunk_id', 'source', 'start', 'end')}

    def _segments(self, query, originals, result_id):
        """Partition text without gaps/overlap; bounds refer to original chars."""
        segments, invalid, cannot_fit = [], False, False
        if not isinstance(originals, list):
            return [], True, False
        for index, original in enumerate(originals, 1):
            self.state.check()
            if not isinstance(original, dict) or not isinstance(original.get('text'), str):
                invalid = True
                # Keep an addressable placeholder for the malformed original.
                segments.append({'segment_id': f'{result_id}:{index}:0:0',
                    'chunk_id': str(index), 'source': 'unknown', 'start': 0, 'end': 0, 'text': ''})
                continue
            text = original['text']
            source = original.get('source') or 'unknown'
            chunk_id = original.get('chunk_id') or str(index)
            if not isinstance(source, str) or not isinstance(chunk_id, (str, int)):
                invalid = True
                source, chunk_id = 'unknown', str(index)
            def piece(start, end):
                return {'segment_id': f'{result_id}:{index}:{start}:{end}',
                    'chunk_id': str(chunk_id), 'source': source, 'start': start, 'end': end,
                    'text': text[start:end]}
            if not exact_quote_candidates(text, min(160, self.config.evidence_quote_max_chars)):
                invalid = True
                segments.append(piece(0, len(text)))
                continue
            start = 0
            while start < len(text):
                self.state.check()
                whole = piece(start, len(text))
                if not exact_quote_candidates(whole['text'], min(160, self.config.evidence_quote_max_chars)):
                    invalid = True
                    segments.append(whole)
                    break
                # The per-note allowance is assigned after partitioning;
                # reserve room for its numeric representation.
                if self._fits_batch(query, [whole], reserve_tokens=32):
                    segments.append(whole)
                    break
                lo, hi, best = start + 1, len(text) - 1, start
                while lo <= hi:
                    middle = (lo + hi) // 2
                    if self._fits_batch(query, [piece(start, middle)], reserve_tokens=32):
                        best, lo = middle, middle + 1
                    else:
                        hi = middle - 1
                if best == start:
                    # Do not drop an oversized query/source label or trailing char.
                    segments.append(whole)
                    cannot_fit = True
                    break
                segments.append(piece(start, best))
                start = best
        return segments, invalid, cannot_fit

    def _capacity_reason(self, request):
        self.state.check()  # Stop/deadline must never become a successful answer.
        if getattr(self.state, 'durable', False):
            # The durable adapter understands receipt identity. Cached work
            # must replay even when there is no budget left for fresh calls.
            return self.state.evidence_capacity(request,
                reserve_calls=self.config.evidence_reserve_calls,
                reserve_seconds=self.config.evidence_reserve_seconds,
                name='generate_evidence_json' if callable(getattr(self.model, 'generate_evidence_json', None))
                else 'generate_json')
        state, root = self.state, self.state._root or self.state
        reserve = self.config.evidence_reserve_calls
        with root._lock:
            if state.max_calls - state.calls <= reserve:
                return 'call_budget'
            root_reserve = max(reserve, root._reserve_calls if state is not root else 0)
            if root.max_calls - root.calls <= root_reserve:
                return 'call_budget'
        remaining = min(state.started + state.timeout_seconds, root.started + root.timeout_seconds) - time.monotonic()
        if remaining <= self.config.evidence_reserve_seconds:
            return 'time_budget'
        return None

    def _canonical_quote(self, source, quote):
        """Recover only a unique whitespace-equivalent span, never rewrite facts."""
        if quote in source:
            return quote
        # Each non-whitespace character retains its exact original range.
        # Non-whitespace characters, including case, numbers and punctuation,
        # are untouched. Matching never crosses the assigned source segment.
        # Ignore whitespace only to LOCATE the span; return original source
        # characters, including every original internal space and newline.
        characters = list(re.finditer(r'\S', source))
        normalized = ''.join(match[0] for match in characters)
        needle = re.sub(r'\s+', '', quote)
        start = normalized.find(needle)
        if start < 0 or normalized.find(needle, start + 1) >= 0:
            raise ValueError('Missing or ambiguous original quote')
        recovered = source[characters[start].start():characters[start + len(needle) - 1].end()]
        if len(recovered) > self.config.evidence_quote_max_chars:
            raise ValueError('Recovered quote exceeds character budget')
        return recovered

    def _validate(self, value, assigned):
        if not isinstance(value, dict) or set(value) != {'notes'} or not isinstance(value['notes'], list):
            raise ValueError('Invalid evidence batch envelope')
        if len(value['notes']) != len(assigned):
            raise ValueError('Incomplete evidence batch')
        expected = {piece['segment_id']: piece for piece in assigned}
        by_id = {}
        for note in value['notes']:
            if not isinstance(note, dict) or set(note) != {'segment_id', 'summary', 'quote'}:
                raise ValueError('Invalid evidence note')
            identifier = note['segment_id']
            if not isinstance(identifier, str) or identifier not in expected or identifier in by_id:
                raise ValueError('Unassigned or duplicate evidence segment')
            summary, quote = note['summary'], note['quote']
            if (not isinstance(summary, str) or not summary.strip()
                    or len(summary) > self.config.evidence_note_max_chars
                    or not isinstance(quote, str) or not quote.strip()
                    or len(quote) > self.config.evidence_quote_max_chars):
                raise ValueError('Invalid summary or ungrounded quote')
            quote = self._canonical_quote(expected[identifier]['text'], quote)
            by_id[identifier] = {**self._reference(expected[identifier]), 'summary': summary, 'quote': quote}
        return [by_id[piece['segment_id']] for piece in assigned]

    def _read_batch(self, request):
        call = getattr(self.model, 'generate_evidence_json', None)
        if not callable(call):
            return self.model.generate_json(**request)
        outcome = call(**request)
        if outcome['ok']:
            return outcome['value']
        error = outcome['error']
        raise ModelProviderError(error['code'], retryable=error['retryable'], status_code=error['status_code'])

    def _validate_partial(self, value, assigned):
        """Keep independently verified notes, repair only absent/invalid IDs."""
        if not isinstance(value, dict) or set(value) != {'notes'} or not isinstance(value['notes'], list):
            return [], [{'code': 'invalid_envelope', 'message': 'Return only the assigned notes array.'}]
        expected = {s['segment_id']: s for s in assigned}
        # Unassigned/malformed rows cannot contribute coverage, but must not
        # discard an independently valid note for a real assigned segment.
        rows = [n for n in value['notes'] if isinstance(n, dict)
                and isinstance(n.get('segment_id'), str) and n['segment_id'] in expected]
        counts = Counter(n['segment_id'] for n in rows)
        by_id = {note['segment_id']: note for note in rows}
        accepted, issues = [], []
        for segment in assigned:
            identity = segment['segment_id']
            if counts[identity] != 1:
                issues.append({'segment_id': identity,
                               'code': 'missing_note' if not counts[identity] else 'duplicate_note'})
                continue
            try:
                accepted.extend(self._validate({'notes': [by_id[identity]]}, [segment]))
            except (ValueError, TypeError, KeyError):
                issues.append({'segment_id': identity, 'code': 'invalid_note',
                               'message': _INVALID_NOTE_FEEDBACK})
        return accepted, issues

    def process(self, query, originals, result_id):
        self.state.check()
        segments, invalid, cannot_fit = self._segments(query, originals, result_id)
        completed, batches, attempts, refinements, reason = {}, 0, 0, 0, 'complete'
        exhausted_refines = None
        max_refines = min(2, max(0, self.config.evidence_refine_max_attempts))

        def ordered_notes():
            return [completed[s['segment_id']] for s in segments if s['segment_id'] in completed]

        def result():
            message = _MESSAGES.get(reason)
            if message is None and reason.startswith('provider_'):
                message = str(ModelProviderError(reason.removeprefix('provider_'))) + '该批证据未完成处理。'
            if exhausted_refines is not None:
                message = f'该批已额外修复 {exhausted_refines} 次，仍未完成。' + message
            return {
                'status': 'complete' if reason == 'complete' else 'partial',
                'result_id': result_id, 'total_segments': len(segments),
                'processed_segments': len(completed), 'batches': batches,
                'attempts': attempts, 'refinement_attempts': refinements,
                'reason': reason, 'message': message, 'notes': ordered_notes(),
                'remaining_refs': [self._reference(s) for s in segments if s['segment_id'] not in completed],
            }

        if invalid or cannot_fit:
            reason = 'invalid_evidence' if invalid else 'input_budget'
            return result()
        if not segments:
            return result()
        metadata_tokens = count_tokens(_json([self._reference(s) for s in segments]))
        if metadata_tokens >= self.notes_limit:
            reason = 'notes_budget'
            return result()
        per_note_tokens = (self.notes_limit - metadata_tokens) // len(segments)
        while len(completed) < len(segments):
            if batches >= self.config.evidence_max_batches:
                reason = 'batch_limit'
                break
            assigned = []
            remaining = [s for s in segments if s['segment_id'] not in completed]
            for segment in remaining[:self.config.evidence_max_batch_items]:
                candidate = [*assigned, segment]
                if not self._fits_batch(query, candidate, per_note_tokens):
                    break
                assigned = candidate
            if not assigned:
                reason = 'input_budget'
                break
            pending, feedback = assigned, []
            for attempt in range(max_refines + 1):
                refinement = ({'attempt': attempt, 'max_attempts': max_refines,
                               'validation_errors': feedback} if attempt else None)
                request = self._request(query, pending, per_note_tokens, refinement=refinement)
                if not self._fits_input(request):
                    reason = 'input_budget'
                    break
                reason = self._capacity_reason(request)
                if reason:
                    break
                if not attempt:
                    batches += 1
                attempts += 1
                refinements += bool(attempt)
                if attempt:
                    self.state.emit('evidence.refinement_started', result_id=result_id, batch=batches,
                                    attempt=attempt, max_attempts=max_refines, pending_segments=len(pending),
                                    processed_segments=len(completed), total_segments=len(segments))
                retryable = True
                try:
                    value = self._read_batch(request)
                    self.state.check()
                    batch_notes, feedback = self._validate_partial(value, pending)
                except RunControlError:
                    raise
                except ModelProviderError as exc:
                    batch_notes = []
                    reason = 'provider_' + exc.code if exc.code != 'provider_error' else 'provider_error'
                    feedback = [{'code': exc.code, 'message': 'The previous provider call failed; process the assigned segments.'}]
                    retryable = exc.code not in _NO_REFINE and (exc.retryable or exc.code == 'invalid_response')
                except (ValueError, TypeError, KeyError):
                    batch_notes, feedback = [], [{'code': 'invalid_envelope'}]
                    reason = 'invalid_batch'
                if count_tokens(_json([*ordered_notes(), *batch_notes])) > self.notes_limit:
                    reason = 'notes_budget'
                    break
                for note in batch_notes:
                    completed[note['segment_id']] = note
                pending = [s for s in pending if s['segment_id'] not in completed]
                if pending and not reason:
                    reason = 'invalid_batch'
                if not pending:
                    reason = 'complete'
                publish = getattr(self.state, 'record_evidence_progress', None)
                if callable(publish):
                    publish(result_id, {**result(), 'status': 'processing'})
                if not pending or not retryable:
                    break
                if attempt == max_refines:
                    exhausted_refines = attempt
            if pending:
                break
        return result()
