"""Validation and publication for Markdown knowledge uploads."""

from contextlib import contextmanager
import os
from pathlib import Path
from shutil import copy2
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
import threading

from fastapi import HTTPException, UploadFile

from app.config import Settings

_DOCUMENT_EXTENSION = ".md"
_STAGING_PREFIX = ".upload-"
_UPLOAD_LOCKS = tuple(threading.Lock() for _ in range(32))


def safe_basename(filename: str) -> bool:
    if not filename or filename in {".", ".."}:
        return False
    if any(char in "/\\:" or ord(char) < 32 or ord(char) == 127 for char in filename):
        return False
    try:
        return len(filename.encode("utf-8")) <= 255
    except UnicodeEncodeError:
        return False


async def read_uploads(
    files: list[UploadFile], config: Settings, *, bounded: bool,
) -> tuple[dict[str, bytes], list[str]]:
    """Validate everything before publishing any documents."""
    if bounded and len(files) > config.public_upload_max_files:
        raise HTTPException(413, "Too many documents in this upload")

    documents: dict[str, bytes] = {}
    skipped: list[str] = []
    total = 0
    for upload in files:
        name = upload.filename or ""
        if not safe_basename(name):
            raise HTTPException(400, "Invalid document filename")
        if Path(name).suffix.lower() != _DOCUMENT_EXTENSION:
            if bounded:
                raise HTTPException(415, "Only Markdown (.md) uploads are supported")
            skipped.append(name)
            continue
        if bounded and name in documents:
            raise HTTPException(409, "Duplicate document filename")

        content = await upload.read(config.public_upload_max_file_bytes + 1 if bounded else -1)
        total += len(content)
        if bounded:
            if len(content) > config.public_upload_max_file_bytes:
                raise HTTPException(413, "A document exceeds the file size limit")
            if total > config.public_upload_max_total_bytes:
                raise HTTPException(413, "Upload exceeds the total size limit")
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(422, "Markdown documents must be UTF-8") from None
        documents[name] = content
    return documents, skipped


def regular_documents(root: Path):
    """Yield regular entries without following symlinks."""
    if root.is_symlink() or not root.is_dir():
        return
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [
            name for name in dirs
            if not name.startswith(_STAGING_PREFIX) and not (Path(directory) / name).is_symlink()
        ]
        for name in files:
            path = Path(directory) / name
            if name.startswith(_STAGING_PREFIX) and not path.suffix:
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                yield path, info


@contextmanager
def publish_uploads(
    root: Path, documents: dict[str, bytes], *, storage_limit: int | None,
    replace_existing: bool = False,
):
    """Stage complete documents and restore previous files if the rebuild fails."""
    lock = _UPLOAD_LOCKS[hash(root.absolute()) % len(_UPLOAD_LOCKS)]
    with lock:
        if root.is_symlink():
            raise HTTPException(409, "Document directory is unavailable")
        root.mkdir(parents=True, exist_ok=True)
        for name in documents:
            destination = root / name
            if destination.is_symlink() or (
                destination.exists() and not (replace_existing and destination.is_file())
            ):
                raise HTTPException(409, "A document with the same filename already exists")
        if storage_limit is not None:
            used = sum(info.st_size for _, info in regular_documents(root))
            if used + sum(map(len, documents.values())) > storage_limit:
                raise HTTPException(413, "Document storage limit exceeded")

        with TemporaryDirectory(dir=root, prefix=_STAGING_PREFIX, ignore_cleanup_errors=True) as temp:
            staging = Path(temp)
            staged = {}
            for name, content in documents.items():
                with NamedTemporaryFile(dir=staging, delete=False) as source:
                    source.write(content)
                staged[root / name] = Path(source.name)

            published = []
            try:
                for index, (destination, source) in enumerate(staged.items()):
                    previous = None
                    if replace_existing:
                        if destination.is_file():
                            previous = staging / f"old-{index}"
                            try:
                                os.link(destination, previous, follow_symlinks=False)
                            except OSError:
                                copy2(destination, previous, follow_symlinks=False)
                        os.replace(source, destination)
                    else:
                        try:
                            os.link(source, destination, follow_symlinks=False)
                        except FileExistsError:
                            raise HTTPException(409, "A document with the same filename already exists") from None
                    published.append((destination, previous))
                yield
            except BaseException:
                for destination, previous in reversed(published):
                    if previous is None:
                        destination.unlink(missing_ok=True)
                    else:
                        os.replace(previous, destination)
                raise
