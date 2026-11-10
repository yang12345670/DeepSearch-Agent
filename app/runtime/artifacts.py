"""Read-only artifact inspection. Integrity checks do not verify PDF contents."""
from __future__ import annotations

from pathlib import Path
import os
import stat

from app.config import settings


class ArtifactInspector:
    def __init__(self, config=settings):
        self.config = config

    def inspect(self, artifact: dict) -> dict:
        def failed(reason):
            return {"status": "failed", "reason": reason}

        if not isinstance(artifact, dict) or artifact.get("type") != "pdf":
            return failed("Unsupported artifact type")
        value = artifact.get("file_path")
        if not isinstance(value, str) or not value.strip():
            return failed("Artifact location is missing")
        try:
            exports = Path(self.config.pdf_exports_dir).resolve()
            candidate = Path(value).resolve(strict=True)
            if not candidate.is_relative_to(exports):
                return failed("Artifact is outside the export directory")
            if not candidate.is_file():
                return failed("Artifact is not a regular file")
            with candidate.open("rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                    return failed("Artifact is empty or is not a regular file")
                declared = artifact.get("size_bytes")
                if isinstance(declared, int) and not isinstance(declared, bool) and declared > 0:
                    if info.st_size != declared:
                        return failed("Artifact size does not match the declared size")
                if handle.read(5) != b"%PDF-":
                    return failed("Artifact does not have a PDF signature")
                handle.seek(max(0, info.st_size - 1024))
                if not handle.read().rstrip().endswith(b"%%EOF"):
                    return failed("Artifact does not have a PDF end marker")
        except (OSError, RuntimeError, ValueError, TypeError):
            return failed("Artifact is missing or cannot be read")
        return {"status": "passed", "reason": "PDF file exists and passes basic byte integrity checks"}
