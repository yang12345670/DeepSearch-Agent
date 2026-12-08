"""Evaluate the single Jev routing decision without executing tools or reports.

Run from the repository root: python -m scripts.evaluate_intents
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from app.agent.intent_router import IntentRouter
from app.config import PROJECT_ROOT, settings
from app.contracts import ModelProviderError
from app.runtime.models.typesafe import TypesafeClient
from app.harness.history import bounded_history


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['jev'], default='jev',
                        help='Jev is the only routing provider; no fallback calls are made')
    parser.add_argument('--suite', choices=['routing', 'skills', 'all'], default='all')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--output', type=Path, help='Optional local JSON results path')
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error('--limit must be positive')
    if not settings.typesafe_api_key.strip():
        parser.error('Set TYPESAFE_API_KEY in local .env before live Jev evaluation')

    paths = []
    if args.suite in {'routing', 'all'}:
        paths.append(PROJECT_ROOT / 'skills/intent-routing-cases.json')
    if args.suite in {'skills', 'all'}:
        paths.append(PROJECT_ROOT / 'skills/evaluation-cases.json')
    cases = [case for path in paths for case in json.loads(path.read_text())['cases']]
    if args.limit:
        cases = cases[:args.limit]
    config = settings.model_copy(update={'intent_router_enabled': True})
    router = IntentRouter(classifier=TypesafeClient(config), history_builder=bounded_history, config=config)
    results = []
    for case in cases:
        start = time.monotonic()
        expected = case['expected']['route']
        try:
            decision = router.route(case['query'], case.get('history'))
            row = {'passed': decision.route == expected, 'unavailable': False, **decision.to_dict()}
        except ModelProviderError as exc:
            row = {'passed': False, 'unavailable': True, 'route': None, 'source': 'jev',
                   'error_code': exc.code}
        row.update(id=case['id'], expected_route=expected,
                   elapsed_seconds=round(time.monotonic() - start, 3))
        results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    summary = {'provider': 'jev', 'model': config.typesafe_model,
               'total': len(results), 'passed': sum(r['passed'] for r in results),
               'unavailable': sum(r['unavailable'] for r in results),
               'note': 'One highest-probability route per case; no threshold or fallback. '
                       'Routing-only evaluation does not establish tool or answer correctness.'}
    print(json.dumps({'summary': summary}, ensure_ascii=False))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({'summary': summary, 'results': results}, ensure_ascii=False, indent=2) + '\n')
    return 0 if summary['passed'] == summary['total'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
