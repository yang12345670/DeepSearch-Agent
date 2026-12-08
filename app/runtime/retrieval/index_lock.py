"""Coordinate persisted index readers and writers within the server process."""
from pathlib import Path
from threading import Lock, RLock
from weakref import WeakValueDictionary

_locks = WeakValueDictionary()
_guard = Lock()


def index_key(config) -> tuple[Path, Path]:
    return (
        Path(config.chunks_json_path).resolve(),
        Path(config.faiss_index_path).resolve(),
    )


def index_lock(config):
    """Share a lock for an index pair for as long as any thread is using it."""
    key = index_key(config)
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = RLock()
            _locks[key] = lock
        return lock
