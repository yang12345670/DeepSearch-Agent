"""Incremental source-bound six-category proposals; this layer performs no writes."""
from __future__ import annotations

import hashlib
import json
import re
import time

from app.harness.memory.admission import Admission
from app.harness.memory.category_registry import CATEGORIES, SECRET, TEMPORARY, as_dict, dedupe, identity, project_entity, safe_clauses


class ConsolidationBudgetExceeded(ValueError):
    def __init__(self, evidence_ids, max_input_tokens):
        super().__init__('Memory evidence exceeds configured input budget; shard original evidence cursor')
        self.evidence_ids = evidence_ids
        self.max_input_tokens = max_input_tokens


PATCH_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'properties': {'patches': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'op': {'type': 'string', 'enum': ['create', 'revise', 'supersede', 'no_change']},
            'item_id': {'type': ['string', 'null']},
            'category': {'type': 'string', 'enum': list(CATEGORIES)},
            'scope': {'type': 'string', 'enum': ['global', 'financial_analysis', 'company_research', 'concept_explanation']},
            'subject_id': {'type': 'string'}, 'key': {'type': 'string'},
            'value': {'type': ['string', 'integer', 'number', 'object', 'array']},
            'content': {'type': 'string'}, 'title': {'type': 'string'},
            'evidence': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                         'properties': {'id': {'type': 'string'}, 'quote': {'type': 'string'}}, 'required': ['id', 'quote']}},
            'metadata': {'type': 'object', 'properties': {
                name: {'type': 'string'} for name in ('reason', 'conditions', 'action', 'result', 'limitations')}, 'additionalProperties': False},
            'valid_from': {'type': ['number', 'null']}, 'valid_to': {'type': ['number', 'null']},
        }, 'required': ['op', 'category', 'scope', 'subject_id', 'key', 'value', 'content', 'evidence'],
    }}}, 'required': ['patches'],
}


class Consolidator:
    def __init__(self, config=None):
        if config is None:
            from app.config import settings
            config = settings
        self.config = config
        self.admission = Admission(config)

    def propose(self, batch: dict, existing: list, model=None) -> list[dict]:
        if not isinstance(batch, dict) or not isinstance(batch.get('owner'), str) or not batch['owner']:
            raise ValueError('An owner-validated evidence batch is required')
        now = batch.get('now', time.time())
        disabled = set(batch.get('disabled_categories') or [])
        for category, state in (batch.get('policy') or {}).items():
            if isinstance(state, dict) and state.get('enabled') is False:
                disabled.add(category)
        if '*' in disabled or len(disabled.intersection(CATEGORIES)) == len(CATEGORIES):
            return []
        sources = []
        for raw in batch.get('evidence', []):
            s = as_dict(raw)
            if s.get('kind') not in ('user', 'tool', 'archive') or not isinstance(s.get('quote'), str) or not s.get('id'):
                continue
            if SECRET.search(s['quote']):
                continue
            if s.get('owner') not in (None, batch['owner']) or s.get('user_id') not in (None, batch['owner']):
                raise ValueError('Evidence batch contains a different owner')
            if s['kind'] == 'user' and (TEMPORARY.search(s['quote']) or not safe_clauses(s['quote'])):
                continue
            sources.append(s)
        sources = dedupe(sources)
        if not sources:
            return []
        old = [as_dict(item) for item in existing]
        if any(item.get('user_id') not in (None, batch['owner']) for item in old):
            raise ValueError('Existing memories belong to a different owner')
        fast = self._preferences(sources) if 'preferences' not in disabled else []
        proposals = list(fast) + self._natural(sources, disabled)
        if model is not None and self._has_signal(sources, disabled):
            proposals.extend(self._model_propose(batch, sources, old, model))
        # Opposite field choices reduce the support of previous inferred values.
        for current in old:
            if current.get('category') == 'preferences' and current.get('origin') == 'inferred' and current.get('status') not in ('deleted', 'inactive', 'superseded'):
                if any(identity(p) == identity(current) for p in fast):
                    proposals.append({**current, 'op': 'revise', 'item_id': current.get('id'),
                                      'evidence': [s for s in sources if s['kind'] == 'user']})
        accepted, seen = [], set()
        originals = {s['id']: s for s in sources}
        for current in old:
            for raw in current.get('evidence', []):
                s = as_dict(raw)
                if s.get('id') and not SECRET.search(s.get('quote', '')):
                    originals.setdefault(s['id'], s)
        for raw in proposals:
            if not isinstance(raw, dict) or raw.get('op', 'create').lower() == 'no_change':
                continue
            p = dict(raw)
            p['op'] = p.get('op', 'create').lower()
            if p['op'] not in ('create', 'revise', 'supersede') or p.get('category') in disabled:
                continue
            p.setdefault('scope', 'global'); p.setdefault('subject_id', 'general')
            if p.get('category') in ('preferences', 'background'):
                p['subject_id'] = 'general'
            # A forgotten fact cannot be revived by asking the model to rename
            # its key. Old original sources remain suppressed for that category.
            ref_ids = {(ref if isinstance(ref, str) else ref.get('id')) for ref in p.get('evidence', []) if isinstance(ref, (dict, str))}
            forgotten = next((x for x in old if x.get('status') == 'deleted' and x.get('category') == p.get('category') and
                              (x.get('value') == p.get('value') or ref_ids.intersection(as_dict(e).get('id') for e in x.get('evidence', [])))), None)
            if forgotten:
                renewed = any(s['kind'] == 'user' and s['id'] in ref_ids and s.get('observed_at', 0) > forgotten.get('updated_at', float('inf')) and re.search(r'重新记住|\bremember\b', s['quote'], re.I) for s in sources)
                if not renewed:
                    continue
                for field in ('key', 'scope', 'subject_id'):
                    p[field] = forgotten.get(field, p.get(field))
            if p.get('category') == 'interests' and p.get('key') == 'research_focus':
                p['category'] = 'preferences'
            if p.get('category') == 'interests':
                ids = {(ref if isinstance(ref, str) else ref.get('id')) for ref in p.get('evidence', []) if isinstance(ref, (dict, str))}
                duplicate_focus = any(f['key'] == 'research_focus' and ids.intersection(ref['id'] for ref in f['evidence']) and
                                      (str(p.get('value', '')).casefold() in str(f['value']).casefold() or str(f['value']).casefold() in str(p.get('value', '')).casefold()) for f in fast)
                if duplicate_focus:
                    continue
            meta = p.get('metadata') if isinstance(p.get('metadata'), dict) else {}
            p['metadata'] = {k: v for k, v in meta.items() if k in ('reason', 'conditions', 'action', 'result', 'limitations')}
            p = {k: v for k, v in p.items() if k in ('op', 'item_id', 'category', 'scope', 'subject_id', 'key', 'value', 'content', 'title', 'evidence', 'metadata', 'valid_from', 'valid_to')}
            if p.get('category') == 'projects':
                referenced_ids = {(ref if isinstance(ref, str) else ref.get('id')) for ref in p.get('evidence', []) if isinstance(ref, (str, dict))}
                names = {project_entity(source['quote']) for source in sources if source['kind'] == 'user' and source['id'] in referenced_ids}
                names.discard(None)
                if len(names) == 1:
                    p['subject_id'] = next(iter(names))
            if p.get('category') == 'research':
                referenced = [(ref if isinstance(ref, str) else ref.get('id')) for ref in p.get('evidence', []) if isinstance(ref, (dict, str))]
                runs = {originals[source_id].get('run_id') for source_id in referenced if source_id in originals}
                p['metadata']['_archive'] = self._archive(batch, next(iter(runs))) if len(runs) == 1 else None
                archive = p['metadata']['_archive']
                if archive:
                    archive_subject = archive.get('id') or archive.get('archive_id') or archive.get('run_id')
                    p['subject_id'] = 'archive-' + hashlib.sha256(str(archive_subject).encode()).hexdigest()[:24]
            elif p.get('category') == 'interests':
                same = next((x for x in old if x.get('category') == 'interests' and x.get('key') == p.get('key') and x.get('scope', 'global') == p['scope'] and x.get('value') == p.get('value')), None)
                if same:
                    p['subject_id'] = same.get('subject_id', 'general')
                else:
                    topic = json.dumps(p.get('value'), ensure_ascii=False, sort_keys=True)
                    p['subject_id'] = 'topic-' + hashlib.sha256(topic.encode()).hexdigest()[:24]
            ident = identity(p)
            marker = ident + (json.dumps(p.get('value'), sort_keys=True, ensure_ascii=False),)
            if marker in seen:
                continue
            matches = [item for item in old if identity(item) == ident]
            current = next((item for item in matches if item.get('value') == p.get('value')), None)
            if current is None:
                current = next((item for item in matches if item.get('status') == 'deleted'), None)
            if current is None:
                current = next((item for item in matches if item.get('status') == 'active'), None)
            target = p.get('item_id')
            if target and (current is None or target != current.get('id')):
                continue
            new_refs = list(p.get('evidence') or [])
            source_ids = {s['id'] for s in sources}
            if not any((ref if isinstance(ref, str) else ref.get('id')) in source_ids for ref in new_refs if isinstance(ref, (dict, str))):
                continue
            if current is not None:
                current_ids = {(ref if isinstance(ref, str) else ref.get('id')) for ref in new_refs if isinstance(ref, (dict, str))}
                new_refs.extend(as_dict(raw_source) for raw_source in current.get('evidence', []) if as_dict(raw_source).get('id') not in current_ids)
                p['op'], p['item_id'] = 'revise', current.get('id')
            p['evidence'] = new_refs
            decision = self.admission.evaluate(p, list(originals.values()), current, existing=old, now=now)
            if not decision.allowed:
                continue
            p = decision.patch
            p['policy_epochs'] = dict(batch.get('policy_epochs') or {})
            if p['category'] in ('background', 'projects', 'preferences', 'interests'):
                p['content'] = f"{p['key']}: {p['value']}"
            p.setdefault('title', p['key'])
            stable = json.dumps([batch.get('job_id'), ident, p['value'], sorted(s['id'] for s in p['evidence'])], ensure_ascii=False, sort_keys=True)
            p['metadata']['op_id'] = 'consolidate-' + hashlib.sha256(stable.encode()).hexdigest()
            p['metadata']['source_watermarks'] = {s['session_id']: max(t.get('message_id') or 0 for t in p['evidence'] if t.get('session_id') == s['session_id']) for s in p['evidence'] if s.get('session_id')}
            accepted.append(p); seen.add(marker)
        return accepted

    @staticmethod
    def _archive(batch, run_id=None):
        archives = list(batch.get('archives') or [])
        for key in ('archive', 'archive_payload'):
            if isinstance(batch.get(key), dict):
                archives.append(batch[key])
        archive = next((a for a in reversed(archives) if isinstance(a, dict) and (run_id is None or a.get('run_id') == run_id)), None)
        if archive is None:
            return None
        # Raw answer/query/tool output are already original evidence. Copying
        # them here bypasses source secrecy filters and defeats batch sharding.
        allowed = ('id', 'archive_id', 'run_id', 'skill_id', 'status', 'created_at',
                   'as_of', 'ticker', 'company', 'period_end_year', 'reporting_period', 'acceptance')
        result = {k: archive[k] for k in allowed if k in archive and not SECRET.search(json.dumps(archive[k], ensure_ascii=False))}
        params = archive.get('parameters') or {}
        for name in ('ticker', 'company', 'period_end_year', 'reporting_period'):
            if name not in result and isinstance(params, dict) and name in params and not SECRET.search(json.dumps(params[name], ensure_ascii=False)):
                result[name] = params[name]
        result['citations'] = [cite for cite in archive.get('citations', []) if not SECRET.search(json.dumps(cite, ensure_ascii=False))]
        return result

    def _preferences(self, sources):
        from app.harness.memory.profile import _safe_clauses, _stated_values
        from app.harness.memory.preference_scope import statement_scope
        found = {}
        for s in sources:
            if s['kind'] != 'user':
                continue
            for clause in _safe_clauses(s['quote'], durable_only=False):
                scope = statement_scope(clause)
                if scope is None:
                    continue
                for key, value in _stated_values(clause).items():
                    ident = (scope, key, json.dumps(value, ensure_ascii=False))
                    p = found.setdefault(ident, dict(op='create', category='preferences', scope=scope, subject_id='general', key=key, value=value, content=f'{key}: {value}', evidence=[]))
                    p['evidence'].append(dict(id=s['id'], quote=s['quote']))
        return list(found.values())

    @staticmethod
    def _natural(sources, disabled):
        proposals = []
        for source in sources:
            if 'experience' not in disabled:
                check = re.search(r'(?:The |A )?([\w -]+? check) found (.+?)[.!。]?$', source['quote'], re.I)
                correction = source['kind'] == 'user' and re.search(r'(?:previous analysis mixed|compare like periods|期间不一致|纠正|分析有误)', source['quote'], re.I)
                if check and source['kind'] in ('tool', 'archive'):
                    name = check.group(1).strip()
                    refs = [dict(id=source['id'], quote=source['quote'])]
                    refs.extend(dict(id=other['id'], quote=other['quote']) for other in sources if other['kind'] == 'user' and name.casefold() in other['quote'].casefold() and re.search(r'wrong|incorrect|failed|不对|错误|失败', other['quote'], re.I))
                    proposals.append(dict(op='create', category='experience', scope='global', subject_id='general', key=re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-'),
                                          value=name, content=source['quote'], evidence=refs,
                                          metadata=dict(conditions=name, action=name, result=check.group(2).rstrip('.!。'), limitations='Only the cited original outcomes; verification and independence are evaluated separately')))
                elif correction:
                    proposals.append(dict(op='create', category='experience', scope='global', subject_id='general', key='feedback-' + hashlib.sha256(source['id'].encode()).hexdigest()[:24],
                                          value=source['quote'], content=source['quote'], evidence=[dict(id=source['id'], quote=source['quote'])],
                                          metadata=dict(conditions='The cited analysis and user correction only', action=source['quote'], result='User correction; outcome not independently verified', limitations='A single feedback event is not generalized experience')))
            if source['kind'] != 'user':
                continue
            for clause in safe_clauses(source['quote']):
                text = clause.rstrip('。.!！;；')
                facts = []
                if 'background' not in disabled:
                    for pattern, key in ((r'^我熟悉(.+)', 'knowledge'),
                                         (r'^I have (.+? years? of .+? experience)$', 'work_experience'),
                                         (r'^我(?:有|拥有)(.+?经验)$', 'work_experience')):
                        match = re.match(pattern, text, re.I)
                        if match:
                            facts.append(('background', key, match.group(1), 'general'))
                if 'interests' not in disabled:
                    match = re.match(r'^(?:(?:Please\s+)?research\s+|(?:请)?研究(?:一下)?)(.+)', text, re.I)
                    if match:
                        topic = re.sub(r'\s+companies$', '', match.group(1).strip(), flags=re.I)
                        facts.append(('interests', 'topic', topic, 'general'))
                if 'projects' not in disabled:
                    entity = project_entity(clause)
                    if entity:
                        patterns = ((r'(?:deadline\s+is\s+|截止日期是)([0-9]{4}-[0-9]{2}-[0-9]{2})', 'deadline'),
                                    (r'\bgoal is to (.+)$', 'goal'),
                                    (r'\bis now in the (.+?) stage$', 'status'),
                                    (r'\bmust (.+)$', 'constraints'))
                        for pattern, key in patterns:
                            match = re.search(pattern, text, re.I)
                            if match:
                                facts.append(('projects', key, match.group(1), entity))
                for category, key, value, subject in facts:
                    proposals.append(dict(op='create', category=category, scope='global', subject_id=subject,
                                          key=key, value=value, content=f'{key}: {value}', evidence=[dict(id=source['id'], quote=source['quote'])]))
        merged = {}
        for proposal in proposals:
            marker = identity(proposal) + (json.dumps(proposal['value'], ensure_ascii=False, sort_keys=True),)
            if marker not in merged:
                merged[marker] = proposal
            else:
                merged[marker]['evidence'].extend(proposal['evidence'])
        return list(merged.values())

    @staticmethod
    def _has_signal(sources, disabled):
        patterns = {
            'background': r'\b(?:I am|I work|I have|my (?:job|role|background|occupation|experience))\b|我(?:是|在|从事|的(?:职业|工作|背景|专业)|熟悉|不了解)',
            'projects': r'\b(?:project|deadline|milestone|constraint)\b|项目|截止|长期约束',
            'interests': r'\b(?:research|study|focus|interested|analys[ei])\b|研究|关注|分析',
            'preferences': r'\b(?:prefer|default|remember|answer|respond|use|concise|detailed|tables?)\b|默认|偏好|回答|使用|表格|简短|详细',
            'experience': r'\b(?:correct|wrong|mistake|worked|failed|feedback|success|mixed|correction|misaligned|misstated|compare like)\b|纠正|错误|不对|成功|失败|正确|不一致|核对|有误',
        }
        for s in sources:
            if s['kind'] in ('archive', 'tool') and ('research' not in disabled or 'experience' not in disabled):
                return True
            if s['kind'] == 'user' and any(category not in disabled and re.search(pattern, s['quote'], re.I) for category, pattern in patterns.items()):
                return True
        return False

    def _model_propose(self, batch, sources, existing, model):
        c = self.config
        schema = json.loads(json.dumps(PATCH_SCHEMA))
        schema['properties']['patches']['maxItems'] = c.memory_consolidation_max_candidates
        context = [{k: item.get(k) for k in ('id', 'category', 'scope', 'subject_id', 'key', 'value', 'status', 'origin', 'user_locked', 'revision')}
                   for item in existing if item.get('status') not in ('deleted', 'inactive', 'superseded') and not SECRET.search(json.dumps(item.get('value'), ensure_ascii=False))]
        archives = [self._archive(batch, source.get('run_id')) for source in sources if source['kind'] == 'archive']
        payload = dict(evidence=sources, existing=context, archives=[a for a in archives if a is not None])
        prompt = c.memory_consolidation_system_prompt
        def envelope():
            return dict(system_prompt=prompt, user_message=json.dumps(payload, ensure_ascii=False), schema=schema)
        limit = min(int(c.context_window_tokens * c.memory_consolidation_input_ratio), c.context_window_tokens - int(c.context_window_tokens * c.memory_consolidation_output_ratio))
        # UTF-8 bytes upper-bound token counts, including multilingual sources.
        while context and len(json.dumps(envelope(), ensure_ascii=False).encode()) > limit:
            context.pop()
        args = envelope()
        if len(json.dumps(args, ensure_ascii=False).encode()) > limit:
            raise ConsolidationBudgetExceeded([s['id'] for s in sources], limit)
        response = model.generate_json(**args)
        if not isinstance(response, dict) or not isinstance(response.get('patches'), list):
            raise ValueError('Invalid structured memory response')
        if len(json.dumps(response, ensure_ascii=False).encode()) > int(c.context_window_tokens * c.memory_consolidation_output_ratio):
            raise ValueError('Memory model response exceeds configured output budget')
        return response['patches'][:c.memory_consolidation_max_candidates]

    def backfill(self, batches, existing, model=None):
        """Report-only historical evaluation; applying a backfill is never implicit."""
        proposals = []
        for batch in batches:
            proposals.extend(self.propose(batch, existing, model))
        return {'dry_run': True, 'proposals': proposals, 'applied': 0}
