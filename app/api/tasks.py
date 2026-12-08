"""Owned durable task controls and safe browser projections."""
from __future__ import annotations
import asyncio
from dataclasses import asdict
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.admission import admit_public_run, release_run
from app.api.chat_service import present_result
from app.api.schemas import ChatRequest
from app.api.security import Principal, require_principal
from app.contracts import AgentResult, RunRequest
from app.runtime.execution.configuration import settings_snapshot
from app.runtime.storage.task_store import TaskNotFound, TaskConflict, TaskCancelled, TaskStale, TaskBudgetExceeded
from app.runtime.user_space import config_for_user

router = APIRouter()
_ERRORS = {
    'rate_limit': '模型服务繁忙，自动重试后仍未完成，可以稍后继续。',
    'quota': '模型服务 API 额度或余额不足，请联系管理员充值 API 余额或检查计费额度后重试。',
    'authentication': '模型凭证不可用，修正本地配置后可以继续。',
    'configuration_changed': '任务对应的代码或配置已改变，请恢复原版本后继续，或发起新任务。',
    'replay_mismatch': '保存的步骤与当前执行不一致，已停止以避免重复操作。',
    'invalid_snapshot': '保存的任务数据无法安全恢复。',
    'budget_exhausted': '任务已达到调用或时间预算，请缩小范围后发起新任务。',
    'retry_exhausted': '任务已达到继续次数上限，请发起新任务。',
    'resume_expired': '任务等待继续已过期，请发起新任务。',
    'execution_history_missing': 'Temporal 执行历史不可用，任务未被重新运行。',
}


class TaskRequest(ChatRequest):
    client_request_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')


class ResumeRequest(BaseModel):
    expected_generation: int = Field(ge=0)
    command_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')


def service_for(request: Request):
    service = getattr(request.app.state, 'task_service', None)
    if service is None:
        raise HTTPException(503, '任务服务正在启动，请稍后重试。')
    return service


def task_error(exc):
    if isinstance(exc, TaskNotFound):
        return HTTPException(404, 'Task not found')
    if isinstance(exc, TaskBudgetExceeded):
        return HTTPException(429, '任务数量或继续次数已达到限制，请稍后再试。')
    return HTTPException(409, '任务状态已变化，或相同请求标识对应不同内容，请刷新后重试。')


def task_view(store, row, config, *, after=0):
    events = store.events(row['task_id'])
    intent = store.snapshot(row['task_id'], 'intent')
    execution = store.snapshot(row['task_id'], 'execution')
    progress = None
    phase = row['execution_status']
    for event in events:
        if event['event'] in {'intent', 'routing'}:
            intent = event['data'] or None
        elif event['event'] == 'execution':
            execution = event['data']
        elif event['event'] in {'progress', 'validation', 'repair'}:
            progress = event['data']
            phase = progress.get('phase', phase)
    result = None
    if row['execution_status'] == 'completed':
        saved = store.snapshot(row['task_id'], 'result')
        if saved:
            result = present_result(AgentResult(**saved), config=config).model_dump()
            intent, execution = result.get('intent'), result.get('execution')
    if row['execution_status'] in {'completed', 'cancelled', 'failed', 'cancelling', 'waiting_retry', 'queued'}:
        phase = row['execution_status']
    code = row.get('error_code')
    return {
        'task_id': row['task_id'], 'session_id': row['session_id'],
        'execution_status': row['execution_status'], 'phase': phase,
        'query': row['request'].get('query', ''),
        'created_at': row['created_at'], 'updated_at': row['updated_at'],
        'generation': row['generation'], 'resume_count': row['resume_count'],
        'error': {'code': code, 'message': _ERRORS.get(code, '任务暂时未能完成，可以稍后继续或查看状态。')} if code else None,
        'intent': intent, 'execution': execution, 'progress': progress, 'result': result,
        'last_event_id': events[-1]['id'] if events else 0,
        'events': [event for event in events if event['id'] > after],
    }


async def submit_task(body: ChatRequest, principal: Principal, service, *, client_request_id=None):
    from app.api.routes import _validate_chat_input
    if service.config.execution_backend != 'temporal':
        raise HTTPException(503, '当前未启用持久任务执行。')
    _validate_chat_input(body, principal)
    if not body.query.strip():
        raise HTTPException(422, '问题不能为空。')
    request_id = client_request_id or getattr(body, 'client_request_id', None) or uuid4().hex
    try:
        previous = await asyncio.to_thread(service.store.find_request, principal.user_id, request_id)
    except TaskNotFound as exc:
        raise task_error(exc) from None
    session_id = body.session_id or (previous['session_id'] if previous else uuid4().hex)
    config = config_for_user(principal.user_id, config=service.config)
    request = asdict(RunRequest(query=body.query, session_id=session_id,
        user_id=principal.user_id, mode=body.mode, use_rag=body.use_rag))
    def admit():
        lease = None
        try:
            if previous is None:
                lease = admit_public_run(principal, config=service.config)
            return service.store.submit(principal.user_id, session_id, request_id, request, settings_snapshot(config))
        finally:
            release_run(lease)
    try:
        row = await asyncio.to_thread(admit)
    except (TaskNotFound, TaskConflict, TaskCancelled, TaskStale, TaskBudgetExceeded) as exc:
        raise task_error(exc) from None
    from app.harness.tracing import complete_task
    complete_task(config, row['task_id'], row['execution_status'], phase='admitted')
    service.wake()
    return row, config


@router.post('/tasks', status_code=202)
async def create_task(body: TaskRequest, request: Request, principal: Principal = Depends(require_principal)):
    service = service_for(request)
    row, config = await submit_task(body, principal, service)
    return await asyncio.to_thread(task_view, service.store, row, config)


@router.get('/tasks')
async def list_tasks(request: Request, session_id: str = Query(min_length=1, max_length=128),
                     principal: Principal = Depends(require_principal)):
    service = service_for(request)
    try:
        rows = await asyncio.to_thread(service.store.list_session, session_id, principal.user_id)
    except TaskNotFound as exc:
        raise task_error(exc) from None
    config = config_for_user(principal.user_id, config=service.config)
    return {'tasks': [await asyncio.to_thread(task_view, service.store, row, config) for row in rows]}


@router.get('/tasks/{task_id}')
async def get_task(task_id: str, request: Request, after: int = Query(default=0, ge=0),
                   principal: Principal = Depends(require_principal)):
    service = service_for(request)
    try:
        row = await asyncio.to_thread(service.store.get, task_id, principal.user_id)
    except TaskNotFound as exc:
        raise task_error(exc) from None
    return await asyncio.to_thread(task_view, service.store, row,
        config_for_user(principal.user_id, config=service.config), after=after)


@router.post('/tasks/{task_id}/cancel')
async def cancel_task(task_id: str, request: Request, principal: Principal = Depends(require_principal)):
    service = service_for(request)
    try:
        row = await asyncio.to_thread(service.store.request_cancel, task_id, principal.user_id)
    except (TaskNotFound, TaskConflict, TaskCancelled, TaskStale) as exc:
        raise task_error(exc) from None
    service.wake()
    return await asyncio.to_thread(task_view, service.store, row, config_for_user(principal.user_id, config=service.config))


@router.post('/tasks/{task_id}/resume')
async def resume_task(task_id: str, body: ResumeRequest, request: Request,
                      principal: Principal = Depends(require_principal)):
    service = service_for(request)
    try:
        row = await asyncio.to_thread(service.store.request_resume, task_id, principal.user_id,
                                     body.expected_generation, body.command_id)
    except (TaskNotFound, TaskConflict, TaskCancelled, TaskStale, TaskBudgetExceeded) as exc:
        raise task_error(exc) from None
    service.wake()
    return await asyncio.to_thread(task_view, service.store, row, config_for_user(principal.user_id, config=service.config))


async def observe_chat(body, principal, service, *, streaming=False):
    """Compatibility JSON/SSE APIs observe the same durable task as the page."""
    import json
    from fastapi.responses import JSONResponse, StreamingResponse
    row, config = await submit_task(body, principal, service)
    task_id = row['task_id']
    def event(kind, data, cursor=None):
        prefix = ('id: ' + str(cursor) + '\n') if cursor is not None else ''
        return prefix + 'event: ' + kind + '\ndata: ' + json.dumps(data, ensure_ascii=False) + '\n\n'
    async def current(after=0):
        data = await asyncio.to_thread(service.store.get, task_id, principal.user_id)
        return await asyncio.to_thread(task_view, service.store, data, config, after=after)
    if not streaming:
        deadline = asyncio.get_running_loop().time() + config.temporal_chat_wait_seconds
        while True:
            view = await current()
            if view['execution_status'] == 'completed':
                return JSONResponse(view['result'])
            if view['execution_status'] in {'failed', 'cancelled'}:
                return JSONResponse(view, status_code=409)
            if view['execution_status'] == 'waiting_retry' or asyncio.get_running_loop().time() >= deadline:
                return JSONResponse(view, status_code=202, headers={'Location': '/tasks/' + task_id})
            await asyncio.sleep(config.temporal_poll_seconds)
    async def subscribe():
        cursor = 0
        yield event('task', {'task_id': task_id, 'session_id': row['session_id']})
        while True:
            view = await current(cursor)
            for item in view['events']:
                cursor = item['id']
                yield event(item['event'], item['data'], cursor)
            yield event('status', {'task_id': task_id, 'execution_status': view['execution_status'],
                                   'generation': view['generation'], 'error': view['error']})
            if view['execution_status'] == 'completed':
                result = view['result']
                yield event('evidence', {'evidence_used': result['evidence_used'], 'citations': result['citations']})
                yield event('token', {'text': result['answer']})
                yield event('done', result)
                return
            if view['execution_status'] in {'failed', 'cancelled'}:
                yield event('error', {'code': 'run_cancelled' if view['execution_status'] == 'cancelled' else 'task_failed',
                                      'message': '任务已取消。' if view['execution_status'] == 'cancelled' else '任务未完成。',
                                      'task_id': task_id})
                return
            await asyncio.sleep(config.temporal_poll_seconds)
    # This subscription has no cancellation finalizer. Only POST cancel stops it.
    return StreamingResponse(subscribe(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
