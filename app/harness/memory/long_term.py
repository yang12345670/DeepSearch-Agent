"""Harness-owned extraction/deduplication/recall policy over atomic vector storage."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Literal, Optional

import numpy as np

from app.config import settings
from app.harness.memory.deduplicator import MemoryDeduplicator
from app.harness.memory.profile import valid_profile_metadata
from app.harness.memory.temporal import decay_factor, timestamp
from app.harness.memory.preference_scope import validate_scope
from app.runtime.storage.vector_memory import VectorMemoryStore

logger = logging.getLogger(__name__)
MemoryType = Literal["user_preference", "research_direction", "task_conclusion"]


@dataclass
class MemoryRecord:
    memory_id: str
    user_id: str
    memory_type: MemoryType
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0
    confidence: float = 0.5
    importance: float = 0.33


class LongTermMemory:
    """User-scoped memories, synchronized across instances and worker processes."""

    def __init__(
        self, *, index_dir: Optional[str] = None, model_name: Optional[str] = None,
        embedding_dim: Optional[int] = None, dedup_threshold: Optional[float] = None,
        embedder=None, store=None,
    ) -> None:
        if embedder is None:
            from app.runtime.models.embeddings import get_embedding_model
            embedder = get_embedding_model(
                settings.embedding_model_name if model_name is None else model_name,
                dim=settings.embedding_dim if embedding_dim is None else embedding_dim,
            )
        self.embedder = embedder
        self.embedding_dim = self.embedder.dim
        self.deduplicator = MemoryDeduplicator(
            similarity_threshold=settings.memory_dedup_threshold if dedup_threshold is None else dedup_threshold,
            embedder=self.embedder,
        )
        self.store = store if store is not None else VectorMemoryStore(
            settings.memory_index_dir if index_dir is None else index_dir, self.embedding_dim,
        )
        self._lock = threading.RLock()
        self._load()

    @staticmethod
    def _records(payload: list[dict]) -> list[MemoryRecord]:
        return [MemoryRecord(
            memory_id=str(item["memory_id"]), user_id=str(item.get("user_id", "default")),
            memory_type=item["memory_type"], content=str(item["content"]),
            metadata=dict(item.get("metadata", {})), timestamp=timestamp(item.get("timestamp")) or 0.0,
            confidence=float(item.get("confidence", 0.5)), importance=float(item.get("importance", 0.33)),
        ) for item in payload]

    def _load(self) -> None:
        snapshot = self.store.load()
        self.records = self._records(snapshot.records)
        self._vectors = snapshot.vectors

    def add_memories(self, candidates: List[Dict[str, Any]]) -> List[MemoryRecord]:
        """Deduplicate within each user, including candidates in the same batch.

        Hold the storage transaction through read/dedup/write so independently
        constructed managers cannot overwrite each other's additions.
        """
        valid_types = {"user_preference", "research_direction", "task_conclusion"}
        created = []
        with self._lock, self.store.transaction() as snapshot:
            records = self._records(snapshot.records)
            vectors = snapshot.vectors
            for candidate in candidates:
                memory_type = candidate.get("memory_type")
                content = str(candidate.get("content", "")).strip()
                if memory_type not in valid_types or not content:
                    continue
                metadata = dict(candidate.get("metadata") or {})
                user_id = str(metadata.get("user_id", "default"))
                typed = valid_profile_metadata(metadata)
                if metadata.get('source') == 'explicit_ui':
                    # UI events can only be constructed by the revision-CAS path.
                    continue
                if 'memory_key' in metadata and not typed:
                    # Invalid typed suggestions cannot fall through as legacy
                    # memory and later accidentally become authoritative.
                    continue
                previous = []
                if typed:
                    key = metadata['memory_key']
                    previous = [record for record in records
                                if record.user_id == user_id
                                and record.metadata.get('memory_key') == key
                                and record.metadata.get('scope', 'global') == metadata.get('scope', 'global')
                                and valid_profile_metadata(record.metadata)
                                and record.metadata.get('active', True) is not False]
                    latest = self._latest_revision(previous)
                    if latest is not None:
                        old = latest.metadata
                        observed = metadata.get('observed_at')
                        old_observed = old.get('observed_at')
                        ui_watermark = old.get('ui_watermark', old_observed if old.get('source') == 'explicit_ui' else 0)
                        if ui_watermark:
                            if observed is None or observed <= ui_watermark:
                                continue
                            metadata['ui_watermark'] = ui_watermark
                        if observed is not None and old_observed is not None and observed < old_observed:
                            continue
                        if old.get('source') == 'explicit_ui':
                            observed = metadata.get('observed_at')
                            if observed is None or observed <= old['observed_at']:
                                continue
                            # Retain the persisted chat watermark across UI edits.
                            if metadata['source_message_id'] <= old.get('chat_watermark', 0):
                                continue
                        elif metadata['source_message_id'] <= old['source_message_id']:
                            continue
                        if not old.get('deleted') and old['value'] == metadata['value'] and old.get('source') != 'explicit_ui':
                            # Idempotent value advances ordering/provenance without
                            # inventing another active record.
                            latest.metadata.update(metadata, active=True)
                            latest.metadata['updated_at'] = time.time()
                            latest.metadata['revision'] = str(uuid.uuid4())
                            continue
                    metadata['scope'] = metadata.get('scope', 'global')
                    metadata['deleted'] = False
                    metadata['updated_at'] = time.time()
                    metadata['active'] = True
                else:
                    indices = [index for index, record in enumerate(records)
                               if record.user_id == user_id
                               and record.metadata.get('active', True) is not False
                               and not valid_profile_metadata(record.metadata)]
                    duplicate = self.deduplicator.check_duplicate(
                        candidate=content, existing_records=[records[index] for index in indices],
                        existing_vectors=vectors[indices],
                    )
                    if duplicate.is_duplicate:
                        continue
                vector = np.asarray(self.embedder.encode([content]), dtype=np.float32)
                if vector.shape != (1, self.embedding_dim) or not np.isfinite(vector).all():
                    raise ValueError("Invalid memory embedding")
                source = str(metadata.get("source", "regex_fallback"))
                confidence = {"explicit_user": 1.0, "llm_extraction": 0.9, "regex_fallback": 0.5, "task_result": 0.7}.get(source, 0.5)
                record = MemoryRecord(
                    memory_id=str(uuid.uuid4()), user_id=user_id, memory_type=memory_type,
                    content=content, metadata=metadata, timestamp=time.time(), confidence=confidence,
                    importance=round(int(metadata.get("gate_score", 1)) / 3.0, 2),
                )
                for superseded in previous:
                    superseded.metadata.update(active=False, superseded_by=record.memory_id)
                records.append(record)
                vectors = np.vstack([vectors, vector]).astype(np.float32)
                created.append(record)
            snapshot.records = [asdict(record) for record in records]
            snapshot.vectors = vectors
        # Publish the local cache only after the durable transaction succeeds.
        with self._lock:
            self._load()
        return created

    @staticmethod
    def _latest_revision(records: List[MemoryRecord]) -> Optional[MemoryRecord]:
        latest = None
        for record in records:
            if latest is None:
                latest = record
            elif record.metadata.get('source') == 'explicit_ui' or latest.metadata.get('source') == 'explicit_ui':
                if record.metadata.get('observed_at', record.timestamp) >= latest.metadata.get('observed_at', latest.timestamp):
                    latest = record
            elif record.metadata['source_message_id'] > latest.metadata['source_message_id']:
                latest = record
        return latest

    @classmethod
    def _profile_revisions(cls, records: List[MemoryRecord], user_id: str,
                           scope: str | None = None) -> List[MemoryRecord]:
        groups = {}
        for record in records:
            metadata = record.metadata
            if (record.user_id != user_id or metadata.get('active', True) is False
                    or not valid_profile_metadata(metadata)
                    or (scope is not None and metadata.get('scope', 'global') != scope)):
                continue
            identity = (metadata.get('scope', 'global'), metadata['memory_key'])
            groups.setdefault(identity, []).append(record)
        return [cls._latest_revision(group) for group in groups.values()]

    def profile_records(self, user_id: str = "default", scope: str = "global", *,
                        include_deleted: bool = False) -> List[MemoryRecord]:
        """Read exact-scope active revisions; omitted legacy scope means global."""
        validate_scope(scope)
        with self._lock:
            self._load()
            return [record for record in self._profile_revisions(self.records, user_id, scope)
                    if include_deleted or not record.metadata.get('deleted')]

    def active_profile(self, user_id: str = "default", scope: str = "global") -> Dict[str, Any]:
        """Exact-scope defaults; callers explicitly merge global and local values."""
        return {record.metadata['memory_key']: record.metadata['value']
                for record in self.profile_records(user_id, scope)}

    def recall_memories(
        self, query: str, top_k: Optional[int] = None, *,
        filter_types: Optional[List[str]] = None, user_id: Optional[str] = "default",
        now: Optional[float] = None,
    ) -> List[MemoryRecord]:
        """Filter the owner before ranking; None also means the default owner."""
        top_k = settings.memory_recall_top_k if top_k is None else top_k
        if not query.strip() or top_k <= 0:
            return []
        owner = "default" if user_id is None else user_id
        with self._lock:
            self._load()
            indices = [
                index for index, record in enumerate(self.records)
                if record.user_id == owner and record.metadata.get('active', True) is not False
                and not record.metadata.get('deleted')
                and (not filter_types or record.memory_type in filter_types)
            ]
            if not indices:
                return []
            records = [self.records[index] for index in indices]
            vectors = self._vectors[indices]
            query_vector = np.asarray(self.embedder.encode([query]), dtype=np.float32)
            query_normalized = query_vector / (np.linalg.norm(query_vector, axis=1, keepdims=True) + 1e-12)
            normalized = vectors / (np.linalg.norm(vectors, axis=1, keepdims=True) + 1e-12)
            similarities = normalized @ query_normalized[0]
            current_time = time.time() if now is None else now
            ranked = []
            for record, similarity in zip(records, similarities):
                if getattr(settings, 'memory_temporal_enabled', False):
                    quality_weight = settings.memory_confidence_weight + settings.memory_importance_weight
                    quality = ((settings.memory_confidence_weight * record.confidence
                                + settings.memory_importance_weight * record.importance) / quality_weight
                               if quality_weight > 0 else 0.0)
                    half_life = (settings.memory_direction_half_life_days
                                 if record.memory_type == 'research_direction'
                                 else settings.memory_legacy_half_life_days)
                    score = max(0.0, float(similarity)) * (0.5 + 0.5 * quality) * decay_factor(
                        created_at=record.timestamp if record.timestamp != 0 else None,
                        now=current_time, half_life_days=half_life,
                        blend=settings.memory_time_blend, evergreen=valid_profile_metadata(record.metadata),
                    )
                else:
                    days_old = max(0.0, (current_time - record.timestamp) / 86400.0) if record.timestamp > 0 else 30.0
                    quality = (
                        settings.memory_confidence_weight * record.confidence
                        + settings.memory_importance_weight * record.importance
                        + settings.memory_recency_weight / (1.0 + days_old)
                    )
                    score = float(similarity) * (0.5 + 0.5 * quality)
                ranked.append((record, score))
            ranked.sort(key=lambda item: item[1], reverse=True)
            return [record for record, _ in ranked[:top_k]]

    @staticmethod
    def format_memories_for_context(records: List[MemoryRecord]) -> str:
        if not records:
            return ""
        groups: Dict[str, List[str]] = {}
        labels = {"user_preference": "用户偏好", "research_direction": "研究方向", "task_conclusion": "任务结论"}
        for record in records:
            groups.setdefault(labels.get(record.memory_type, record.memory_type), []).append(record.content)
        lines = ["长期记忆参考："]
        for label, items in groups.items():
            lines.append(f"[{label}]")
            lines.extend(f"  - {item}" for item in items)
        return "\n".join(lines)
