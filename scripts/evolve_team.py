"""Run a bounded offline workflow experiment (model requests require --live).

Example: python -m scripts.evolve_team --cases benchmarks/team-workflows.json \
    --output /tmp/team-evolution --live --max-candidates 2 --max-model-calls 400

The serving workflow changes only with --promote and independent validation, test,
and natural-case improvement gates. Candidate/evaluator source code is never edited.
"""
from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path

from app.config import settings
from app.harness.evolution.runner import EvolutionRunner, load_case_splits
from app.runtime.storage.workflow_store import WorkflowStore, resolve_team_workflow


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--fixture-root', type=Path)
    parser.add_argument('--store', type=Path, help='Version store; defaults to configured runtime store')
    parser.add_argument('--parent-strategy', help='Reuse a validated development strategy hash in output/strategies')
    parser.add_argument('--trace-feedback', type=Path, help='Explicit Opik development-only trace export')
    parser.add_argument('--max-candidates', type=int, default=settings.rsi_max_candidates)
    parser.add_argument('--max-model-calls', type=int, default=settings.rsi_max_model_calls)
    parser.add_argument('--max-operations', type=int, default=settings.rsi_max_operations)
    parser.add_argument('--max-cost-ratio', type=float, default=settings.rsi_max_cost_ratio)
    parser.add_argument('--min-call-reduction', type=float, default=settings.rsi_min_call_reduction)
    parser.add_argument('--live', action='store_true', help='Explicitly allow configured model requests')
    parser.add_argument('--promote', action='store_true', help='Activate only after independent gates pass')
    args = parser.parse_args(argv)
    if not args.live:
        parser.error('Model requests require explicit --live; inspect --help before running')
    if args.max_model_calls < 1 or args.max_operations < 1 or not 0 <= args.max_candidates <= 100:
        parser.error('Budgets must be positive and max-candidates must be between zero and 100')
    if not 1 <= args.max_cost_ratio < float('inf') or not 0 < args.min_call_reduction <= 1:
        parser.error('Cost ratio must be finite and >=1; call reduction must be in (0,1]')
    if args.promote and (settings.team_workflow_version != 'active' or settings.team_workflow_spec):
        parser.error('--promote requires TEAM_WORKFLOW_VERSION=active and TEAM_WORKFLOW_SPEC={}; pinned serving versions cannot auto-activate')
    store_root = args.store or Path(getattr(settings, 'team_workflow_store_path', 'data/workflows'))
    try:
        cases = load_case_splits(args.cases)
        EvolutionRunner._validate_cases(cases)
        trace_feedback = None
        if args.trace_feedback:
            from app.harness.evolution.trace_feedback import load_development_trace_feedback
            trace_feedback = load_development_trace_feedback(args.trace_feedback)
        module = importlib.import_module('app.harness.evolution.team_benchmark')
        evaluator = module.build_evaluator(fixture_root=args.fixture_root,
                                           artifact_dir=args.output / 'artifacts', live=True)
        proposer = getattr(evaluator, 'proposer', None) or evaluator.model
        baseline = resolve_team_workflow(settings.model_copy(update={'team_workflow_store_path': str(store_root)}))
        runner = EvolutionRunner(proposer, evaluator.evaluate, WorkflowStore(store_root), args.output,
            evaluator_version=evaluator.evaluator_version, max_candidates=args.max_candidates,
            max_model_calls=args.max_model_calls, max_operations=args.max_operations,
            max_cost_ratio=args.max_cost_ratio, min_call_reduction=args.min_call_reduction,
            manifest=getattr(evaluator, 'manifest', {}),
            parent_strategy=args.parent_strategy, trace_feedback=trace_feedback, fallback_workflow=baseline)
        result = runner.run(cases, baseline=baseline, promote=args.promote)
    except Exception as exc:
        # Configuration/transport errors may contain credentials; never echo their payloads.
        print(json.dumps({'status': 'setup_error', 'error_type': type(exc).__name__}))
        return 2
    summary = {key: result.get(key) for key in ('status', 'baseline_version',
        'selected_version', 'promoted', 'promotion_eligible', 'audit_path', 'budget')}
    summary.update(workflow_store=str(store_root.resolve()),
                   runtime_selector=getattr(settings, 'team_workflow_version', 'baseline'))
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if result['status'] in {'selected', 'promoted', 'no_improvement'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
