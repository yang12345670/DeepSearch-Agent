"""Canonical Wiki memory API scoped to the verified owner."""
from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.api.admission import public_mutation
from app.api.security import Principal, require_principal
from app.bootstrap import get_memory_manager
from app.config import settings
from app.harness.memory.preference_scope import SCOPES
from app.harness.memory.preference_wiki import FIELDS

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/memory', tags=['Memory'])
Category = Literal['preferences', 'background', 'interests', 'projects', 'research', 'experience']
Scope = Literal['global', 'financial_analysis', 'company_research', 'concept_explanation']
VerifiedPrincipal = Annotated[Principal, Depends(require_principal)]
State = Literal['candidate', 'active', 'disputed', 'inactive', 'superseded', 'deleted']
Revision = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Validity = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
CATEGORY_LABELS = {'preferences': '交互与分析偏好', 'background': '用户背景', 'interests': '研究方向',
                   'projects': '项目与约束', 'research': '研究结论', 'experience': '分析经验'}


class ItemCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    category: Category
    scope: Scope = 'global'
    subject_id: Annotated[StrictStr, Field(min_length=1, max_length=200)] = 'general'
    key: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    title: Annotated[StrictStr, Field(max_length=200)] = ''
    content: Annotated[StrictStr, Field(min_length=1, max_length=4000)]
    value: StrictInt | Annotated[StrictStr, Field(max_length=4000)] | None = None
    valid_from: Validity | None = None
    valid_to: Validity | None = None


class ItemEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    expected_revision: Revision
    title: Annotated[StrictStr, Field(max_length=200)] | None = None
    content: Annotated[StrictStr, Field(min_length=1, max_length=4000)] | None = None
    value: StrictInt | Annotated[StrictStr, Field(max_length=4000)] | None = None
    valid_from: Validity | None = None
    valid_to: Validity | None = None


class ItemAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['lock', 'unlock', 'pause', 'resume', 'confirm', 'delete', 'erase', 'restore']
    expected_revision: Revision


class PolicyEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    category: Literal['*', 'preferences', 'background', 'interests', 'projects', 'research', 'experience']
    enabled: bool


def memory_access():
    manager = get_memory_manager()
    if not manager.wiki_enabled:
        raise HTTPException(503, 'Wiki 记忆已关闭，请使用当前启用的偏好管理入口。')
    return manager


def _json(value):
    return value.model_dump(mode='json') if hasattr(value, 'model_dump') else value


def _read_only(response):
    response.headers['Cache-Control'] = 'no-store'


def _call(operation):
    from app.harness.memory.service import MemoryConflict, MemorySuppressed
    try:
        return operation()
    except (MemoryConflict, MemorySuppressed):
        raise HTTPException(409, '内容或学习状态已经变更。请刷新核对，未保存的草稿可以保留。') from None
    except (ValueError, TypeError):
        raise HTTPException(422, '记忆内容或操作无效，请检查后重试。') from None
    except PermissionError:
        raise HTTPException(403, '当前不能访问或更新这条记忆。') from None
    except HTTPException:
        raise
    except Exception:
        logger.exception('Wiki memory operation failed')
        raise HTTPException(503, '记忆服务暂时不可用，请稍后刷新核对。') from None


@router.get('/catalog')
def catalog(response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    return {'categories': [{'id': key, 'label': value} for key, value in CATEGORY_LABELS.items()],
            'scopes': SCOPES, 'fields': FIELDS, 'poll_seconds': memory.config.memory_ui_poll_seconds,
            'auto_learning_enabled': memory.config.memory_auto_learning_enabled}


@router.get('/items')
def items(response: Response, principal: VerifiedPrincipal, category: Category | None = None, status: State | None = None,
          cursor: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200), memory=Depends(memory_access)):
    _read_only(response)
    rows = _call(lambda: memory.memory_service().list_items(principal.user_id, category=category, status=status))
    rows = [_json(row) for row in rows]
    return {'items': rows[cursor:cursor + limit],
            'next_cursor': cursor + limit if len(rows) > cursor + limit else None}


@router.post('/items', status_code=201)
def create_item(body: ItemCreate, response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    patch = body.model_dump()
    if patch['value'] is None:
        patch['value'] = patch['content']
    patch.update(op='create', status='active', origin='user_edit')
    with public_mutation(principal, config=settings):
        return _json(_call(lambda: memory.memory_service().apply_patch(principal.user_id, patch, actor='user')))


@router.get('/items/{item_id}')
def read_item(item_id: str, response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    item = _call(lambda: memory.memory_service().get_item(principal.user_id, item_id))
    if item is None:
        raise HTTPException(404, '这条记忆不存在或已清除。')
    return _json(item)


@router.patch('/items/{item_id}')
def edit_item(item_id: str, body: ItemEdit, response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    with public_mutation(principal, config=settings):
        service = memory.memory_service()
        current = _call(lambda: service.get_item(principal.user_id, item_id))
        if current is None:
            raise HTTPException(404, '这条记忆不存在或已清除。')
        current = _json(current)
        patch = {key: current[key] for key in ('category', 'scope', 'subject_id', 'key', 'value', 'content', 'title')}
        patch.update(body.model_dump(exclude_unset=True, exclude={'expected_revision'}))
        patch.update(op='revise', item_id=item_id, status='active', origin='user_edit')
        return _json(_call(lambda: service.apply_patch(principal.user_id, patch, body.expected_revision, actor='user')))


@router.post('/items/{item_id}/actions')
def act_on_item(item_id: str, body: ItemAction, response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    with public_mutation(principal, config=settings):
        return _json(_call(lambda: memory.memory_service().act(principal.user_id, item_id, body.action, body.expected_revision)))


@router.get('/items/{item_id}/history')
def item_history(item_id: str, response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    service = memory.memory_service()
    return {'history': _call(lambda: service.history(principal.user_id, item_id)),
            'usage': _call(lambda: service.usages(principal.user_id, item_id))}


@router.get('/activity')
def activity(response: Response, principal: VerifiedPrincipal, after: int = Query(0, ge=0), memory=Depends(memory_access)):
    _read_only(response)
    return {'events': _call(lambda: memory.memory_jobs().activity(principal.user_id, after=after))}


@router.get('/jobs')
def jobs(response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    rows = _call(lambda: memory.memory_jobs().list_jobs(principal.user_id, limit=50))
    keys = ('id', 'kind', 'status', 'session_id', 'attempts', 'created_at', 'updated_at', 'due_at',
            'last_error', 'error_type', 'result', 'usage', 'turn_count', 'turn_threshold')
    # Full internal job payloads include original chat/evidence. The status page
    # needs progress only; never echo proposals or credential-bearing sources.
    summaries = []
    for row in rows:
        summary = {k: row[k] for k in keys if k in row}
        # The queue stores exception type names, never exception messages.
        if row.get('error'):
            summary['error_type'] = row['error']
        summaries.append(summary)
    return {'jobs': summaries}


def _policy_response(memory, policy):
    return {'policy': policy,
            'automatic_learning_available': memory.config.memory_auto_learning_enabled}


@router.get('/policy')
def policy(response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    return _policy_response(memory, _call(lambda: memory.memory_jobs().policy(principal.user_id)))


@router.put('/policy')
def set_policy(body: PolicyEdit, response: Response, principal: VerifiedPrincipal, memory=Depends(memory_access)):
    _read_only(response)
    if body.enabled and not memory.config.memory_auto_learning_enabled:
        raise HTTPException(409, '自动学习已在服务配置中关闭。')
    with public_mutation(principal, config=settings):
        updated = _call(lambda: memory.memory_jobs().set_policy(principal.user_id, body.category, body.enabled))
        return _policy_response(memory, updated)


@router.get('/export')
def export(principal: VerifiedPrincipal, memory=Depends(memory_access)):
    content = _call(lambda: memory.memory_service().export(principal.user_id))
    return Response(content, media_type='text/markdown', headers={
        'Cache-Control': 'no-store', 'Content-Disposition': 'attachment; filename="memory-wiki.md"'})
