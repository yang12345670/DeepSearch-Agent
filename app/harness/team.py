"""Bounded team scheduling, peer mailboxes and evidence handoffs within one run."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
import json
import re

from app.config import settings
from app.contracts import AgentResult, ModelProviderError, RunControlError
from app.contracts.team_workflow import TeamWorkflow
from app.harness.team_context import prepare_team_payload, TeamSynthesisResult, render_team_synthesis
from app.harness.memory.compaction import ContextOverflowError
from app.harness.team_delivery import rebase_workflow_citations, filter_narrative, narrative_is_safe, evidence_only_answer, pdf_sections


class TeamSession:
    def __init__(self, *, state, store, member_factory, root_tools, config=settings, workflow=None):
        self.state, self.store, self.member_factory = state, store, member_factory
        self.root_tools, self.config = root_tools, config
        self.members, self.children, self.assignments = {}, {}, {}
        self.rounds, self.limits, self.revisions = 0, [], []
        self.failed = set()
        self.source_notes = {}
        self.handoff_incomplete = False
        self.started = self.finished = False
        self.workflow = TeamWorkflow.model_validate((workflow or TeamWorkflow(
            peer_rounds=min(config.team_peer_rounds, 2))).model_dump())
        self.final_repairs = 0
        self.acceptance_feedback = []

    def start(self, plan, request, context):
        self.request, self.context = request, context
        self.store.create([task.agent for task in plan.tasks], request.query)
        self.started = True
        for task in plan.tasks:
            child = self.state.child(task.agent, max_calls=self.config.team_child_max_calls,
                                     reserve_calls=self.config.team_reserved_calls)
            self.children[task.agent] = child
            self.assignments[task.agent] = task
            self.members[task.agent] = self.member_factory(task.agent, child, request, context)
            self.store.add_task(task.agent, task.agent, task.objective)
        self.state.emit('team.started', members=list(self.members))
        self.state.emit('workflow.selected', version=self.workflow.version,
                        manifest=self.workflow.model_dump())

    def _limit(self, text):
        if text not in self.limits and len(self.limits) < 32:
            self.limits.append(text[:500])

    def _parallel(self, roles, operation, *, stage='activation'):
        self.state.check()
        activate = operation
        def operation(role):
            with self.children[role].observe(f'agent.{role}.{stage}',
                    metadata={'role': role, 'stage': stage, 'round': self.rounds}) as span:
                result = activate(role)
                span.set_output(result)
                return result
        # One activation per member at a time. Every queued activation checks
        # root cancellation before doing work. No recursive Harness.run calls.
        values = {}
        if getattr(self.state, 'durable', False):
            # Reconstruct mutable peer bundles in declared role order. Different
            # completion orders must never change a later receipt's input hash.
            for role in roles:
                self.state.check()
                try:
                    values[role] = operation(role)
                except ContextOverflowError:
                    self.handoff_incomplete = True
                    self._limit(f'{role} 的完整证据交接超过上下文预算；该步骤未执行，不能视为完整研究。')
                except RunControlError:
                    self.state.check()  # Durable external failures/cancellation propagate.
                    self._limit(f'{role} 达到调用预算或运行时限，相关工作未完成。')
                except Exception as exc:
                    self._limit(f'{role} 的协作步骤失败，保留已有证据并标记缺项。')
                    self.state.emit('team.activation_failed', agent_id=role, error_type=type(exc).__name__)
            self.state.check()
            return values
        with ThreadPoolExecutor(max_workers=self.config.team_max_parallel, thread_name_prefix='research-team') as pool:
            futures = {pool.submit(copy_context().run, operation, role): role for role in roles}
            for future in as_completed(futures):
                role = futures[future]
                try:
                    values[role] = future.result()
                except ContextOverflowError:
                    self.handoff_incomplete = True
                    self._limit(f'{role} 的完整证据交接超过上下文预算；该步骤未执行，不能视为完整研究。')
                except RunControlError:
                    if self.state.cancelled.is_set():
                        for pending in futures:
                            pending.cancel()
                        raise
                    self._limit(f'{role} 达到调用预算或运行时限，相关工作未完成。')
                except Exception as exc:
                    # Never persist provider response bodies or raw exception text.
                    self._limit(f'{role} 的协作步骤失败，保留已有证据并标记缺项。')
                    self.state.emit('team.activation_failed', agent_id=role, error_type=type(exc).__name__)
        self.state.check()
        return values

    def _task(self, task_id):
        return next(task for task in self.store.tasks() if task['id'] == task_id)

    def _update(self, task_id, status, *, actor, result=None):
        task = self._task(task_id)
        return self.store.update_task(task_id, actor=actor, expected_revision=task['revision'],
                                      status=status, result=result)

    def _publish(self, role, result):
        # Only workflow original quotations and deterministic financial facts
        # populate the evidence store. Generated processing notes remain a
        # separate, labelled annotation and never replace the original receipt.
        records = getattr(getattr(self.members[role], 'tool_context', None), 'records', [])
        for record in records:
            if record['name'] != 'analyze_financials' or not any(
                    call['name'] == record['name'] and call['arguments'] == record['arguments']
                    and not call.get('error') for call in result.tool_calls):
                continue
            raw = record['result']
            scope_id = 'scope:' + str(raw.get('ticker'))
            if not any(check['id'] == scope_id and check['status'] == 'passed'
                       for check in result.validation.get('checks', [])):
                continue
            # A calculation-only request has no displayed base facts. Its
            # original input facts still identify the complete tool receipt.
            source_facts = list(raw.get('facts', []))
            for calculation in raw.get('calculations', {}).get('results', []):
                source_facts.extend(calculation.get('inputs', []))
            sources = [fact.get('source_url') for fact in source_facts
                       if fact.get('status') == 'ok' and fact.get('source_url')]
            if sources:
                # Include deterministic calculated values and their inputs, not
                # just the model's explanation or source fact citations.
                original = {key: raw[key] for key in ('ticker', 'as_of', 'version_policy', 'periods', 'facts', 'calculations') if key in raw}
                self.store.add_evidence(role, source=sources[0], text=json.dumps(original, ensure_ascii=False),
                                        tool_result_id=record['id'])
        evidence = result.validation.get('evidence', []) or result.citations
        for item in evidence:
            source, text = item.get('source') or item.get('source_url'), item.get('text')
            if isinstance(source, str) and source.strip() and isinstance(text, str) and text.strip():
                entry = self.store.add_evidence(role, source=source, text=text,
                                               tool_result_id=item.get('tool_result_id'))
                if item.get('segment_id') and item.get('summary'):
                    note = {key: deepcopy(item[key]) for key in (
                        'tool_result_id', 'segment_id', 'chunk_id', 'start', 'end', 'summary') if key in item}
                    notes = self.source_notes.setdefault(entry['id'], [])
                    if note not in notes:
                        notes.append(note)

    def research(self):
        shared = {}
        def activate(role):
            self.children[role].check()
            self._update(role, 'running', actor=role)
            self.children[role].emit('team.member_started')
            try:
                kwargs = {'shared_evidence': shared[role]} if role in shared else {}
                result = self.members[role].research(self.assignments[role], self.request, self.context, **kwargs)
                self._publish(role, result)
                self._update(role, 'completed', actor=role,
                             result={'answer': result.answer, 'workflow_status': result.status})
                self.children[role].emit('team.member_completed')
                return result
            except BaseException:
                self._update(role, 'cancelled' if self.state.cancelled.is_set() else 'failed', actor=role)
                raise
        results = {}
        for index, layer in enumerate(self.workflow.layers(list(self.members))):
            # Freeze a complete bundle BEFORE starting the layer, making
            # durable receipt inputs independent of thread completion order.
            snapshot = self.bundle()
            ready = []
            for role in layer:
                dependencies = set(self.workflow.research_dependencies.get(role, [])) & set(self.members)
                if dependencies & self.failed:
                    self.failed.add(role)
                    self._update(role, 'failed', actor=role)
                    self._limit(f'{role} 的前置研究未完成，已停止依赖它的研究步骤。')
                    self.state.emit('workflow.dependency_blocked', role=role,
                                    prerequisites=sorted(dependencies & self.failed))
                    continue
                ready.append(role)
                if dependencies:
                    shared[role] = deepcopy(snapshot)
            with self.state.observe('workflow.research_layer', metadata={
                    'workflow_version': self.workflow.version, 'layer': index, 'roles': layer}):
                values = self._parallel(ready, activate, stage='research')
            results.update(values)
            self.failed.update(set(layer) - set(values))
        self.state.emit('team.research_completed', successful=len(results), failed=len(self.failed))

    def _explicit_peer_review(self):
        # Optimisation must not remove collaboration expressly requested by the
        # user. Be conservative; false positives only retain the existing step.
        return bool(re.search(r'核对|核查|互评|互审|互相|交叉|质疑|相互|cross.?check|peer|mutual|challenge',
                              self.request.query, re.I))

    def review_round_limit(self):
        requested = max(self.workflow.peer_rounds, int(self._explicit_peer_review()))
        return min(requested, self.config.team_peer_rounds)

    def should_review(self):
        if self.workflow.peer_review == 'always' or self._explicit_peer_review():
            return True
        return bool(self.failed or self.limits or any(
            result.status != 'complete' or any(
                check.get('required', True) and check.get('status') != 'passed'
                for check in result.validation.get('checks', []))
            for member in self.members.values() for result in member.results))

    def repair_targets(self, report):
        limit = min(self.workflow.final_repair_rounds, self.config.harness_repair_max_rounds)
        if self.final_repairs >= limit or report.get('status') != 'partial':
            return []
        gaps = [gap for gap in report.get('gaps', []) if gap.get('required', True)]
        # No model vote can bypass missing originals, scope, budgets or failed
        # tools. Only answer-level failed checks can enter this repair loop.
        if not gaps or any(not (gap.get('id', '').startswith('semantic:coverage:') or
                               gap.get('id') == 'semantic:support') or gap.get('status') != 'failed'
                           for gap in gaps):
            return []
        return [gap['id'] for gap in gaps]

    def repair(self, request, context, decision, result, report, model):
        targets = self.repair_targets(report)
        if not targets or self.handoff_incomplete or not self.store.evidence():
            return None
        if any(record.get('status') != 'complete' for record in self._processing_records()):
            return None
        self.final_repairs += 1
        feedback = [{key: gap[key] for key in ('id', 'requirement', 'reason') if key in gap}
                    for gap in report['gaps'] if gap['id'] in targets]
        self.acceptance_feedback = feedback
        # Requirement strings are code-owned assignments used by the frozen
        # acceptance checker. No new routing model or free-form tool authority.
        roles = [role for role, assignment in self.assignments.items()
                 if any(gap.get('requirement') == assignment.objective for gap in feedback)]
        snapshot = self.bundle()
        before = {role: self._assessment_text(self.members[role].assessment) for role in roles}
        with self.state.observe('workflow.targeted_repair', input={'targets': targets, 'roles': roles},
                metadata={'workflow_version': self.workflow.version, 'attempt': self.final_repairs}) as span:
            def activate(role):
                local = [gap for gap in feedback if gap.get('requirement') == self.assignments[role].objective]
                return self.members[role].revise(snapshot, [{'sender': 'acceptance',
                    'text': json.dumps({'failed_requirements': local, 'instruction':
                        'Revisit your assigned topic using the supplied originals. State supported findings '
                        'for the missing requirement, or explicitly state evidence is unavailable. '
                        'Do not add sources, financial values or change the requested scope.'}, ensure_ascii=False),
                    'evidence_ids': [item['id'] for item in snapshot['evidence']]}])
            revised = self._parallel(roles, activate, stage='acceptance_repair')
            for role, answer in revised.items():
                self.members[role].assessment = answer.model_dump()
                self._update(role, 'completed', actor=role, result={'assessment': answer.model_dump()})
                self.revisions.append({'agent': role, 'before': before[role], 'after': answer.answer,
                                       'evidence_ids': answer.evidence_ids})
            # Broad query/support failures concern synthesis, so the coordinator
            # can recompose the same originals without rerunning all specialists.
            candidate = self.deliver(request, context, decision, model)
            span.set_output({'status': candidate.workflow_status, 'revised_roles': list(revised)})
            return candidate

    def bundle(self):
        findings = []
        for role, member in self.members.items():
            for index, result in enumerate(member.results):
                findings.append({'agent': role, 'version': index + 1, 'answer': result.answer,
                                 'status': result.status, 'local_citations': result.citations})
            if member.assessment:
                findings.append({'agent': role, 'assessment': json.dumps(member.assessment, ensure_ascii=False)})
        evidence = [{**item, **({'processed_notes': deepcopy(self.source_notes[item['id']])}
                               if item['id'] in self.source_notes else {})}
                    for item in self.store.evidence()]
        return {'members': list(self.members), 'findings': findings,
                'evidence': evidence, 'peer_messages': self.store.messages(),
                'known_limitations': list(self.limits), 'evidence_processing': self._processing_records()}

    def _processing_records(self):
        return [deepcopy(progress) for member in self.members.values() for result in member.results
                for progress in result.validation.get('evidence_processing', [])]

    def review(self):
        if any(item.get('status') != 'complete' for item in self._processing_records()):
            self._limit('仍有检索原文未处理完，已跳过成员互评与分析汇总。')
            return []
        if not self.store.evidence():
            self._limit('未取得可用原始证据，已跳过成员互评与分析汇总。')
            return []
        self.rounds += 1
        snapshot = self.bundle()
        reviews = self._parallel([role for role in self.members if role not in self.failed],
                                  lambda role: self.members[role].review(snapshot), stage='review')
        requests, previous = [], self.store.messages()
        for role, review in reviews.items():
            self.members[role].assessment = review.model_dump()
            self._update(role, 'completed', actor=role, result={'assessment': review.model_dump()})
            for question in review.requests:
                if question.recipient not in self.members or question.recipient in self.failed:
                    self._limit(f'{role} 请求的 {question.recipient} 成员不可用。')
                    continue
                if any(m['sender'] == role and m['recipient'] == question.recipient
                       and m['text'].strip().casefold() == question.question.strip().casefold() for m in previous):
                    continue
                message = self.store.send(role, question.recipient, question.question,
                                           evidence_ids=list(dict.fromkeys(question.evidence_ids)))
                self.store.add_task('q-' + message['id'], question.recipient, question.question, kind='followup')
                requests.append(message)
                self.state.emit('team.question_sent', sender=role, recipient=question.recipient, message_id=message['id'])
        return requests

    def answer_questions(self, questions):
        groups = defaultdict(list)
        for message in questions:
            groups[message['recipient']].append(message)
        def activate(role):
            responses = []
            member = self.members[role]
            self.store.inbox(role)
            for message in groups[role]:
                self.children[role].check()
                task_id = 'q-' + message['id']
                self._update(task_id, 'running', actor=role)
                try:
                    followup = member.plan_followup(self.bundle(), message)
                    if followup.action == 'run_skill':
                        result = member.run_skill(followup.skill_id, followup.query)
                        self._publish(role, result)
                    answer = member.answer(self.bundle(), message)
                    reply = self.store.send(role, message['sender'], answer.answer,
                                            evidence_ids=list(dict.fromkeys(answer.evidence_ids)), reply_to=message['id'])
                    self._update(task_id, 'completed', actor=role, result=answer.model_dump())
                    responses.append(reply)
                    self.state.emit('team.reply_sent', sender=role, recipient=message['sender'],
                                    message_id=reply['id'], evidence_count=len(reply['evidence_ids']))
                except BaseException as exc:
                    self._update(task_id, 'cancelled' if self.state.cancelled.is_set() else 'failed', actor=role)
                    if isinstance(exc, (RunControlError, KeyboardInterrupt, SystemExit)):
                        raise
                    self._limit(f'{role} 未能完成一项补证请求；其他独立请求继续处理。')
                    self.state.emit('team.followup_failed', agent_id=role, message_id=message['id'],
                                    error_type=type(exc).__name__)
            return responses
        self._parallel(list(groups), activate, stage='followup')
        # Read committed replies, including an earlier successful reply if the
        # same member's later activation failed. Never lose delivered evidence.
        identities = {question['id'] for question in questions}
        return [message for message in self.store.messages() if message['reply_to'] in identities]

    def revise(self, replies):
        groups = defaultdict(list)
        for reply in replies:
            groups[reply['recipient']].append(reply)
        snapshot = self.bundle()
        before = {role: self._assessment_text(self.members[role].assessment) for role in groups}
        def activate(role):
            self.store.inbox(role)
            return self.members[role].revise(snapshot, groups[role])
        revised = self._parallel(list(groups), activate, stage='revise')
        for role, result in revised.items():
            self.members[role].assessment = result.model_dump()
            self._update(role, 'completed', actor=role, result={'assessment': result.model_dump()})
            self.revisions.append({'agent': role, 'before': before[role], 'after': result.answer,
                                   'evidence_ids': result.evidence_ids})
            self.state.emit('team.assessment_revised', agent_id=role, evidence_count=len(result.evidence_ids))

    @staticmethod
    def _assessment_text(value):
        return str((value or {}).get('answer') or (value or {}).get('assessment') or '')[:6000]

    def summary(self, status):
        messages = self.store.messages()
        numbers = {item['id']: index for index, item in enumerate(self.store.evidence(), 1)}
        replies = {message['reply_to']: message for message in messages if message['reply_to']}
        exchanges = []
        for message in messages:
            if message['reply_to']:
                continue
            reply = replies.get(message['id'])
            exchanges.append({'id': message['id'], 'sender': message['sender'], 'recipient': message['recipient'],
                              'question': message['text'], 'answer': reply['text'] if reply else '',
                              'evidence_ids': reply['evidence_ids'] if reply else [],
                              'citation_ids': [numbers[ref] for ref in reply['evidence_ids'] if ref in numbers] if reply else [],
                              'status': 'answered' if reply else 'unanswered'})
        tasks = {task['id']: task for task in self.store.tasks()}
        return {'status': status, 'agents': [
            {'id': role, 'objective': task.objective, 'status': tasks[role]['status'], 'calls': self.children[role].calls}
            for role, task in self.assignments.items()],
            'exchanges': exchanges, 'revisions': [{**revision, 'citation_ids': [numbers[ref] for ref in revision['evidence_ids'] if ref in numbers]}
                                                 for revision in self.revisions],
            'rounds': self.rounds, 'limits': list(self.limits),
            'workflow_version': self.workflow.version, 'repair_rounds': self.final_repairs}

    def deliver(self, request, context, decision, model):
        bundle = self.bundle()
        evidence = bundle['evidence']
        citations = [{'id': index, 'source': item['source'], 'text': item['text']}
                     for index, item in enumerate(evidence, 1)]
        for item, citation in zip(bundle['evidence'], citations):
            item['citation_id'] = citation['id']
        checks, calls, financial = [], [], []
        processing = self._processing_records()
        parameters, primary_skill, selected_role = None, None, None
        for role, member in self.members.items():
            for index, result in enumerate(member.results):
                calls.extend(result.tool_calls)
                for check in result.validation.get('checks', []):
                    checks.append({**check, 'id': f'team:{role}:{index}:{check["id"]}', 'repairable': False})
                if result.status != 'complete' and not any(c.get('required', True) and c.get('status') != 'passed'
                                                         for c in result.validation.get('checks', [])):
                    checks.append({'id': f'team:{role}:{index}:coverage', 'label': f'{role} 资料覆盖',
                                   'status': 'unverified', 'reason': '该成员尚未取得完成研究所需的全部资料。'})
                if role == 'finance':
                    financial.append(rebase_workflow_citations(result.answer, result.citations, citations))
                scope_checks = [check for check in result.validation.get('checks', [])
                                if check['id'] == 'parameters' or check['id'].startswith('scope:')]
                if (result.parameters and result.status not in {'blocked', 'clarify'}
                        and scope_checks and all(check['status'] == 'passed' for check in scope_checks)
                        and (parameters is None or (role == 'finance' and selected_role != 'finance'))):
                    parameters = result.parameters
                    selected_role = role
                    primary_skill = getattr(member, 'result_skills', {}).get(id(result), self.assignments[role].skill_id)
        for index, limitation in enumerate(self.limits):
            checks.append({'id': f'team:limit:{index}', 'label': '协作执行', 'status': 'unverified', 'reason': limitation})
        pending = [item for item in processing if item.get('status') != 'complete']
        if pending:
            checks.append({'id': 'team:evidence-processing', 'label': '完整证据处理', 'status': 'failed',
                           'required': True, 'repairable': False,
                           'reason': '仍有检索原文未完成处理，已跳过综合结论与 PDF。'})
        summary = self.summary('complete')
        for exchange in summary['exchanges']:
            if exchange['status'] != 'answered':
                checks.append({'id': 'team:unanswered:' + exchange['id'], 'label': '同伴补证',
                               'status': 'unverified', 'reason': '成员间的一项补证尚未完成；具体问题见协作记录。'})
        bundle.update(stage='synthesis', original_query=request.query, financial_appendix='\n\n'.join(financial))
        if self.acceptance_feedback:
            bundle['acceptance_feedback'] = deepcopy(self.acceptance_feedback)
        self.financial = financial
        narrative, removed = '', False
        if evidence and not pending and not self.handoff_incomplete:
            self.state.emit('team.synthesis_started')
            attempts = self.config.team_synthesis_attempts
            prompt = self.config.team_synthesis_prompt
            correction_prompt = prompt + '\n\n' + self.config.team_synthesis_correction_prompt
            schema = TeamSynthesisResult.model_json_schema()
            feedback = None
            # Reserve correction instructions/feedback before selecting sources,
            # so both attempts receive the exact same original evidence and IDs.
            try:
                payload = prepare_team_payload(bundle, config=self.config,
                                               prompt=correction_prompt if attempts > 1 else prompt,
                                               schema=schema, reserve_tokens=1536 if attempts > 1 else 0)
                for attempt in range(1, attempts + 1):
                    self.state.check()
                    current_payload = {**payload, **({'synthesis_format_feedback': feedback} if feedback else {})}
                    with self.state.observe('team.synthesis', metadata={'attempt': attempt}) as span:
                        raw = model.generate_json(
                            system_prompt=correction_prompt if attempt > 1 else prompt,
                            user_message=json.dumps(current_payload, ensure_ascii=False), schema=schema)
                        try:
                            candidate = render_team_synthesis(raw, payload['evidence'])
                        except ValueError as exc:
                            removed = True
                            feedback = {'reason': str(exc), 'rejected_blocks': []}
                        else:
                            narrative, removed = filter_narrative(candidate, citations, request.query)
                            feedback = {'reason': 'invalid_qualitative_format', 'rejected_blocks': [
                                block[:120] for block in re.split(r'\n\s*\n', candidate)
                                if not narrative_is_safe(block, citations, request.query)][:2]} if removed else None
                        span.set_output({'response': raw, 'answer': narrative})
                        span.set_metadata(status='invalid_format' if removed else 'completed')
                    if not removed:
                        if attempt > 1:
                            self.state.emit('team.synthesis_repaired', attempt=attempt)
                        break
                    if attempt < attempts:
                        self.state.emit('team.synthesis_repair_started', attempt=attempt + 1,
                                        reason='invalid_output_format')
            except ContextOverflowError:
                self.handoff_incomplete = True
                self.state.emit('team.handoff_incomplete', reason='context_budget')
            except ModelProviderError:
                checks.append({'id': 'team:synthesis_unavailable', 'label': '研究文字整理', 'status': 'unverified',
                               'reason': '模型服务未完成最终整理，保留工具结果与原始来源。'})
        elif not evidence:
            narrative = '未取得可支持本次研究的原始证据；未生成分析结论或 PDF。'
        if self.handoff_incomplete:
            checks.append({'id': 'team:evidence-handoff', 'label': '完整证据交接', 'status': 'failed',
                           'required': True, 'repairable': False,
                           'reason': '已处理的来源证据超过团队交接预算；保留已取得资料，不生成综合结论或 PDF。'})
        if removed:
            checks.append({'id': 'team:synthesis_format', 'label': '分析文字交付检查', 'status': 'unverified',
                           'reason': '模型整理未通过内容、引用格式或数值边界检查，保留通过检查的文字、工具结果及原始证据。'})
            self.state.emit('team.synthesis_rejected', reason='unrendered_figures_or_citations')
        # Financial tables are existing code-generated output, retained verbatim.
        answer = ('\n\n'.join([*financial, narrative]) if narrative or not evidence
                  else evidence_only_answer(financial, citations))
        status = 'partial' if any(c.get('required', True) and c['status'] != 'passed' for c in checks) else 'complete'
        if not evidence:
            status = 'blocked'
        artifacts = []
        validation = {'kind': 'skill', 'requirements': [task.objective for task in self.assignments.values()],
                      'checks': checks, 'evidence': deepcopy(evidence), 'evidence_processing': processing}
        summary['status'] = status
        # A validated member scope supports conservative continuation/archive
        # identity. It must not overwrite the user's original intent or scores.
        routing = decision.to_dict() if decision is not None else None
        result = AgentResult(answer=answer, mode=request.mode, routing=routing, citations=citations,
                             evidence_used=[item['text'] for item in evidence], workflow_status=status,
                             parameters=parameters, tool_calls=calls, artifacts=artifacts,
                             validation=validation, collaboration=summary,
                             intent=routing, task_scope=({'skill_id': primary_skill, 'parameters': parameters}
                                                        if primary_skill and parameters else None))
        return result

    def prepare_delivery(self, request, result, report):
        """Semantic support is checked before any final PDF is created."""
        from app.agent.react_executor import _pdf_requested
        support = next((check for check in report['checks'] if check['id'] == 'semantic:support'), None)
        if result.validation.get('evidence') and (not support or support['status'] != 'passed'):
            result.answer = evidence_only_answer(self.financial, result.citations)
            result.workflow_status = 'partial'
            result.validation['checks'].append({'id': 'team:synthesis_support', 'label': '分析结论与来源',
                'status': 'unverified', 'reason': '模型分析未通过来源支持检查，已移除，仅交付工具结果与原始引用。'})
        if _pdf_requested(request.query):
            result.validation['requested_artifacts'] = ['pdf']
            incomplete = any(check['id'] in {'team:evidence-processing', 'team:evidence-handoff'}
                             and check['status'] != 'passed' for check in result.validation.get('checks', []))
            if incomplete or not result.validation.get('evidence') or result.workflow_status == 'blocked':
                return result
            gaps = [check.get('reason') or check['label'] for check in result.validation['checks']
                    if check.get('required', True) and check['status'] != 'passed']
            gaps.extend(check.get('reason') or check['label'] for check in report.get('gaps', []))
            body = result.answer + ('\n\n## 覆盖限制（部分完成）\n\n' + '\n\n'.join(dict.fromkeys(gaps)) if gaps else '')
            pdf = self.root_tools.execute('generate_pdf', {'title': '公司协作研究',
                'sections': pdf_sections(body, result.citations)})
            result.tool_calls.append({'name': 'generate_pdf', 'arguments': {'title': '公司协作研究'}, 'error': pdf.get('error')})
            if pdf.get('file_path') and not pdf.get('error'):
                result.artifacts.append({'type': 'pdf', 'file_path': pdf['file_path'], 'size_bytes': pdf.get('size_bytes')})
            else:
                result.workflow_status = 'partial'
        return result

    def complete(self, result):
        for task in self.store.tasks():
            if task['status'] in {'pending', 'running'}:
                self._update(task['id'], 'failed', actor='coordinator', result={'reason': 'Root delivery ended before this task completed'})
        self.store.finish('failed' if result.workflow_status == 'blocked' else result.workflow_status)
        self.finished = True
        self.state.emit('team.completed', status=result.workflow_status,
                        exchanges=len(result.collaboration['exchanges']), revisions=len(self.revisions))

    def abort(self):
        if not self.started or self.finished:
            return
        status = 'cancelled' if self.state.cancelled.is_set() else 'failed'
        for task in self.store.tasks():
            if task['status'] in {'pending', 'running'}:
                self._update(task['id'], 'cancelled' if status == 'cancelled' else 'failed', actor='coordinator')
        self.store.finish(status)
        self.finished = True
