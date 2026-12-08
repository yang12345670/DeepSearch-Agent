"""Validated development-only lessons reusable by an explicitly named parent hash."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


CLAIM = 'Versioned development lessons; not proven recursive meta-optimization'
DIGEST = r'^[0-9a-f]{64}$'


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True,
                              allow_inf_nan=False)


class _Summary(_Strict):
    cases: int = Field(ge=0)
    passed: int = Field(ge=0)
    score: float = Field(ge=0)
    calls: int = Field(ge=0)
    duration_seconds: float = Field(ge=0)
    hard_failures: int = Field(ge=0)


class _Gate(_Strict):
    accepted: bool
    reasons: list[Literal['case_identity_mismatch', 'hard_failure', 'regression',
                          'cost_bound', 'no_objective_improvement']]
    baseline: _Summary
    candidate: _Summary
    objective: Literal['successful_cases', 'call_reduction', 'unchanged']


class _Lesson(_Strict):
    version: str | None = Field(default=None, pattern=DIGEST)
    hypothesis: str | None = Field(default=None, min_length=1, max_length=2000)
    predicted_effect: str | None = Field(default=None, min_length=1, max_length=2000)
    status: Literal['development_accepted', 'development_rejected', 'invalid_candidate',
                    'evaluation_error', 'no_op']
    development_gate: _Gate | None = None


class StrategySnapshot(_Strict):
    # Version 1 did not enforce inherited development provenance at reuse time.
    schema_version: Literal[2]
    parent_version: str | None = Field(pattern=DIGEST)
    system_prompt_version: str = Field(pattern=DIGEST)
    evaluator_version: str = Field(min_length=1)
    development_case_set_version: str = Field(pattern=DIGEST)
    development_lessons: list[_Lesson] = Field(max_length=32)
    claim: Literal[CLAIM]


def load_parent_strategy(output_dir: Path, version: str, *, system_prompt_version: str,
                         evaluator_version: str) -> dict:
    # Validate the identifier before using it to form a local path.
    if not isinstance(version, str) or len(version) != 64 or any(c not in '0123456789abcdef' for c in version):
        raise ValueError('Parent strategy must be a SHA256 identifier')
    directory = output_dir / 'strategies'
    path = directory / f'{version}.json'
    if directory.is_symlink() or path.is_symlink():
        raise ValueError('Parent strategy must be an immutable local artifact')
    if path.stat().st_size > 512 * 1024:
        raise ValueError('Parent strategy exceeds the bounded lesson size')
    raw = json.loads(path.read_text(encoding='utf-8'))
    serialized = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if hashlib.sha256(serialized.encode()).hexdigest() != version:
        raise ValueError('Parent strategy content hash does not match')
    value = StrategySnapshot.model_validate(raw)
    if value.system_prompt_version != system_prompt_version:
        raise ValueError('Parent strategy uses a different immutable proposal prompt')
    if value.evaluator_version != evaluator_version:
        raise ValueError('Parent strategy uses a different immutable evaluator')
    return value.model_dump(mode='json', exclude_none=True)
