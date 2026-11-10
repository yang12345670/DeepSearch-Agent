"""Read-only generated Wiki and atomic, revision-checked preference edits."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import time
import re
import uuid

import numpy as np

from app.harness.memory.long_term import MemoryRecord
from app.harness.memory.preference_scope import SCOPES, validate_scope
from app.harness.memory.profile import PROFILE_KEYS, valid_profile_value, valid_profile_metadata

FIELDS = (
    {'key': 'reporting_years', 'label': '报告年数', 'type': 'integer', 'min': 1, 'max': 10,
     'description': '默认参考最近几个完整财年。', 'choices': []},
    {'key': 'response_language', 'label': '回答语言', 'type': 'enum', 'choices': [
        {'value': 'zh', 'label': '中文'}, {'value': 'en', 'label': 'English'}]},
    {'key': 'detail_level', 'label': '详细程度', 'type': 'enum', 'choices': [
        {'value': 'concise', 'label': '简洁'}, {'value': 'detailed', 'label': '详细'}]},
    {'key': 'output_format', 'label': '输出形式', 'type': 'enum', 'choices': [
        {'value': 'table', 'label': '表格'}, {'value': 'narrative', 'label': '文字'}]},
    {'key': 'research_focus', 'label': '研究重点', 'type': 'string', 'max_length': 200,
     'description': '明确指定的长期研究方向。', 'choices': []},
)


class PreferenceConflict(ValueError):
    """The page revision no longer matches the durable current revision."""


def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z')


def _markdown_text(value) -> str:
    # Keep user-controlled values readable as text in exported Markdown.
    text = str(value).replace('\n', ' ').replace('\r', ' ').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return re.sub(r'([\\`*_{}\[\]()#+.!|:~-])', r'\\\1', text)


class PreferenceWiki:
    def __init__(self, memory):
        self.memory = memory

    @staticmethod
    def _view(records, user_id):
        from app.harness.memory.long_term import LongTermMemory
        revisions = LongTermMemory._profile_revisions(records, user_id)
        scope_order = {item['id']: index for index, item in enumerate(SCOPES)}
        key_order = {item['key']: index for index, item in enumerate(FIELDS)}
        revisions.sort(key=lambda record: (scope_order[record.metadata.get('scope', 'global')], key_order[record.metadata['memory_key']]))
        entries = []
        for record in revisions:
            metadata = record.metadata
            entries.append({
                'scope': metadata.get('scope', 'global'), 'key': metadata['memory_key'],
                'value': metadata['value'], 'revision': metadata.get('revision', record.memory_id),
                'source': metadata['source'], 'source_quote': metadata['source_quote'],
                'session_id': metadata.get('session_id'), 'source_message_id': metadata.get('source_message_id'),
                'updated_at': _iso(metadata.get('updated_at', record.timestamp)),
                'deleted': bool(metadata.get('deleted', False)),
            })
        lines = ['# 我的偏好', '', '当前请求中的明确要求优先，其次是场景偏好，最后是全局默认。清除场景设置后继承全局默认。', '']
        for scope in SCOPES:
            lines += [f"## {scope['label']}", '', scope['description'], '']
            for field in FIELDS:
                entry = next((item for item in entries if item['scope'] == scope['id'] and item['key'] == field['key']), None)
                value = '未设置（继承全局默认）' if scope['id'] != 'global' else '未设置'
                if entry and not entry['deleted']:
                    value = next((choice['label'] for choice in field['choices'] if choice['value'] == entry['value']), entry['value'])
                lines.append(f"- {field['label']}：{_markdown_text(value)}")
                if entry:
                    lines.append(f"  - 来源：{entry['source']}；更新时间：{entry['updated_at']}；依据：{_markdown_text(entry['source_quote'])}")
            lines.append('')
        # Copies prevent API/UI callers from mutating the shared catalog.
        import copy
        return {'title': '我的偏好', 'markdown': '\n'.join(lines), 'scopes': copy.deepcopy(list(SCOPES)),
                'fields': copy.deepcopy(list(FIELDS)), 'entries': entries}

    def view(self, user_id):
        if hasattr(self.memory, 'list_items'):
            return self._wiki_view(user_id)
        with self.memory._lock:
            snapshot = self.memory.store.load()
            return self._view(self.memory._records(snapshot.records), user_id)

    def update(self, user_id, *, scope, key, value, expected_revision):
        validate_scope(scope)
        if not isinstance(user_id, str) or not user_id:
            raise ValueError('Preference owner is required')
        if not isinstance(key, str) or key not in PROFILE_KEYS or (value is not None and not valid_profile_value(key, value)):
            raise ValueError('Invalid preference key or value')
        if expected_revision is not None and (not isinstance(expected_revision, str) or not expected_revision):
            raise ValueError('Invalid preference revision')
        if hasattr(self.memory, 'apply_patch'):
            from app.harness.memory.service import MemoryConflict, MemorySuppressed
            rows = [f for f in self.memory.list_items(user_id) if f.category == 'preferences'
                    and f.scope == scope and f.key == key and f.status in ('active', 'deleted')]
            current = max(rows, key=lambda f: f.updated_at) if rows else None
            if expected_revision != (current.revision if current else None):
                raise PreferenceConflict('Preference changed; reload current revision')
            try:
                if value is None:
                    if current:
                        self.memory.act(user_id, current.id, 'delete', expected_revision)
                else:
                    label = next(f['label'] for f in FIELDS if f['key'] == key)
                    self.memory.apply_patch(user_id, {
                        'op': 'revise' if current else 'create', 'item_id': current.id if current else None,
                        'category': 'preferences', 'scope': scope, 'subject_id': 'general', 'key': key,
                        'title': label, 'content': f'{label}：{value}', 'value': value,
                        'status': 'active', 'origin': 'user_edit',
                        'metadata': {'restore': True} if current and current.status == 'deleted' else {},
                    }, expected_revision, actor='user')
            except (MemoryConflict, MemorySuppressed) as exc:
                raise PreferenceConflict(str(exc)) from exc
            return self._wiki_view(user_id)
        with self.memory._lock, self.memory.store.transaction() as snapshot:
            records = self.memory._records(snapshot.records)
            previous = [record for record in records if record.user_id == user_id
                        and record.metadata.get('scope', 'global') == scope
                        and record.metadata.get('memory_key') == key
                        and record.metadata.get('active', True) is not False
                        and valid_profile_metadata(record.metadata)]
            current = self.memory._latest_revision(previous)
            if expected_revision != (current.metadata.get('revision', current.memory_id) if current else None):
                raise PreferenceConflict('Preference changed; reload the current revision')
            now = time.time()
            watermark = max((record.metadata.get('source_message_id') or record.metadata.get('chat_watermark', 0)
                             for record in records if record.user_id == user_id
                             and record.metadata.get('scope', 'global') == scope and record.metadata.get('memory_key') == key), default=0)
            metadata = {'scope': scope, 'memory_key': key, 'value': value, 'explicit': True,
                        'source': 'explicit_ui', 'source_quote': '在偏好页面清除此设置' if value is None else '在偏好页面设置此值',
                        'session_id': None, 'source_message_id': None, 'user_id': user_id,
                        'observed_at': now, 'updated_at': now, 'chat_watermark': watermark,
                        'active': True, 'deleted': value is None}
            record = MemoryRecord(memory_id=str(uuid.uuid4()), user_id=user_id,
                                  memory_type='research_direction' if key == 'research_focus' else 'user_preference',
                                  content=f'{key}: {value}', metadata=metadata, timestamp=now, confidence=1.0, importance=1.0)
            for old in previous:
                old.metadata.update(active=False, superseded_by=record.memory_id)
            records.append(record)
            snapshot.records = [asdict(item) for item in records]
            # Wiki CRUD never invokes embedding or model services.
            snapshot.vectors = np.vstack([snapshot.vectors, np.zeros((1, self.memory.embedding_dim), dtype=np.float32)])
            view = self._view(records, user_id)
        with self.memory._lock:
            self.memory._load()
        return view

    def _wiki_view(self, user_id):
        """Compatibility projection only; typed facts stay in the same Wiki pages."""
        import copy
        entries = []
        for item in self.memory.list_items(user_id):
            if item.category != 'preferences' or item.status not in ('active', 'deleted'):
                continue
            source = {'user_edit': 'explicit_ui', 'explicit_user': 'explicit_user',
                      'inferred': 'inferred', 'legacy': 'legacy'}.get(item.origin, item.origin)
            evidence = item.evidence[-1] if item.evidence else None
            entries.append({'id': item.id, 'scope': item.scope, 'key': item.key, 'value': item.value,
                            'revision': item.revision, 'source': source,
                            'source_quote': evidence.quote if evidence else '在记忆页面整理',
                            'session_id': evidence.session_id if evidence else None,
                            'source_message_id': evidence.message_id if evidence else None,
                            'updated_at': _iso(item.updated_at), 'deleted': item.status == 'deleted'})
        lines = ['# 我的偏好', '', '本次要求优先，其次是场景偏好，最后是全局默认。', '']
        for scene in SCOPES:
            lines.extend([f"## {scene['label']}", ''])
            for field in FIELDS:
                found = next((e for e in entries if e['scope'] == scene['id'] and e['key'] == field['key']
                              and not e['deleted']), None)
                value = found['value'] if found else '未设置'
                value = next((c['label'] for c in field['choices'] if c['value'] == value), value)
                lines.append(f"- {field['label']}：{_markdown_text(value)}")
            lines.append('')
        return {'title': '我的偏好', 'markdown': '\n'.join(lines),
                'scopes': copy.deepcopy(list(SCOPES)), 'fields': copy.deepcopy(list(FIELDS)), 'entries': entries}
