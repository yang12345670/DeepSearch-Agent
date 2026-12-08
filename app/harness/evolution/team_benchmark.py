"""Live team-workflow benchmark over immutable, caller-supplied public evidence.

The complete HarnessRunner decomposition -> Skill -> collaboration -> synthesis
-> acceptance/repair path uses the real provider. Routing, retrieval ranking,
network data freshness, and Docker isolation are deliberately excluded: a fixed
team route and a read-only evidence adapter keep their inputs identical. No
customer sessions, long-term memory, provider secrets, or old run traces are read.

Fault-injected cases delete a requested topic from the FIRST synthesis response
AFTER a real provider call. They measure recovery under a labelled controlled
fault, not the frequency of naturally occurring omissions. Only natural holdout
cases are suitable for a regression gate. This small corpus cannot establish
cross-issuer generality or statistically significant production improvement.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import threading
import time
from uuid import uuid4

from app.config import settings
from app.contracts import ModelProviderError, RunControlError


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_dump(value).encode()).hexdigest()


def _write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')


@dataclass(frozen=True)
class FrozenEvidence:
    sources: dict
    snapshots: list
    digest: str

    @classmethod
    def load(cls, root):
        """Load only the public chunks and normalized finance cache, never chat DBs."""
        root = Path(root).expanduser().resolve()
        data = json.loads((root / 'index' / 'chunks.json').read_text(encoding='utf-8'))
        sources = {}
        for chunk in data['chunks']:
            source, text = chunk['metadata']['source'], chunk['text']
            if not isinstance(source, str) or not isinstance(text, str):
                raise ValueError('Malformed frozen document chunk')
            sources.setdefault(source, []).append(text)
        sources = {name: '\n\n'.join(texts) for name, texts in sources.items()}
        snapshots = []
        for path in sorted((root / 'financial-cache').glob('*.json')):
            value = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(value, dict) and value.get('period') == 'annual' and 'facts' in value:
                snapshots.append(value)
        if not sources or not snapshots:
            raise ValueError('Frozen benchmark requires document chunks and normalized financial snapshots')
        return cls(sources, snapshots, _hash({'sources': sources, 'snapshots': snapshots}))


def load_cases(path=None, *, split=None):
    path = Path(path) if path else Path(__file__).resolve().parents[3] / 'benchmarks' / 'team-workflows.json'
    value = json.loads(path.read_text(encoding='utf-8'))
    cases = value['cases'] if isinstance(value, dict) else value
    identities = set()
    for case in cases:
        identity = case['case_id']
        if identity in identities or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,99}', identity):
            raise ValueError('Benchmark case IDs must be unique and path-safe')
        identities.add(identity)
        if case['split'] not in {'development', 'validation', 'test'} or not case.get('query'):
            raise ValueError('Benchmark case requires a query and fixed split')
        if bool(case.get('fault_injected')) != bool(case.get('omission_topic')):
            raise ValueError('Controlled omissions must be explicitly labelled')
        if not case.get('topics'):
            raise ValueError('Benchmark case requires independent topic expectations')
    return [deepcopy(case) for case in cases if split is None or case['split'] == split]


class FrozenTools:
    """Execute the existing financial calculation/rendering against fixed inputs."""
    def __init__(self, fixture, case):
        self.fixture, self.case = fixture, case
        self.datasets = {}
        selectors = case['sources']
        self.sources = {name: text for name, text in fixture.sources.items()
                        if any(selector in name for selector in selectors)}
        if not all(any(selector in name for name in self.sources) for selector in selectors):
            raise ValueError('A case source is absent from the frozen fixture')

    def schemas(self):
        from app.runtime.tools import get_openai_tools_schema, load_builtin_tools
        load_builtin_tools()
        return [item for item in get_openai_tools_schema()
                if item['function']['name'] in {'rag', 'get_financials', 'calculate_metrics', 'analyze_financials'}]

    def _fetch(self, ticker, metrics=None, period='annual', limit=1, as_of=None):
        metrics = metrics or ['revenue', 'net_income']
        options = [row for row in self.fixture.snapshots if row['ticker'] == ticker and row['as_of'] == as_of]
        if period != 'annual' or type(limit) is not int or not 1 <= limit <= 10 or not options:
            raise ValueError('Requested financial scope is absent from frozen evidence')
        options = [row for row in options if set(metrics).issubset({fact['metric'] for fact in row['facts']})]
        if not options:
            raise ValueError('Requested metric is absent from frozen evidence')
        row = deepcopy(max(options, key=lambda row: len(row['periods'])))
        row['periods'] = row['periods'][:limit]
        ends = {period['end'] for period in row['periods']}
        row['facts'] = [fact for fact in row['facts'] if fact['metric'] in metrics and fact['period_end'] in ends]
        identity = _hash(row)
        self.datasets[identity] = row
        return {**deepcopy(row), 'dataset_id': identity}

    def _calculate(self, dataset_id, metrics):
        from sandbox_worker.metrics import calculate
        if dataset_id not in self.datasets:
            raise ValueError('Unknown benchmark dataset')
        return calculate(dataset_id, deepcopy(self.datasets[dataset_id]), metrics)

    def execute_controlled(self, name, arguments, *, check):
        check()
        return self.execute(name, arguments)

    def execute(self, name, arguments):
        try:
            if name == 'rag':
                evidence = [{'id': i, 'chunk_id': 'frozen-' + _hash({'source': source, 'text': text}),
                             'source': source, 'text': text, 'score': 1.0}
                            for i, (source, text) in enumerate(sorted(self.sources.items()), 1)]
                return {'evidence': evidence, 'evidence_count': len(evidence),
                        'citations': [{'id': item['id'], 'source': item['source'], 'snippet': item['text']}
                                      for item in evidence]}
            if name == 'get_financials':
                return self._fetch(**arguments)
            if name == 'calculate_metrics':
                return self._calculate(**arguments)
            if name == 'analyze_financials':
                from app.runtime.tools.financial_analysis import run_analysis
                return run_analysis(**arguments, fetch=self._fetch, calculator=self._calculate)
            return {'error': 'Capability excluded from frozen benchmark'}
        except (ValueError, TypeError, KeyError):
            return {'error': 'Requested tool scope is unavailable in the frozen benchmark'}


def _matches(text, topic):
    return all(re.search(pattern, text, re.I) for pattern in topic['patterns'])


def omit_topic(response, topic):
    """Delete matching qualitative paragraphs, never alter source/tool evidence."""
    value = deepcopy(response)
    removed = False
    sections = []
    for section in value.get('sections', []):
        retained = []
        for paragraph in section['paragraphs']:
            if _matches(section['heading'] + '\n' + paragraph['text'], topic):
                removed = True
            else:
                retained.append(paragraph)
        if retained:
            sections.append({**section, 'paragraphs': retained})
    # An empty response is an invalid-schema fault, not an omission experiment.
    if removed and sections:
        value['sections'] = sections
        return value, True
    return deepcopy(response), False


def _qualitative_paragraphs(answer):
    answer = re.sub(r'<details>.*?</details>', '', answer, flags=re.S | re.I)
    for block in re.split(r'\n\s*\n', answer):
        lines = [line for line in block.splitlines()
                 if line.strip() and not line.lstrip().startswith(('#', '>', '|', '来源片段', '引用 ['))]
        if lines:
            yield '\n'.join(lines)


def _valid_citation(item, fixture):
    source, text = item.get('source'), item.get('text')
    if not isinstance(text, str) or not text.strip():
        return False
    if source in fixture.sources:
        return text in fixture.sources[source]
    facts = [fact for row in fixture.snapshots for fact in row['facts'] if fact.get('source_url') == source]
    if not facts:
        return False
    if text.startswith('{'):
        try:
            record = json.loads(text)
            original = next(row for row in fixture.snapshots
                            if row['ticker'] == record['ticker'] and row['as_of'] == record['as_of'])
            if any(fact not in original['facts'] for fact in record.get('facts', [])):
                return False
            for calc in (record.get('calculations') or {}).get('results', []):
                if calc.get('status') != 'ok':
                    continue
                if calc['metric'] != 'net_margin' or not calc.get('inputs'):
                    return False
                inputs = {fact['metric']: fact for fact in calc['inputs']}
                if any(fact not in original['facts'] for fact in inputs.values()):
                    return False
                wanted = Decimal(str(inputs['net_income']['value'])) / Decimal(str(inputs['revenue']['value'])) * 100
                if abs(Decimal(str(calc['value'])) - wanted) > Decimal('0.000001'):
                    return False
            return bool(record.get('facts') or record.get('calculations'))
        except (ValueError, KeyError, StopIteration, TypeError, ArithmeticError):
            return False
    # Workflow's short deterministic fact receipt; match its metric/value pair.
    return any(fact['metric'] in text and str(fact['value']) in text for fact in facts)


def score_result(case, result, fixture):
    """Fixed, non-model coverage/value/provenance checks on the final endpoint."""
    failures, checks = [], {}
    answer = result.get('answer') or ''
    citations = result.get('citations') or []
    by_id = {str(item.get('id')): item for item in citations}
    valid = {identity for identity, item in by_id.items() if _valid_citation(item, fixture)}
    if len(by_id) != len(citations):
        failures.append('citation:duplicate_id')
    for identity in by_id.keys() - valid:
        failures.append('citation:' + identity + ':provenance')
    for reference in set(re.findall(r'(?<!\\)\[(\d+)\]', answer)) - set(by_id):
        failures.append('citation:' + reference + ':unknown')
    checks['citation_provenance'] = bool(citations) and len(valid) == len(citations) and not failures
    if not citations:
        failures.append('citation:missing')
    paragraphs = list(_qualitative_paragraphs(answer))
    for topic in case['topics']:
        covered = any(_matches(paragraph, topic) and any(
            reference in valid and topic['source_contains'] in by_id[reference]['source']
            for reference in re.findall(r'(?<!\\)\[(\d+)\]', paragraph)) for paragraph in paragraphs)
        checks['topic:' + topic['id']] = covered
        if not covered:
            failures.append('topic:' + topic['id'])
    for expected in case.get('financial', []):
        metric, label = expected['metric'], expected['label']
        available = [fact for row in fixture.snapshots for fact in row['facts']
                     if fact['metric'] == metric and fact['value'] == expected['value']]
        if metric == 'net_margin':
            available = [True] if any(
                abs(Decimal(str(next((fact['value'] for fact in row['facts'] if fact['metric'] == 'net_income'), 0))) /
                    Decimal(str(next((fact['value'] for fact in row['facts'] if fact['metric'] == 'revenue'), 1))) * 100 -
                    Decimal(str(expected['value']))) < Decimal('0.005') for row in fixture.snapshots) else []
        lines = [line for line in answer.splitlines() if line.startswith('|') and label in line]
        correct = bool(available) and bool(lines) and all(
            [cell.strip() for cell in line.strip('|').split('|')][1:] == [expected['display']] for line in lines)
        checks['financial:' + metric] = correct
        if not correct:
            failures.append('financial:' + metric)
    if case.get('financial'):
        sec_sources = {fact['source_url'] for row in fixture.snapshots for fact in row['facts']}
        checks['financial:source'] = any(source in answer for source in sec_sources)
        if not checks['financial:source']:
            failures.append('financial:source')
    score = sum(checks.values()) / len(checks) if checks else 0.0
    return sorted(set(failures)), score, {'independent_checks': checks}


def quality_evidence(case, result, fixture):
    """Bind verified result citations to complete, case-available frozen sources.

Neither the runtime's evidence selection nor its semantic verdict determines
the reference corpus. Financial records retain their normalized facts; model
summaries and generated conclusions are never promoted to reference evidence.
"""
    documents = dict(FrozenTools(fixture, case).sources)
    financial = {}
    for snapshot in fixture.snapshots:
        for source in sorted({fact['source_url'] for fact in snapshot['facts']}):
            financial.setdefault(source, []).append({**snapshot, 'facts': [
                fact for fact in snapshot['facts'] if fact['source_url'] == source]})
    documents.update({source: _dump({'snapshots': rows}) for source, rows in financial.items()})
    sources = [{'id': f'S{index}', 'source': source, 'text': text}
               for index, (source, text) in enumerate(sorted(documents.items()), 1)]
    by_source = {item['source']: item['id'] for item in sources}
    citations = [{'id': str(item['id']), 'source_id': by_source[item['source']],
                  'source': item['source'], 'text': item['text']}
                 for item in result.get('citations', [])
                 if item.get('source') in by_source and _valid_citation(item, fixture)]
    return citations, sources


class _FixedTeamClassifier:
    def classify(self, payload):
        routes = payload['questions']['route']['criteria']
        return {'answers': {'route': {'type': 'choice', 'choice': 'team', 'confidence': 1.0,
                'probabilities': {name: float(name == 'team') for name in routes}}}}


class _Sink:
    def __init__(self):
        self.events = []
        self.lock = threading.Lock()

    def emit(self, event):
        with self.lock:
            self.events.append(asdict(event))


def _isolated_store(path):
    # chat_store's legacy module adapter has module-owned state. Load a private
    # instance rather than temporarily redirecting the production global path.
    from app.runtime.storage import chat_store
    spec = importlib.util.spec_from_file_location('_rsi_store_' + uuid4().hex, chat_store.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._DB_PATH = Path(path)
    return module


class _MeteredModel:
    def __init__(self, client, evaluator, role, directory, case):
        self.client, self.evaluator, self.role = client, evaluator, role
        self.directory, self.case = directory, case
        self.counter, self.synthesis_seen, self.injection_applied = 0, False, False
        self.usage = {}
        self.duration_seconds = 0.0

    @property
    def last_usage(self):
        return self.client.last_usage

    @property
    def last_call(self):
        return self.client.last_call

    def execute_controlled(self, method, arguments, **control):
        return self._call(method, arguments, control)

    def generate_json(self, **arguments):
        return self._call('generate_json', arguments)

    def generate_with_context(self, **arguments):
        return self._call('generate_with_context', arguments)

    def generate_with_tools(self, **arguments):
        return self._call('generate_with_tools', arguments)

    def _call(self, method, arguments, control=None):
        if getattr(self.evaluator, 'infrastructure_error', None) is not None:
            raise self.evaluator.infrastructure_error
        if self.evaluator.budget is None:
            raise RunControlError('Benchmark shared model-call budget is required')
        with self.evaluator.lock:
            from app.harness.evolution.budget import BudgetExceeded
            try:
                self.evaluator.budget.consume('quality_evaluation' if self.role == 'quality_evaluator' else 'evaluation')
            except BudgetExceeded:
                self.evaluator.budget_exhausted = True
                raise
            self.evaluator.total_model_calls += 1
        self.counter += 1
        try:
            payload = json.loads(arguments.get('user_message', '{}'))
            stage = payload.get('stage', method)
        except (TypeError, ValueError):
            stage = method
        trace = {'role': self.role, 'method': method, 'stage': stage,
                 'request': arguments, 'fault_injected': False,
                 'model': getattr(self.client, 'model', None),
                 'reasoning_effort': getattr(self.client, 'reasoning_effort', '')}
        path = self.directory / f'{self.role}-{self.counter:03d}.json'
        _write(path, trace)
        called = time.monotonic()
        try:
            result = (self.client.execute_controlled(method, arguments, **control) if control
                      else getattr(self.client, method)(**arguments))
            trace['provider_response'] = deepcopy(result)
            if stage == 'synthesis' and not self.synthesis_seen:
                self.synthesis_seen = True
                if self.case.get('fault_injected'):
                    topic = next(topic for topic in self.case['topics'] if topic['id'] == self.case['omission_topic'])
                    result, self.injection_applied = omit_topic(result, topic)
                    trace['fault_injected'] = self.injection_applied
                    trace['delivered_response'] = result
            trace['usage'] = self.last_usage
            for key, value in self.last_usage.items():
                if isinstance(value, int):
                    self.usage[key] = self.usage.get(key, 0) + value
            trace['transport'] = self.last_call
            return result
        except Exception as exc:
            trace['error_type'] = type(exc).__name__
            if isinstance(exc, ModelProviderError):
                self.evaluator.infrastructure_error = exc
                trace['error_code'] = exc.code
            raise
        finally:
            elapsed = time.monotonic() - called
            self.duration_seconds += elapsed
            trace['duration_seconds'] = round(elapsed, 6)
            _write(path, trace)


class TeamBenchmarkEvaluator:
    evaluator_schema = 'team-frozen-independent-v3'

    def __init__(self, *, fixture_root, artifact_dir, live=False, config=settings):
        from app.runtime.models.client import LLMClient
        self.live = live
        self.fixture_root = Path(fixture_root).expanduser().resolve()
        self.fixture = FrozenEvidence.load(self.fixture_root)
        self.artifact_dir = Path(artifact_dir).expanduser().resolve()
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.config = config.model_copy(update={'llm_max_retries': 0, 'opik_enabled': False,
                                                'memory_auto_learning_enabled': False, 'memory_wiki_enabled': False})
        # Both reviewers use the configured review model, frozen before any
        # candidate exists. Generation/proposal retain the original model;
        # semantic_quality still owns a separate prompt and independent verdict.
        self.review_reasoning_effort = self.config.harness_review_reasoning_effort
        self.review_config = self.config.model_copy(update={
            'llm_model_name': self.config.harness_review_model,
            'structured_llm_max_tokens': self.config.harness_review_max_tokens,
            'structured_llm_timeout_seconds': self.config.harness_review_timeout_seconds})
        self.quality_config = self.review_config.model_copy(deep=True)
        self.quality_max_input_tokens = int(self.config.context_window_tokens * 0.5)
        self.model = LLMClient(config=self.config)  # Engine meters proposer calls separately.
        self.budget, self.total_model_calls, self.lock = None, 0, threading.Lock()
        self.budget_exhausted = False
        self.infrastructure_error = None
        self._manifest = self._capture_manifest()
        self.evaluator_version = self.evaluator_schema + ':' + _hash(self._manifest)
        if live and (config.llm_provider != 'openai' or not config.llm_api_key):
            raise ValueError('Live team benchmark requires configured OpenAI credentials')

    def _capture_manifest(self):
        from app.agent.skills import _skill_path
        from app.harness.evolution.semantic_quality import QUOTE_MAX_CHARS, SCHEMA_VERSION, SYSTEM_PROMPT
        root = Path(__file__).resolve().parents[3]
        files = sorted({path for directory in ('app', 'sandbox_worker')
                        for path in (root / directory).rglob('*.py')} |
                       {root / 'benchmarks/team-workflows.json'})
        code = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        # Legacy SkillWorkflowExecutor loads the global catalog; the decomposer
        # uses the injected one. Freeze both, including external Markdown files.
        skills = {}
        configs = {'injected': self.config, 'legacy_workflows': settings}
        for label, config in configs.items():
            skills[label] = [{
                'path': str(_skill_path(filename).resolve()),
                'sha256': hashlib.sha256(_skill_path(filename).read_bytes()).hexdigest(),
            } for filename in config.intent_skill_files]
            skills[label + '_team'] = [{
                'path': str(_skill_path(filename).resolve()),
                'sha256': hashlib.sha256(_skill_path(filename).read_bytes()).hexdigest(),
            } for filename in config.team_skill_files]
        config_digests = {label: _hash({name: value for name, value in config.model_dump(mode='json').items()
                                      if type(config).model_fields[name].repr})
                          for label, config in configs.items()}
        names = ('llm_provider', 'llm_model_name', 'llm_temperature', 'llm_max_tokens',
                 'structured_llm_max_tokens', 'llm_max_retries', 'harness_max_calls',
                 'harness_run_timeout_seconds', 'team_child_max_calls', 'team_reserved_calls',
                 'team_max_parallel', 'team_plan_attempts', 'team_synthesis_attempts',
                 'context_window_tokens', 'team_context_ratio', 'harness_repair_max_rounds',
                 'harness_review_model', 'harness_review_reasoning_effort',
                 'harness_review_max_tokens', 'harness_review_timeout_seconds')
        fixture_files = {str(path.relative_to(self.fixture_root)): hashlib.sha256(path.read_bytes()).hexdigest()
                         for path in sorted(self.fixture_root.rglob('*')) if path.is_file()}
        def review_parameters(config):
            return {'provider': config.llm_provider, 'model': config.llm_model_name,
                    'reasoning_effort': self.review_reasoning_effort,
                    'temperature': None if self.review_reasoning_effort else 0,
                    'token_parameter': 'max_completion_tokens' if self.review_reasoning_effort else 'max_tokens',
                    'max_output_tokens': config.structured_llm_max_tokens,
                    'timeout_seconds': config.structured_llm_timeout_seconds,
                    'max_retries': config.llm_max_retries}
        return {'schema': self.evaluator_schema, 'fixture_sha256': self.fixture.digest,
                'fixture_file_sha256': fixture_files,
                'skill_sha256': skills, 'config_sha256': config_digests,
                'code_sha256': code, 'parameters': {name: getattr(self.config, name) for name in names},
                'prompt_sha256': {name: _hash(getattr(self.config, name)) for name in type(self.config).model_fields
                                  if 'prompt' in name or name.endswith('_instructions')},
                'runtime_review': {**review_parameters(self.review_config),
                    'configuration_source': 'HARNESS_REVIEW_*'},
                'quality_evaluator': {**review_parameters(self.quality_config), 'schema': SCHEMA_VERSION,
                    'configuration_source': 'HARNESS_REVIEW_*; independent prompt and verdict',
                    'prompt_sha256': hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
                    'quote_max_chars': QUOTE_MAX_CHARS,
                    'quote_schema': 'shared source-bound enums; full evidence retained',
                    'max_input_tokens': self.quality_max_input_tokens, 'max_calls_per_case': 1},
                'scope': 'live team/acceptance plus independent semantic audit; fixed route, frozen retrieval, deterministic in-process calculation'}

    @property
    def manifest(self):
        return deepcopy(self._manifest)

    def set_budget(self, budget):
        self.budget = budget

    def estimate_calls(self, workflow, cases):
        # Root Harness counts tools as well, making this a conservative ceiling.
        return len(cases) * (self.config.harness_max_calls + 1)

    def evaluate(self, workflow, cases):
        if not self.live:
            raise ValueError('Live benchmark execution requires explicit live=True')
        if self.budget is None:
            raise ValueError('Attach a shared model-call budget before evaluation')
        if self._capture_manifest() != self._manifest:
            raise ValueError('Benchmark implementation or pinned configuration changed during the experiment')
        manifest = workflow.model_dump(mode='json') if hasattr(workflow, 'model_dump') else deepcopy(workflow)
        if 'version' in manifest:
            manifest.pop('version')
        return [self._case(manifest, case) for case in cases]

    def _case(self, manifest, case):
        from app.bootstrap import create_runner
        from app.contracts import RunRequest
        from app.harness.memory import MemoryManager
        from app.runtime.models.client import LLMClient
        from app.runtime.storage import chat_store
        from app.contracts.team_workflow import TeamWorkflow
        from app.harness.evolution.semantic_quality import review_quality

        workflow = TeamWorkflow.model_validate(manifest)
        manifest = workflow.model_dump(mode='json')

        class IsolatedMemory(MemoryManager):
            def profile(self, *args, **kwargs): return {}
            def archive_context(self, *args, **kwargs): return ''
            def recall(self, *args, **kwargs): return ''
            def complete_turn(self, *args, **kwargs): return None

        identity = case['case_id']
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,99}', identity):
            raise ValueError('Benchmark case ID is not path-safe')
        path = self.artifact_dir / (_hash(manifest)[:12] + '-' + identity + '-' + uuid4().hex[:8])
        path.mkdir()
        config = self.config.model_copy(update={
            'team_workflow_spec': manifest, 'team_workflow_version': workflow.version, 'team_enabled': True,
            'intent_router_enabled': True, 'typesafe_api_key': 'benchmark-fixed-route',
            'chat_db_path': str(path / 'chat.sqlite'),
            'memory_index_dir': str(path / 'memory'), 'memory_wiki_root': str(path / 'wiki'),
            'memory_wiki_index_path': str(path / 'wiki.sqlite'), 'opik_outbox_path': str(path / 'opik.sqlite'),
        })
        store = _isolated_store(path / 'chat.sqlite')
        memory = IsolatedMemory(store=store, config=config)
        sink = _Sink()
        coordinator = _MeteredModel(LLMClient(config=config), self, 'coordinator', path, case)
        acceptance_model = _MeteredModel(LLMClient(config=self.review_config,
            reasoning_effort=self.review_reasoning_effort), self, 'acceptance', path, {})
        quality_model = _MeteredModel(LLMClient(config=self.quality_config,
            reasoning_effort=self.review_reasoning_effort), self, 'quality_evaluator', path, {})
        models = {'coordinator': coordinator, 'acceptance': acceptance_model}
        def member_model(role):
            model = _MeteredModel(LLMClient(config=config), self, role, path, case)
            models[role] = model
            return model
        request = RunRequest(case['query'], session_id='rsi-' + uuid4().hex,
                             user_id='rsi-benchmark', use_rag=True)
        self.budget_exhausted = False
        self.infrastructure_error = None
        started, before = time.monotonic(), self.total_model_calls
        runtime_duration, evaluator_duration = 0.0, 0.0
        failures, score, independent, raw = [], 0.0, {}, None
        quality = {'passed': False, 'failures': ['quality:not_run'], 'checks': {}, 'review': None}
        _write(path / 'input.json', {'case': case, 'workflow': manifest, 'fixture_sha256': self.fixture.digest,
            'evaluator_version': self.evaluator_version, 'evaluator_manifest': self.manifest, 'model': config.llm_model_name,
            'limits': {'harness_max_calls': config.harness_max_calls, 'timeout_seconds': config.harness_run_timeout_seconds,
                       'team_child_max_calls': config.team_child_max_calls},
            'excluded': ['intent routing quality', 'retrieval ranking', 'data freshness', 'Docker sandbox execution'],
            'financial_execution': 'existing deterministic sandbox_worker calculator, in-process on frozen inputs',
            'production_store_unchanged': str(chat_store._DB_PATH) != str(store._DB_PATH)})
        try:
            runner = create_runner(model=coordinator, review_model=acceptance_model, tools=FrozenTools(self.fixture, case),
                classifier=_FixedTeamClassifier(), memory=memory, event_sink=sink, config=config,
                member_model_factory=member_model, member_tools_factory=lambda role: FrozenTools(self.fixture, case))
            result = runner.run(request)
            runtime_duration = time.monotonic() - started
            raw = asdict(result)
            _write(path / 'result.json', raw)
            (path / 'answer.md').write_text(result.answer, encoding='utf-8')
            failures, score, independent = score_result(case, raw, self.fixture)
            citations, sources = quality_evidence(case, raw, self.fixture)
            quality_started = time.monotonic()
            try:
                quality = review_quality(quality_model, query=case['query'], answer=raw.get('answer') or '',
                    citations=citations, sources=sources, max_input_tokens=self.quality_max_input_tokens)
            finally:
                evaluator_duration = time.monotonic() - quality_started
            failures.extend(quality['failures'])
            # Fixed dimensions, not one weight per paragraph: answer verbosity
            # cannot dilute a bad claim or earn a larger numeric reward.
            independent['independent_checks']['quality:semantic'] = quality['passed']
            score = sum(independent['independent_checks'].values()) / len(independent['independent_checks'])
            if raw.get('execution', {}).get('strategy') != 'team':
                failures.append('execution:not_team')
            if result.workflow_status != 'complete':
                failures.append('acceptance:' + result.workflow_status)
                failures.extend('acceptance:hard:' + check['id'] for check in (raw.get('acceptance') or {}).get('gaps', [])
                                if not check['id'].startswith('semantic:'))
            if case.get('fault_injected') and not coordinator.injection_applied:
                failures.append('fault:not_applied')
            records = store.list_tool_results(request.session_id, request.user_id, run_ids=[result.run_id])
            _write(path / 'originals.json', [store.load_tool_result(request.session_id, request.user_id, row['id']) for row in records])
        except Exception as exc:
            from app.harness.evolution.budget import BudgetExceeded
            if isinstance(exc, BudgetExceeded) or self.budget_exhausted:
                raise BudgetExceeded('Benchmark budget exhausted during the case') from None
            if self.infrastructure_error is not None:
                _write(path / 'infrastructure_failure.json', {'error_type': 'ModelProviderError', 'error_code': self.infrastructure_error.code})
                raise self.infrastructure_error from None
            failures.append('execution:' + type(exc).__name__)
        finally:
            if raw is None:
                runtime_duration = time.monotonic() - started
            _write(path / 'events.json', sink.events)
            _write(path / 'quality.json', quality)
        if self.infrastructure_error is not None:
            _write(path / 'infrastructure_failure.json', {'error_type': 'ModelProviderError', 'error_code': self.infrastructure_error.code})
            raise self.infrastructure_error from None
        if self.budget_exhausted:
            from app.harness.evolution.budget import BudgetExceeded
            raise BudgetExceeded('Benchmark budget exhausted during a member activation')
        all_calls = self.total_model_calls - before
        evaluator_calls = quality_model.counter
        runtime_calls = all_calls - evaluator_calls
        token_names = ('prompt_tokens', 'completion_tokens', 'total_tokens')
        runtime_usage = {name: sum(int(model.usage.get(name, 0)) for model in models.values()) for name in token_names}
        acceptance_usage = {name: int(acceptance_model.usage.get(name, 0)) for name in token_names}
        evaluator_usage = {name: int(quality_model.usage.get(name, 0)) for name in token_names}
        all_duration = time.monotonic() - started
        evidence = {**independent, 'split': case['split'], 'fault_injected': bool(case.get('fault_injected')),
            'fault_applied': coordinator.injection_applied, 'fixture_sha256': self.fixture.digest,
            'artifact_dir': str(path), 'workflow_sha256': _hash(manifest), 'model': config.llm_model_name,
            'acceptance': raw.get('acceptance') if raw else None,
            'workflow_status': raw.get('workflow_status') if raw else None,
            'repair_events': [event for event in sink.events if 'repair' in event['kind']],
            'quality': quality, 'quality_artifact': str(path / 'quality.json'),
            'runtime_calls': runtime_calls, 'evaluator_calls': evaluator_calls, 'all_model_calls': all_calls,
            'acceptance_calls': acceptance_model.counter, 'acceptance_usage': acceptance_usage,
            'acceptance_model': self.review_config.llm_model_name, 'quality_model': self.quality_config.llm_model_name,
            'review_reasoning_effort': self.review_reasoning_effort,
            'runtime_duration_seconds': round(runtime_duration, 6),
            'acceptance_duration_seconds': round(acceptance_model.duration_seconds, 6),
            'evaluator_duration_seconds': round(evaluator_duration, 6),
            'all_duration_seconds': round(all_duration, 6),
            'runtime_usage': runtime_usage, 'evaluator_usage': evaluator_usage,
            'usage': {name: runtime_usage[name] + evaluator_usage[name] for name in token_names},
            'usage_note': 'runtime includes acceptance review; independent audit is separate; case.calls and duration_seconds measure runtime only; shared ledger charges every request; tokens include all successful provider calls',
            'limitations': 'single-issuer historical frozen evidence; independent semantic model review remains fallible; routing/retrieval excluded; controlled faults are not natural failure rates'}
        outcome = {'case_id': identity, 'passed': not failures, 'hard_failures': sorted({failure for failure in failures
                if not failure.startswith('topic:') and failure != 'acceptance:partial'}),
            'score': score, 'calls': runtime_calls,
            'duration_seconds': round(runtime_duration, 3),
            'failure_summary': '; '.join(sorted(set(failures)))[:2000], 'evidence': evidence}
        _write(path / 'evaluation.json', outcome)
        return outcome


def build_evaluator(*, fixture_root=None, artifact_dir, live=False, config=settings):
    if fixture_root is None:
        fixture_root = Path(__file__).resolve().parents[3] / 'benchmarks' / 'fixtures' / 'apple-fy2024'
    return TeamBenchmarkEvaluator(fixture_root=fixture_root, artifact_dir=artifact_dir, live=live, config=config)
