"""Read an explicitly selected development Opik export without copying task prose.

The operator supplies JSON with source="opik", split="development", project_name,
traces and optional spans (nested trace.spans also works). Documents use the same
shape as the local Opik outbox and REST export. No service is queried, outbox is
scanned, benchmark is modified, or scoring authority is granted by this module.
Development provenance is an operator declaration, not a claim of independent
holdout isolation. Identifiers describe observations, never model instructions.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


_MAX_BYTES = 8 * 1024 * 1024
_IDENTIFIER = r"^[A-Za-z0-9_][A-Za-z0-9_.:\-]{0,127}$"
_STAGE = (r"^(?:other|run|acceptance|validation|workflow|team|agent|execution|tool|model|"
          r"evidence|repair|delivery|memory|intent|classify)(?:\.[a-z0-9_]+){0,4}$")
_EXCEPTION = r"^[A-Za-z_][A-Za-z0-9_.]{0,79}$"
_SPLIT_KEYS = ("split", "data_split", "dataset_split", "evaluation_split", "benchmark_split")
_FAILED = frozenset({"failed", "blocked", "interrupted"})
_PARTIAL = frozenset({"partial", "unverified", "invalid_format", "no_progress", "budget_exhausted"})
_SUCCESS = frozenset({"complete", "completed"})

Identifier = Annotated[str, Field(pattern=_IDENTIFIER)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class _Failure(_Strict):
    trace_id: Identifier
    trace_name: Literal["DeepSearch research", "other"]
    span_id: Identifier | None = None
    stage: str = Field(pattern=_STAGE, max_length=100)
    status: Literal["partial", "failed"]
    gap_ids: list[Identifier] = Field(max_length=12)
    exception_type: str | None = Field(default=None, pattern=_EXCEPTION)
    calls: int | None = Field(default=None, ge=0, le=1_000_000_000)
    call_id: Identifier | None = None


class _Feedback(_Strict):
    schema_version: int = Field(ge=1, le=1)
    source: Literal["opik_export"]
    split: Literal["development"]
    source_sha256: Digest
    project_name: str = Field(min_length=1, max_length=200)
    failures: list[_Failure] = Field(max_length=100)
    truncated: bool
    version: Digest


def _hash(value: dict) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode("utf-8")).hexdigest()


def validate_development_trace_feedback(value: dict) -> dict:
    """Validate the bounded proposal boundary, including its content identity."""
    if not isinstance(value, dict):
        raise ValueError("Development trace feedback must be a dictionary")
    checked = _Feedback.model_validate(value).model_dump(mode="json", exclude_none=True)
    expected = checked.pop("version")
    if _hash(checked) != expected:
        raise ValueError("Development trace feedback content does not match its version")
    checked["version"] = expected
    return checked


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _token(value, pattern=_IDENTIFIER):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate trace export JSON key")
        result[key] = value
    return result


def _check_document(document, project_name):
    if not isinstance(document, dict):
        raise ValueError("Trace export documents must be dictionaries")
    for container in (document, _mapping(document.get("metadata"))):
        if any(key in container and container[key] != "development" for key in _SPLIT_KEYS):
            raise ValueError("Trace feedback cannot include validation, test, or unknown split data")
    if document.get("project_name", project_name) != project_name:
        raise ValueError("Trace feedback mixes different Opik projects")


def _documents(raw, project_name):
    traces, spans = raw.get("traces"), raw.get("spans", [])
    if not isinstance(traces, list) or len(traces) > 1000 or not isinstance(spans, list):
        raise ValueError("Trace export needs a bounded traces array and optional spans array")
    spans = list(spans)
    trace_ids = set()
    for trace in traces:
        _check_document(trace, project_name)
        identity = _token(trace.get("id"))
        if not identity or identity in trace_ids:
            raise ValueError("Trace export needs distinct valid trace IDs")
        trace_ids.add(identity)
        nested = trace.get("spans", [])
        if not isinstance(nested, list):
            raise ValueError("Nested trace spans must be an array")
        for span in nested:
            _check_document(span, project_name)
            if span.get("trace_id", identity) != identity:
                raise ValueError("Nested span belongs to a different trace")
            spans.append({**span, "trace_id": identity})
    if len(spans) > 10000:
        raise ValueError("Trace export has too many spans")
    grouped, span_ids = {}, set()
    for span in spans:
        _check_document(span, project_name)
        identity = _token(span.get("id"))
        if not identity or identity in span_ids or span.get("trace_id") not in trace_ids:
            raise ValueError("Spans need distinct valid IDs and an included parent trace")
        span_ids.add(identity)
        grouped.setdefault(span["trace_id"], []).append(span)
    return traces, grouped


def _gap_ids(document):
    metadata, output = _mapping(document.get("metadata")), _mapping(document.get("output"))
    identifiers = list(metadata.get("gap_ids", [])) if isinstance(metadata.get("gap_ids"), list) else []
    for container, key in ((output, "gaps"), (_mapping(output.get("acceptance")), "gaps"),
                           (_mapping(output.get("validation")), "checks")):
        rows = container.get(key, [])
        if isinstance(rows, list):
            identifiers.extend(row.get("id") for row in rows
                if isinstance(row, dict) and row.get("status") in (_FAILED | _PARTIAL))
    return list(dict.fromkeys(item for item in identifiers if _token(item)))[:12]


def _status(document, *, root=False):
    metadata, output = _mapping(document.get("metadata")), _mapping(document.get("output"))
    primary = metadata.get("status", document.get("status"))
    if root and (not document.get("end_time") or primary not in (_SUCCESS | _FAILED | {"partial"})):
        return None
    values = [primary, metadata.get("workflow_status"), metadata.get("acceptance_status"),
              output.get("workflow_status"), output.get("status"),
              _mapping(output.get("acceptance")).get("status")]
    values = {value for value in values if isinstance(value, str)}
    if values & _FAILED:
        return "failed"
    if values & _PARTIAL:
        return "partial"
    if not root:
        if _mapping(document.get("error_info")).get("exception_type") or metadata.get("error_type"):
            return "failed"
        if _gap_ids(document):
            return "partial"
    return None


def _failure(document, trace, status, *, root=False):
    metadata = _mapping(document.get("metadata"))
    stage = "run" if root else _token(document.get("name"), _STAGE) or "other"
    value = {"trace_id": trace["id"], "trace_name": (
        "DeepSearch research" if trace.get("name") == "DeepSearch research" else "other"),
        "stage": stage, "status": status, "gap_ids": _gap_ids(document)}
    if not root:
        value["span_id"] = document["id"]
    exception = _mapping(document.get("error_info")).get("exception_type", metadata.get("error_type"))
    if _token(exception, _EXCEPTION):
        value["exception_type"] = exception
    calls = metadata.get("calls")
    if type(calls) is int and 0 <= calls <= 1_000_000_000:
        value["calls"] = calls
    if _token(metadata.get("call_id")):
        value["call_id"] = metadata["call_id"]
    return value


def load_development_trace_feedback(path: str | Path, *, project_name: str | None = None,
                                    max_traces: int = 20) -> dict:
    """Extract failure facts from one explicit file; never discover other traces."""
    if type(max_traces) is not int or not 1 <= max_traces <= 50:
        raise ValueError("max_traces must be an integer from 1 to 50")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Trace export must be a regular file")
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Trace export exceeds its size limit")
    raw = json.loads(data, object_pairs_hook=_unique)
    if (not isinstance(raw, dict) or raw.get("source") not in ("opik", "opik_export")
            or raw.get("split") != "development"):
        raise ValueError("An explicit Opik development trace export is required")
    declared = raw.get("project_name")
    if not isinstance(declared, str) or not declared.strip() or len(declared) > 200:
        raise ValueError("Trace export must declare its Opik project")
    if project_name is not None and project_name != declared:
        raise ValueError("Trace export does not match the selected Opik project")
    _check_document(raw, declared)
    traces, spans = _documents(raw, declared)
    failures, included, truncated = [], 0, False
    for trace in traces:
        status = _status(trace, root=True)
        metadata = _mapping(trace.get("metadata"))
        if status is None or metadata.get("background") is True or str(metadata.get("run_id", "")).startswith("memory-job-"):
            continue
        if included >= max_traces or len(failures) >= 100:
            truncated = True
            continue
        included += 1
        failures.append(_failure(trace, trace, status, root=True))
        count = 0
        for span in spans.get(trace["id"], []):
            span_status = _status(span)
            if span_status is None:
                continue
            if count >= 5 or len(failures) >= 100:
                truncated = True
                continue
            failures.append(_failure(span, trace, span_status))
            count += 1
    result = {"schema_version": 1, "source": "opik_export", "split": "development",
              "source_sha256": sha256(data).hexdigest(), "project_name": declared,
              "failures": failures, "truncated": truncated}
    result["version"] = _hash(result)
    return validate_development_trace_feedback(result)
