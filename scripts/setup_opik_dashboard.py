"""Create/check the managed native Opik dashboard, optionally backfilling metrics."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Read-only check of managed configuration')
    mode.add_argument('--backfill', action='store_true', help='Backfill stored task metrics and flush before setup')
    arguments = parser.parse_args()
    # Import after parsing so --help works without loading application secrets.
    settings = None
    try:
        from app.config import settings
        from app.runtime.observability.dashboard import ensure_dashboard
        pending = 0
        if arguments.backfill:
            from app.runtime.observability import backfill_dashboard_metrics, flush
            result = backfill_dashboard_metrics(settings)
            state = flush(settings, 30)
            pending = int(state.get('pending', 0))
            safe_counts = ({key: value for key, value in result.items()
                            if isinstance(value, (int, bool))} if isinstance(result, dict)
                           else {'updated': result} if isinstance(result, int) else {})
            print(json.dumps({'backfill': safe_counts, 'pending': pending}, ensure_ascii=False))
        result = ensure_dashboard(settings, check=arguments.check)
        print(json.dumps(result, ensure_ascii=False))
        return int(pending > 0 or result['status'] in {'missing', 'drifted'})
    except Exception as error:
        from app.runtime.observability.dashboard import DashboardError
        message = str(error) if isinstance(error, DashboardError) else 'Configuration or dashboard operation failed'
        print('Opik dashboard: ' + message, file=sys.stderr)
        return 1
    finally:
        if arguments.backfill and settings is not None:
            from app.runtime.observability import close
            close(settings)


if __name__ == '__main__':
    sys.exit(main())
