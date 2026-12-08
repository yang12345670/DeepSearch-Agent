"""Native Opik dashboard configuration and ownership-aware provisioning."""
from __future__ import annotations

from copy import deepcopy
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


DASHBOARD_NAME = 'DeepSearch 运行看板'
MANAGED_BY = 'deepsearch-operating-dashboard'
DESCRIPTION = ('DeepSearch 原生任务完成率、耗时、模型成本和修复后恢复率；开发数据含测试。 '
               '由 DeepSearch 自动维护。')


class DashboardError(RuntimeError):
    """Safe diagnostic without HTTP response bodies or authentication values."""


def _metadata_filter(key, value, operator='='):
    return {'id': 'meta-' + key + '-' + operator + '-' + value,
            'field': 'metadata', 'type': 'dictionary', 'key': key,
            'operator': operator, 'value': value}


def build_dashboard_config(project_id):
    """Build the stock v4 dashboard schema; all score scaling happens at ingest."""
    task_filters = [_metadata_filter('scope', 'run'),
                    _metadata_filter('background', 'true', '!='),
                    _metadata_filter('dashboard_version', '1')]
    eligible = task_filters + [_metadata_filter('task_outcome', value, '!=')
                               for value in ('取消', '待澄清', '未知')]
    repaired = [_metadata_filter('repair_attempted', 'true')]
    # Duration is derived from end_time - start_time. Positive duration also
    # excludes unfinished traces; Opik's DATE_TIME filters reject is_not_empty.
    duration_filters = eligible + [
        {'id': 'positive-duration', 'field': 'duration', 'type': 'duration',
         'operator': '>', 'value': '0'}]

    def card(identifier, title, metric, filters=None, source='traces'):
        return {'id': identifier, 'title': title, 'type': 'project_stats_card',
                'config': {'projectId': project_id, 'source': source, 'metric': metric,
                           ('traceFilters' if source == 'traces' else 'spanFilters'): deepcopy(filters or [])}}

    def chart(identifier, title, metric, filters=None, **config):
        return {'id': identifier, 'title': title, 'type': 'project_metrics',
                'config': {'projectId': project_id, 'metricType': metric, 'chartType': 'bar',
                           'traceFilters': deepcopy(filters or []), **config}}

    explanation = (
        '### 统计口径与数据范围\n'
        '- **任务完成率（%）**＝完整交付任务数 ÷（完整交付＋部分交付＋失败）任务数 × 100。'
        '取消、待澄清和未知结果不进入分母；未评分不等于失败。\n'
        '- **修复后完整交付率（%）** 只看观察到实际修复、且结果可判定的任务：'
        '修复后完整交付任务数 ÷ 这些任务总数 × 100。它是任务级恢复率，'
        '不是单次修复 attempt 的成功率；重复修复不会重复计算一个任务。\n'
        '- 任务卡与趋势仅统计 scope=run、非后台、dashboard_version=1 的终态根 trace。'
        '分类趋势保留取消、待澄清、未知；修复趋势仅保留实际尝试过修复的任务。'
        '耗时排除这三类结果，且要求已结束、耗时大于 0。\n'
        '- **成本为 USD 估算值**：按本项目 SDK spans 汇总，包含后台任务、失败调用及测试；'
        '模型分布只统计 LLM spans，未知模型单列。费用未上报不代表免费，不等同供应商账单。\n'
        '- 当前为开发环境，**包含测试数据与历史回填**。上方日期范围控制各图；'
        '分类趋势约每 30 秒刷新，卡片可刷新页面重取。历史证据不足的任务保持未知，不猜测成功。'
    )
    cards = [
        card('completion-rate', '任务完成率（%）', 'feedback_scores.task_completion_pct', eligible),
        card('repair-rate', '修复后完整交付率（%）', 'feedback_scores.repair_recovery_pct', eligible + repaired),
        card('total-cost', '总估算成本（USD，含后台）', 'total_estimated_cost_sum', source='spans'),
    ]
    charts = [
        chart('task-outcomes', '任务结果趋势（任务数）', 'TRACE_COUNT', task_filters,
              breakdown={'field': 'metadata', 'metadataKey': 'task_outcome'}),
        chart('task-duration', '任务耗时趋势（p50 / p90 / p99）', 'DURATION', duration_filters,
              chartType='line', durationMetrics=['p50', 'p90', 'p99']),
        chart('model-cost', '模型估算成本分布（USD，含后台）', 'SPAN_COST',
              spanFilters=[{'id': 'llm-only', 'field': 'type', 'type': 'category',
                            'operator': '=', 'value': 'llm'}],
              breakdown={'field': 'model', 'aggregateTotal': True}),
        chart('repair-outcomes', '实际修复任务的最终结果（任务数）', 'TRACE_COUNT', task_filters + repaired,
              breakdown={'field': 'metadata', 'metadataKey': 'repair_outcome'}),
    ]
    return {'version': 4, 'managedBy': MANAGED_BY, 'lastModified': 0, 'sections': [
        {'id': 'summary', 'title': '所选时间段概览', 'widgets': cards,
         'layout': [{'i': item['id'], 'x': index * 2, 'y': 0, 'w': 2, 'h': 2}
                    for index, item in enumerate(cards)]},
        {'id': 'trends', 'title': '任务、耗时、成本与修复', 'widgets': charts,
         'layout': [{'i': item['id'], 'x': (index % 2) * 3, 'y': (index // 2) * 4,
                     'w': 3, 'h': 4} for index, item in enumerate(charts)]},
        {'id': 'definitions', 'title': '统计说明', 'widgets': [
            {'id': 'definitions-text', 'title': '阅读口径', 'type': 'text_markdown',
             'config': {'content': explanation}}],
         'layout': [{'i': 'definitions-text', 'x': 0, 'y': 0, 'w': 6, 'h': 5}]},
    ]}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class DashboardClient:
    def __init__(self, settings):
        endpoint = str(settings.opik_url_override).rstrip('/')
        parts = urlsplit(endpoint)
        if (parts.scheme not in {'http', 'https'} or not parts.netloc or
                parts.username or parts.password or parts.query or parts.fragment):
            raise DashboardError('Invalid Opik API endpoint')
        self.endpoint = endpoint + '/v1/private/'
        self.ui_base = urlunsplit((parts.scheme, parts.netloc,
                                  parts.path.removesuffix('/api').rstrip('/'), '', ''))
        self.workspace = str(getattr(settings, 'opik_workspace', '') or 'default')
        self.headers = {'Content-Type': 'application/json'}
        if getattr(settings, 'opik_api_key', ''):
            self.headers['Authorization'] = str(settings.opik_api_key)
        if getattr(settings, 'opik_workspace', ''):
            self.headers['Comet-Workspace'] = str(settings.opik_workspace)
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def request(self, method, path, payload=None):
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        request = Request(self.endpoint + path, data=body, headers=self.headers, method=method)
        try:
            with self.opener.open(request, timeout=15) as response:
                data = response.read()
                return (json.loads(data) if data else None), response.headers
        except HTTPError as error:
            status = error.code
            error.close()
            raise DashboardError(f'Opik request failed (HTTP {status})') from None
        except (URLError, OSError, ValueError):
            raise DashboardError('Opik request failed or returned invalid JSON') from None

    def list_all(self, resource, **params):
        result = []
        for page in range(1, 1001):
            data, _ = self.request('GET', resource + '?' + urlencode({**params, 'page': page, 'size': 100}))
            if not isinstance(data, dict) or not isinstance(data.get('content'), list):
                raise DashboardError('Opik returned an invalid page')
            content = data['content']
            result.extend(content)
            if not content or len(result) >= int(data.get('total', len(result))):
                return result
        raise DashboardError('Opik listing exceeded the pagination limit')

    def dashboard_url(self, identifier):
        return self.ui_base + '/' + quote(self.workspace, safe='') + '/dashboards/' + quote(identifier, safe='')


def _managed(dashboard):
    # The descriptor survives a normal UI save, which serializes only stock
    # DashboardState fields and can drop the additional config marker.
    return ((dashboard.get('config') or {}).get('managedBy') == MANAGED_BY or
            dashboard.get('description') == DESCRIPTION or
            ('managedBy=' + MANAGED_BY) in (dashboard.get('description') or '').split())


def _matches(current, desired):
    for key in ('name', 'type', 'description'):
        if current.get(key) != desired[key]:
            return False
    config = deepcopy(current.get('config') or {})
    config['lastModified'] = 0
    return config == desired['config']


def ensure_dashboard(settings, *, check=False):
    """Create/update only this integration's dashboard; check never writes."""
    client = DashboardClient(settings)
    project_name = str(settings.opik_project_name)
    projects = [item for item in client.list_all('projects', name=project_name)
                if item.get('name') == project_name]
    if len(projects) != 1:
        raise DashboardError('Expected exactly one existing configured Opik project')
    project_id = projects[0]['id']
    candidates = [item for item in client.list_all('dashboards', name=DASHBOARD_NAME)
                  if item.get('name') == DASHBOARD_NAME and item.get('project_id') == project_id and _managed(item)]
    if len(candidates) > 1:
        raise DashboardError('Multiple managed dashboards found; refusing ambiguous update')
    desired = {'name': DASHBOARD_NAME, 'description': DESCRIPTION, 'type': 'multi_project',
               'project_id': project_id, 'config': build_dashboard_config(project_id)}
    current = None
    if candidates:
        current, _ = client.request('GET', 'dashboards/' + quote(candidates[0]['id'], safe=''))
        if not isinstance(current, dict) or not _managed(current) or current.get('project_id') != project_id:
            raise DashboardError('Dashboard ownership changed; refusing update')
    if check:
        status = 'missing' if current is None else ('verified' if _matches(current, desired) else 'drifted')
    elif current is not None and _matches(current, desired):
        status = 'unchanged'
    else:
        payload = deepcopy(desired)
        payload['config']['lastModified'] = int(time.time() * 1000)
        if current is None:
            _, headers = client.request('POST', 'dashboards', payload)
            location = headers.get('Location', '')
            identifier = urlsplit(location).path.rstrip('/').rsplit('/', 1)[-1]
            if not identifier:
                raise DashboardError('Opik created a dashboard without a Location ID; rerun to discover it')
            status = 'created'
        else:
            identifier = current['id']
            payload.pop('project_id')
            client.request('PATCH', 'dashboards/' + quote(identifier, safe=''), payload)
            status = 'updated'
        current, _ = client.request('GET', 'dashboards/' + quote(identifier, safe=''))
        if not isinstance(current, dict) or not _managed(current) or not _matches(current, desired):
            raise DashboardError('Dashboard write could not be verified by readback')
    identifier = current.get('id') if current else None
    return {'status': status, 'dashboard_id': identifier, 'project_id': project_id,
            'url': client.dashboard_url(identifier) if identifier else None}
