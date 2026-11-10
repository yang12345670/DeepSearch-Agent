"""Preference Wiki for the existing single-user local browser demo.

The browser and its chat requests use the server's default owner. A caller may
not choose another owner or manufacture chat provenance through this API.
Account authentication can later replace this boundary with an identity
dependency without changing the per-user memory service.
"""
from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.bootstrap import get_memory_manager
from app.harness.memory.manager import MemoryManager
from app.harness.memory.preference_wiki import PreferenceConflict

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/memory', tags=['Memory'])


class PreferenceEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scope: Literal['global', 'financial_analysis', 'company_research', 'concept_explanation']
    key: Literal['reporting_years', 'response_language', 'detail_level', 'output_format', 'research_focus']
    value: StrictInt | Annotated[StrictStr, Field(max_length=200)] | None
    expected_revision: Annotated[StrictStr, Field(min_length=1, max_length=64)] | None


def preference_memory() -> MemoryManager:
    return get_memory_manager()


@router.get('/preferences')
def get_preferences(response: Response, memory: MemoryManager = Depends(preference_memory)) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    try:
        return memory.preference_page('default')
    except Exception:
        logger.exception('Preference page could not be loaded')
        raise HTTPException(status_code=503, detail='暂时无法读取偏好，请稍后重试。') from None


@router.put('/preferences')
def edit_preference(edit: PreferenceEdit, response: Response,
                    memory: MemoryManager = Depends(preference_memory)) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    try:
        return memory.update_preference('default', **edit.model_dump())
    except PreferenceConflict:
        raise HTTPException(status_code=409, detail='这条偏好已在别处更新。请查看最新内容后再保存。') from None
    except ValueError:
        raise HTTPException(status_code=422, detail='偏好的内容或适用范围无效，请检查后重试。') from None
    except Exception:
        logger.exception('Preference edit could not be saved')
        raise HTTPException(status_code=503, detail='偏好保存失败，请重新读取并核对当前内容。') from None
