"""Derive filesystem paths for the verified public owner of a request."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from app.config import Settings, settings


def config_for_user(user_id: str, config=settings) -> Settings:
    """Return a path-scoped copy of the runtime settings in public mode."""
    if config.public_access_mode == "local":
        return config
    if not user_id:
        raise ValueError("A verified owner is required for public storage")

    root = Path(config.public_user_data_dir).expanduser()
    if root.is_symlink():
        raise ValueError("Public workspace paths cannot be symbolic links")
    root = root.resolve()
    owner = root / sha256(user_id.encode("utf-8")).hexdigest()
    docs, index, exports = (owner / name for name in ("docs", "index", "exports"))
    chunks = index / "chunks.json"
    faiss = index / "faiss.index"
    fingerprint = index / "docs_fingerprint.json"

    # Even an in-root symlink might give this owner another owner's workspace.
    for path in (owner, docs, index, exports, chunks, faiss, fingerprint):
        if path.is_symlink():
            raise ValueError("Public workspace paths cannot be symbolic links")

    return config.model_copy(update={
        "docs_dir": str(docs),
        "index_dir": str(index),
        "pdf_exports_dir": str(exports),
        "chunks_json_path": str(chunks),
        "faiss_index_path": str(faiss),
    })
