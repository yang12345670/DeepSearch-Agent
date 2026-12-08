"""Read and edit the verified owner's preference Wiki."""
from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.api.admission import public_mutation
from app.api.security import Principal, require_principal
from app.bootstrap import get_memory_manager
from app.config import settings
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
def get_preferences(
    response: Response, principal: Principal = Depends(require_principal),
    memory: MemoryManager = Depends(preference_memory),
) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    try:
        return memory.preference_page(principal.user_id)
    except Exception:
        logger.exception('Preference page could not be loaded')
        raise HTTPException(status_code=503, detail='暂时无法读取偏好，请稍后重试。') from None


@router.put('/preferences')
def edit_preference(
    edit: PreferenceEdit, response: Response, principal: Principal = Depends(require_principal),
    memory: MemoryManager = Depends(preference_memory),
) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    with public_mutation(principal, config=settings):
        try:
            return memory.update_preference(principal.user_id, **edit.model_dump())
        except PreferenceConflict:
            raise HTTPException(status_code=409, detail='这条偏好已在别处更新。请查看最新内容后再保存。') from None
        except ValueError:
            raise HTTPException(status_code=422, detail='偏好的内容或适用范围无效，请检查后重试。') from None
        except Exception:
            logger.exception('Preference edit could not be saved')
            raise HTTPException(status_code=503, detail='偏好保存失败，请重新读取并核对当前内容。') from None
