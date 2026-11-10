"""Run routing effect cases against live Jev or the existing LLM fallback.

Does not execute financial tools or generate reports. Model calls may incur fees.
Run from the repository root: python -m scripts.evaluate_intents --provider jev
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from app.agent.intent_router import IntentRouter, RoutingDecision
from app.config import PROJECT_ROOT, settings
from app.runtime.models.client import LLMClient
from app.runtime.models.typesafe import TypesafeClient
from app.harness.history import bounded_history


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['jev', 'fallback', 'auto'], default='jev',
                        help='jev requires a key and disables LLM fallback; fallback explicitly tests LLM only')
    parser.add_argument('--suite', choices=['routing', 'skills', 'all'], default='all')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--output', type=Path, help='Optional local JSON results path')
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error('--limit must be positive')
    if args.provider == 'jev' and not settings.typesafe_api_key.strip():
        parser.error('Set TYPESAFE_API_KEY in local .env before live Jev evaluation')

    paths = []
    if args.suite in {'routing', 'all'}:
        paths.append(PROJECT_ROOT / 'skills/intent-routing-cases.json')
    if args.suite in {'skills', 'all'}:
        paths.append(PROJECT_ROOT / 'skills/evaluation-cases.json')
    cases = [case for path in paths for case in json.loads(path.read_text())['cases']]
    if args.limit:
        cases = cases[:args.limit]

    class JevOnlyRouter(IntentRouter):
        def _fallback(self, state, reason, **diagnostics):
            # An abstention is attributed to Jev, never to an LLM we did not call.
            return RoutingDecision('clarify', None, 'jev', reason_code=reason, **diagnostics)

    config = settings.model_copy(update={
        'intent_router_enabled': True,
        **({'typesafe_api_key': ''} if args.provider == 'fallback' else {}),
    })
    router = (JevOnlyRouter(None, classifier=TypesafeClient(config), history_builder=bounded_history, config=config) if args.provider == 'jev'
              else IntentRouter(LLMClient(), classifier=TypesafeClient(config), history_builder=bounded_history, config=config))
    results = []
    for case in cases:
        start = time.monotonic()
        decision = router.route(case['query'], case.get('history'))
        expected = case['expected']
        expected_status = expected.get('status', 'skill')
        expected_route = expected.get('route') if expected_status == 'skill' else None
        unavailable = (decision.reason_code.endswith('_fallback_unavailable')
                       or decision.reason_code.endswith('_fallback_invalid')
                       or (decision.source == 'jev' and decision.reason_code.startswith(
                           ('jev_unavailable', 'jev_invalid_response'))))
        # In Jev-only mode a deliberate abstention is legitimate, not an API failure.
        if args.provider == 'jev' and decision.reason_code.startswith(('jev_low_probability', 'jev_uncertain_applicability')):
            unavailable = False
        passed = (not unavailable and decision.status == expected_status
                  and decision.skill_id == expected_route)
        row = {'id': case['id'], 'passed': passed, 'unavailable': unavailable,
               'expected_status': expected_status, 'expected_route': expected_route,
               'elapsed_seconds': round(time.monotonic() - start, 3), **decision.to_dict()}
        results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    summary = {'provider': args.provider,
               'models': ({'jev': config.typesafe_model, 'llm_fallback': settings.llm_model_name}
                          if args.provider == 'auto' else
                          {args.provider: config.typesafe_model if args.provider == 'jev' else settings.llm_model_name}),
               'sources': {source: sum(row['source'] == source for row in results)
                           for source in sorted({row['source'] for row in results})},
               'total': len(results), 'passed': sum(r['passed'] for r in results),
               'unavailable': sum(r['unavailable'] for r in results),
               'note': 'Routing-only evaluation; does not establish tool or answer correctness.'}
    print(json.dumps({'summary': summary}, ensure_ascii=False))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({'summary': summary, 'results': results}, ensure_ascii=False, indent=2) + '\n')
    return 0 if summary['passed'] == summary['total'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
