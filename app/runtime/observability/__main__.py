"""Operational status/flush: python -m app.runtime.observability --flush."""
import argparse
import json

from app.config import settings
from . import close, flush, lookup_trace, snapshot


def main():
    parser = argparse.ArgumentParser(description='Inspect or flush the private Opik outbox')
    parser.add_argument('--flush', action='store_true')
    parser.add_argument('--timeout', type=float, default=10)
    parser.add_argument('--run-id')
    arguments = parser.parse_args()
    try:
        result = flush(settings, arguments.timeout) if arguments.flush else snapshot(settings)
        if arguments.run_id:
            result['trace'] = lookup_trace(settings, arguments.run_id)
        print(json.dumps(result, ensure_ascii=False))
        return int(arguments.flush and result['pending'] > 0)
    finally:
        close(settings)


if __name__ == '__main__':
    raise SystemExit(main())
