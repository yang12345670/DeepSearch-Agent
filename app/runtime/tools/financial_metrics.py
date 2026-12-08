"""Registered financial calculator; all arithmetic executes in Docker."""
from app.runtime.tools import register_tool
from app.runtime.sandbox.tools import calculate_snapshot
from sandbox_worker.metrics import _METRICS


@register_tool(
    name="calculate_metrics",
    description=(
        "Calculate annual financial percentages from a dataset_id returned by get_financials. "
        "Reads saved facts directly; never supply or retype amounts. Returns formulas and full "
        "input evidence. Missing or incompatible periods, units or filing versions are unavailable."
    ),
    parameters={
        "type": "object",
        "properties": {
            "dataset_id": {"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "Snapshot ID returned by get_financials."},
            "metrics": {
                "type": "array", "items": {"type": "string", "enum": list(_METRICS)},
                "minItems": 1, "uniqueItems": True,
                "description": "Defaults to the configured financial calculation metric list.",
            },
        },
        "required": ["dataset_id"], "additionalProperties": False,
    },
)
def calculate_metrics(dataset_id: str, metrics: list[str] | None = None) -> dict:
    return calculate_snapshot(dataset_id, metrics)
