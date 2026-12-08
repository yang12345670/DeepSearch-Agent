"""Code-owned memory admission; model confidence is never a trust signal."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import time
from typing import Any

from app.harness.memory.category_registry import (
    CATEGORIES, SCOPES, SECRET, as_dict, dedupe, direct_statement,
    identity, independent_task, literal_value, safe_clauses, valid_value,
)


def accepted_complete(report):
    """Only an explicit successful final report can attest the task outcome."""
    return (isinstance(report, dict) and report.get('status') == 'complete'
            and isinstance(report.get('checks'), list) and isinstance(report.get('gaps'), list)
            and not report['gaps'] and all(isinstance(check, dict) and (check.get('required', True) is False or check.get('status') == 'passed')
                                          for check in report['checks']))


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    status: str
    reason: str
    patch: dict = field(default_factory=dict)

    @property
    def accepted(self):
        return self.allowed


class Admission:
    def __init__(self, config=None):
        if config is None:
            from app.config import settings
            config = settings
        self.config = config

    def evaluate(self, patch, evidence, current=None, config=None, *, existing=None, now=None):
        c = config or self.config
        p = as_dict(patch)
        current = as_dict(current) if current is not None else None
        now = time.time() if now is None else now
        deny = lambda reason: AdmissionDecision(False, 'candidate', reason)
        category, key = p.get('category'), p.get('key')
        if SECRET.search(__import__('json').dumps(p, ensure_ascii=False, default=str)):
            return deny('Credential-bearing proposal excluded')
        if category not in CATEGORIES or p.get('scope', 'global') not in SCOPES:
            return deny('Unknown category or scope')
        if not valid_value(category, key, p.get('value')):
            return deny('Invalid typed fact value')
        if not isinstance(p.get('subject_id', 'general'), str) or not p.get('subject_id', 'general'):
            return deny('Missing subject identity')
        for name in ('valid_from', 'valid_to'):
            if p.get(name) is not None and (type(p[name]) not in (int, float) or not math.isfinite(p[name])):
                return deny('Invalid validity timestamp')
        if p.get('valid_from') is not None and p.get('valid_to') is not None and p['valid_to'] < p['valid_from']:
            return deny('Invalid validity interval')
        # Evidence arguments are trusted originals from an owner-bound batch, not model objects.
        originals = {s['id']: s for raw in evidence if (s := as_dict(raw)).get('id')}
        refs = p.get('evidence')
        if not isinstance(refs, list) or not refs:
            return deny('No original evidence')
        resolved = []
        for ref in refs:
            if isinstance(ref, str):
                source = originals.get(ref)
                quote = source.get('quote') if source else None
            else:
                ref = as_dict(ref)
                source = originals.get(ref.get('id'))
                quote = ref.get('quote')
            if source is None or source.get('kind') not in ('user', 'tool', 'archive'):
                return deny('Unknown or disallowed evidence source')
            if not isinstance(quote, str) or not quote.strip() or quote not in source.get('quote', ''):
                return deny('Quote does not occur in original source')
            if SECRET.search(source.get('quote', '')):
                return deny('Credential-bearing source excluded')
            if type(source.get('observed_at')) not in (int, float) or not math.isfinite(source['observed_at']) or source['observed_at'] <= 0:
                return deny('Missing source time')
            if category in ('preferences', 'background', 'interests', 'projects') and source['kind'] != 'user':
                return deny('External material cannot become a user statement')
            # Preserve the full original span so substring quotes cannot discard negation.
            resolved.append(dict(source))
        resolved = dedupe(resolved)
        meta = dict(p.get('metadata') or {})
        # These fields are service-owned, not suggestions the model may assert.
        for unsafe in ('confirmed', 'user_confirmed', 'user_locked', 'source', 'op_id', 'support_ratio', 'support_count', 'task_count', 'as_of', 'historical', 'sources'):
            meta.pop(unsafe, None)
        p.pop('user_locked', None)
        p['evidence'] = resolved
        p['metadata'] = meta
        user_sources = [s for s in resolved if s['kind'] == 'user']
        if category in ('background', 'projects'):
            if not any(safe_clauses(s['quote']) for s in user_sources):
                return deny('No eligible direct user evidence')
            direct = any(direct_statement(category, p['value'], s['quote'], p.get('subject_id', 'general')) for s in user_sources)
            meta['explicit'] = direct
            p['origin'] = 'explicit_user' if direct else 'inferred'
            status = 'active' if direct else 'candidate'
            reason = 'Direct self-reported fact' if direct else 'Unverified inference retained as candidate'
        elif category == 'preferences':
            from app.harness.memory.profile import _safe_clauses, _model_value_is_grounded
            from app.harness.memory.preference_scope import statement_scope
            supporters, opponents, direct = [], [], False
            for source in user_sources:
                clauses = _safe_clauses(source['quote'], durable_only=False)
                matches = [q for q in clauses if statement_scope(q) == p.get('scope', 'global') and _model_value_is_grounded(key, p['value'], q)]
                if matches:
                    supporters.append(dict(source, support=True))
                    direct |= any(_model_value_is_grounded(key, p['value'], q) and statement_scope(q) == p.get('scope', 'global') for q in _safe_clauses(source['quote']))
                elif source.get('support') is False:
                    opponents.append(source)
                else:
                    from app.harness.memory.profile import _stated_values
                    if any(key in _stated_values(q) and statement_scope(q) == p.get('scope','global') for q in clauses):
                        opponents.append(dict(source, support=False))
            if not supporters:
                return deny('No grounded preference signal')
            p['evidence'] = dedupe(supporters + opponents)
            meta['explicit'] = direct
            p['origin'] = 'explicit_user' if direct else 'inferred'
            status, reason = ('active', 'Explicit durable user preference') if direct else self._inference(p, now, c)
        elif category == 'interests':
            grounded = [s for s in user_sources if any(literal_value(p['value'], clause) for clause in safe_clauses(s['quote']))]
            if not grounded:
                return deny('No grounded user interest evidence')
            p['evidence'] = [dict(s, support=not bool(re.search(r'不关注|不研究|不感兴趣|\b(?:not interested|do not research|don.t research|no longer interested)\b', s['quote'], re.I))) for s in grounded]
            # Explicit research_focus always stays one typed preferences record.
            if key == 'research_focus':
                return deny('research_focus belongs to the preferences authority')
            meta['explicit'] = False
            p['origin'] = 'inferred'
            status, reason = self._inference(p, now, c)
        elif category == 'research':
            archive = meta.pop('_archive', None)
            if not isinstance(archive, dict) or not archive.get('citations') or archive.get('status') not in ('complete', 'completed', 'partial', 'partially_completed', 'succeeded', 'success'):
                return deny('Historical summary requires a completed sourced archive')
            if not any(s['kind'] == 'archive' for s in resolved) or not archive.get('run_id') or any(s.get('run_id') != archive['run_id'] for s in resolved):
                return deny('Historical summary must reference its original archived run')
            if archive.get('answer') is not None and not any(s['kind'] == 'archive' and s['quote'] == archive['answer'] for s in resolved):
                return deny('Archived answer does not match original result')
            claim = str(p['value']) + ' ' + str(p.get('content', ''))
            source_text = ' '.join(s['quote'] for s in resolved) + ' ' + str(archive.get('period_end_year', '')) + ' ' + str(archive.get('reporting_period', ''))
            numeric_tokens = lambda text: set(re.findall(r'(?<![\d])[-+]?\d+(?:\.\d+)?', re.sub(r'(?<=\d),(?=\d)', '', text)))
            if not numeric_tokens(claim).issubset(numeric_tokens(source_text)):
                return deny('Summary introduces numerical claims absent from original evidence')
            meta['externally_verified'] = False
            stamp = archive.get('created_at') or max(s['observed_at'] for s in resolved)
            meta.update(as_of=stamp, historical=True, sources=archive['citations'], archive_id=archive.get('id') or archive.get('archive_id'),
                        run_id=archive.get('run_id'), research_status=archive['status'])
            for name in ('ticker', 'company', 'period_end_year', 'reporting_period'):
                if archive.get(name) is not None:
                    meta[name] = archive[name]
            accepted = archive.get('status') in ('complete', 'completed', 'succeeded', 'success') and accepted_complete(archive.get('acceptance'))
            meta['acceptance'] = archive.get('acceptance')
            meta['task_verified'] = accepted
            p['origin'], status, reason = ('tool_evidence', 'active', 'Dated accepted historical archive summary with original sources') if accepted else ('tool_evidence', 'candidate', 'Partial or unverified historical archive; preserve gaps without promoting completion')
        else:
            # A correction is useful candidate evidence; successful tool execution is not a task outcome.
            if user_sources and not any(s['kind'] in ('tool', 'archive') for s in resolved) and all(re.search(r'^I have .+ years? of .+ experience|^我(?:有|拥有).+经验', s['quote'], re.I) for s in user_sources):
                return deny('Self-reported work experience belongs to background')
            fields = ('conditions', 'action', 'result', 'limitations')
            if not all(isinstance(meta.get(name), str) and meta[name].strip() for name in fields):
                return deny('Experience needs conditions, action, result and limitations')
            outcomes = {independent_task(s) for s in resolved if s.get('verified') is True and (s.get('task_acceptance') == 'complete' or (s['kind'] == 'tool' and s.get('task_acceptance') is None)) and s.get('support') is not False and s['kind'] in ('tool', 'archive')}
            outcomes.discard(None)
            negatives = any(s.get('support') is False or (s['kind'] == 'user' and re.search(r'不对|错误|失败|无效|\b(?:wrong|incorrect|failed|did not work|does not work|didn.t work)\b', s['quote'], re.I)) for s in resolved)
            if negatives:
                p['evidence'] = [dict(s, support=False) if s['kind'] == 'user' and re.search(r'不对|错误|失败|无效|\b(?:wrong|incorrect|failed|did not work|does not work|didn.t work)\b', s['quote'], re.I) else s for s in resolved]
            status = 'active' if len(outcomes) >= c.memory_experience_min_outcomes and not negatives else 'candidate'
            meta.update(verified_outcomes=len(outcomes), explicit=False)
            p['origin'] = 'tool_evidence' if status == 'active' else 'inferred'
            reason = 'Independent verified outcomes' if status == 'active' else 'Needs independent verified outcomes without counterexamples'
        if current:
            if identity(current) != identity(p):
                return deny('Target fact identity mismatch')
            if current.get('status') == 'deleted':
                source_new = max(s['observed_at'] for s in resolved) > current.get('updated_at', float('inf'))
                remember = meta.get('explicit') and source_new and any(re.search(r'重新记住|\bremember\b', s['quote'], re.I) for s in user_sources)
                if not remember:
                    return deny('Deleted fact suppresses old evidence replay')
                meta['remember'] = True
            conflict = current.get('value') != p['value']
            authoritative = current.get('user_locked') or current.get('origin') in ('user_edit', 'explicit_user')
            if conflict and authoritative and not meta.get('explicit'):
                status, reason = 'disputed', 'Inference conflicts with a user-authoritative value'
                p['op'] = 'create'
                p.pop('item_id', None)
                meta['conflicts_with'] = current.get('id')
            elif conflict and category in ('background', 'projects') and not meta.get('explicit'):
                status, reason = 'disputed', 'Contradictory facts need time or scope clarification'
            elif current.get('user_locked') and not meta.get('explicit'):
                return deny('User-locked record is not automatically rewritten')
            elif conflict and category == 'background' and meta.get('explicit') and not (p.get('valid_from') or p.get('valid_to')):
                # A new self-description is not enough to erase an incompatible past self-description.
                status, reason = 'disputed', 'Conflicting self-descriptions need applicability dates'
                p['op'] = 'create'
                p.pop('item_id', None)
                meta['conflicts_with'] = current.get('id')
        if p.get('valid_to') is not None and p['valid_to'] <= now:
            status, reason = 'inactive', 'Explicit validity has expired'
        p['status'] = status
        meta['reason'] = reason
        return AdmissionDecision(True, status, reason, p)

    def _inference(self, patch, now, config):
        recent = [s for s in patch['evidence'] if s['kind'] == 'user' and 0 <= now - s['observed_at'] <= config.memory_inference_window_days * 86400]
        recent = dedupe(recent)
        supporters = [s for s in recent if s.get('support') is not False]
        tasks = {independent_task(s) for s in supporters}
        tasks.discard(None)
        ratio = len(supporters) / len(recent) if recent else 0.
        patch['metadata'].update(support_count=len(supporters), evidence_count=len(recent), task_count=len(tasks), support_ratio=ratio)
        enough = len(supporters) >= config.memory_inference_min_messages and len(tasks) >= config.memory_inference_min_tasks and ratio >= config.memory_inference_support_ratio
        if not recent:
            return 'inactive', 'Inference evidence window expired'
        return ('active', 'Repeated independent user evidence meets support policy') if enough else ('candidate', 'Insufficient independent user evidence')
