# -*- coding: utf-8 -*-
"""Auto-detect new/changed documents and rebuild FAISS index on startup.

Compares a fingerprint (filename + size + mtime) of all docs in data/docs/
against the last recorded fingerprint. If any change is detected, triggers
a full re-ingestion: chunk → embed → FAISS index → persist.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import logging
import os
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from typing import Dict, List

import numpy as np

from app.config import settings
from app.runtime.models.embeddings import get_embedding_model
from app.runtime.retrieval.chunker import DocumentChunk
from app.runtime.retrieval.index_lock import index_lock
from app.runtime.retrieval.index_store import save_chunks_json
from app.runtime.retrieval.service import reset_retrieval_service
from app.utils.helpers import load_text_and_md_files

logger = logging.getLogger(__name__)


def _fingerprint_path(config) -> Path:
    return Path(config.index_dir) / "docs_fingerprint.json"


def _compute_docs_fingerprint(config) -> Dict[str, Dict]:
    """Build a fingerprint dict: {rel_path: {size, mtime_ns}} for all docs."""
    root = Path(config.docs_dir)
    public = config.public_access_mode != "local"
    if public and root.is_symlink():
        raise ValueError("Public documents cannot be symbolic links")
    if not root.exists():
        return {}
    fp: Dict[str, Dict] = {}
    for p in sorted(root.rglob("*")):
        if public and p.is_symlink():
            raise ValueError("Public documents cannot be symbolic links")
        if not p.is_file():
            continue
        if p.suffix.lower() not in (".txt", ".md"):
            continue
        stat = p.stat()
        fp[str(p.relative_to(root))] = {
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
    return fp


def _load_saved_fingerprint(config) -> Dict[str, Dict]:
    """Load the fingerprint from last successful indexing."""
    path = _fingerprint_path(config)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


@contextmanager
def _staged_index(*targets):
    """Stage writes on the target filesystems and roll back publication errors."""
    with ExitStack() as stack:
        staged = {}
        backups = {}
        for target in targets:
            # Cleanup is best-effort after publication, which is already complete.
            temp = TemporaryDirectory(dir=target.parent, ignore_cleanup_errors=True)
            directory = Path(stack.enter_context(temp))
            staged[target] = directory / "next"
            if target.exists():
                backup = directory / "previous"
                try:
                    os.link(target, backup)
                except OSError:
                    copy2(target, backup)
                backups[target] = backup

        yield [staged[target] for target in targets]

        replaced = []
        try:
            for target in targets:
                os.replace(staged[target], target)
                replaced.append(target)
        except BaseException:
            for target in reversed(replaced):
                if target in backups:
                    os.replace(backups[target], target)
                else:
                    target.unlink()
            raise


def _safe_id(s: str) -> str:
    import re
    base = s.replace("\\", "/").split("/")[-1]
    base = re.sub(r"[^a-zA-Z0-9._-]+", "_", base)
    return base or "doc"


def _chunk_from_source(text: str, source: str, config) -> List[DocumentChunk]:
    from app.runtime.retrieval.chunker import split_documents
    chunks = split_documents(
        [text], chunk_size=config.chunk_size, overlap=config.chunk_overlap,
        overlap_sentences=config.chunk_overlap_sentences, min_chunk_size=config.min_chunk_size,
    )

    out: List[DocumentChunk] = []
    for i, c in enumerate(chunks):
        out.append(
            DocumentChunk(
                chunk_id=f"{_safe_id(source)}_{i}",
                text=c.text,
                metadata={
                    "source": source,
                    "chunk_index": i,
                    **(c.metadata or {}),
                },
            )
        )
    return out


def docs_changed(config=settings) -> bool:
    """Check whether this workspace changed since its last index publication."""
    with index_lock(config):
        return _compute_docs_fingerprint(config) != _load_saved_fingerprint(config)


def rebuild_index(config=settings) -> int:
    """Re-ingest a workspace and publish its matched FAISS index and chunks."""
    import faiss

    with index_lock(config):
        config.ensure_data_dirs()
        # Capture the input fingerprint before reading documents. A concurrent
        # upload must not let this rebuild mark a later change as indexed.
        fp = _compute_docs_fingerprint(config)
        files = load_text_and_md_files(config.docs_dir)
        chunks: List[DocumentChunk] = []
        for rel_path, content in files:
            chunks.extend(_chunk_from_source(content, rel_path, config))

        fpath = Path(config.faiss_index_path).resolve()
        cpath = Path(config.chunks_json_path).resolve()
        fingerprint_path = _fingerprint_path(config).resolve()
        if not chunks and not (fpath.is_file() or cpath.is_file()):
            return 0

        if chunks:
            embedder = get_embedding_model(
                config.embedding_model_name, force_hash=config.embedding_force_hash,
                dim=config.embedding_dim,
            )
            dim, backend = embedder.dim, embedder.backend
            vecs = embedder.encode([c.text for c in chunks], batch_size=config.embedding_batch_size)
            norms = np.linalg.norm(vecs, axis=1, keepdims=True)
            vecs = np.ascontiguousarray(vecs / np.maximum(norms, 1e-8), dtype=np.float32)
            index = faiss.IndexFlatIP(dim)
            index.add(vecs)
        else:
            # A removed or emptied corpus must stop returning its old evidence.
            dim, backend = config.embedding_dim, "hash_fallback"
            index = faiss.IndexFlatIP(dim)

        with _staged_index(fpath, cpath, fingerprint_path) as (next_faiss, next_chunks, next_fingerprint):
            faiss.write_index(index, str(next_faiss))
            save_chunks_json(
                str(next_chunks), chunks, embedding_model=config.embedding_model_name,
                embedding_backend=backend, embedding_dim=dim,
            )
            next_fingerprint.write_text(
                json.dumps(fp, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        reset_retrieval_service(config=config)
        logger.info(
            "auto_index: Indexed %d chunks from %d files. FAISS -> %s",
            len(chunks), len(files), config.faiss_index_path,
        )
        return len(chunks)


def auto_index_if_needed(config=settings) -> None:
    """Build or refresh only the supplied workspace's index."""
    with index_lock(config):
        index_exists = (
            Path(config.faiss_index_path).is_file()
            and Path(config.chunks_json_path).is_file()
        )
        if not index_exists or docs_changed(config=config):
            rebuild_index(config=config)
        else:
            logger.info("auto_index: Documents unchanged, skipping re-index.")
