"""Immutable team workflow versions and atomic, compare-and-swap activation."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from app.contracts.team_workflow import TeamWorkflow


class WorkflowConflictError(ValueError):
    """The active workflow changed after the caller selected its baseline."""


def _version(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("Workflow version must be a lowercase SHA256 digest")
    return value


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate workflow JSON key")
        result[key] = value
    return result


class WorkflowStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).absolute()
        self.versions = self.root / "versions"
        self._check_directories()
        self.root.mkdir(parents=True, exist_ok=True)
        self.versions.mkdir(exist_ok=True)
        self._check_directories()

    def _check_directories(self) -> None:
        if self.root.is_symlink() or self.versions.is_symlink():
            raise ValueError("Workflow store directories cannot be symlinks")

    def _check_path(self, path: Path) -> None:
        self._check_directories()
        if path.is_symlink():
            raise ValueError("Workflow store files cannot be symlinks")

    def _read_json(self, path: Path):
        self._check_path(path)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Workflow store files must be regular files")
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError("Workflow file exceeds its size limit")
        return json.loads(data, object_pairs_hook=_unique_keys)

    @contextmanager
    def _write_lock(self):
        path = self.root / ".write.lock"
        self._check_path(path)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "a+b") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Workflow lock must be a regular file")
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                self._check_directories()
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    @staticmethod
    def _sync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _atomic_write(self, path: Path, data: bytes, *, immutable: bool = False) -> None:
        self._check_path(path)
        descriptor, name = tempfile.mkstemp(prefix=".workflow-", dir=path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_path(path)
            if immutable:
                # Link cannot replace an existing version, even outside our lock.
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
            self._sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, spec: TeamWorkflow) -> str:
        # model_copy and mutable nested containers can bypass Pydantic validation.
        manifest = spec.model_dump(mode="python") if isinstance(spec, TeamWorkflow) else spec
        checked = TeamWorkflow.model_validate(manifest)
        version = checked.version
        path = self.versions / f"{version}.json"
        with self._write_lock():
            self._check_path(path)
            if path.exists():
                self.load(version)
            else:
                try:
                    self._atomic_write(path, checked.canonical_json().encode("utf-8"), immutable=True)
                except FileExistsError:
                    self.load(version)
        return version

    def load(self, version: str) -> TeamWorkflow:
        version = _version(version)
        manifest = self._read_json(self.versions / f"{version}.json")
        spec = TeamWorkflow.model_validate(manifest)
        if spec.version != version:
            raise ValueError("Workflow content does not match its version")
        return spec

    def active(self) -> TeamWorkflow | None:
        try:
            pointer = self._read_json(self.root / "active.json")
        except FileNotFoundError:
            return None
        if not isinstance(pointer, dict) or set(pointer) != {"version"}:
            raise ValueError("Invalid active workflow pointer")
        return self.load(_version(pointer["version"]))

    def promote(self, version: str, expected_version: str | None) -> str:
        version = _version(version)
        if expected_version is not None:
            _version(expected_version)
        with self._write_lock():
            self.load(version)
            active = self.active()
            current = active.version if active is not None else None
            if current != expected_version:
                raise WorkflowConflictError("Active workflow changed before promotion")
            if current != version:
                data = json.dumps({"version": version}, separators=(",", ":")).encode("utf-8")
                self._atomic_write(self.root / "active.json", data)
        return version


def _baseline(config) -> TeamWorkflow:
    return TeamWorkflow(peer_rounds=min(getattr(config, "team_peer_rounds", 1), 2))


def resolve_team_workflow(config) -> TeamWorkflow:
    """Use a validated run snapshot first, then baseline/active/explicit version."""
    requested = getattr(config, "team_workflow_version", "baseline")
    snapshot = getattr(config, "team_workflow_spec", None)
    # The environment-backed Settings uses {} for an unpinned configuration.
    # A pinned snapshot always contains the complete, nonempty manifest.
    if snapshot is not None and snapshot != {}:
        spec = TeamWorkflow.model_validate(snapshot)
        if requested not in ("baseline", "active") and _version(requested) != spec.version:
            raise ValueError("Pinned workflow conflicts with the requested version")
        return spec
    if requested == "baseline":
        return _baseline(config)
    if requested != "active":
        _version(requested)
    store = WorkflowStore(getattr(config, "team_workflow_store_path", "data/workflows"))
    if requested == "active":
        return store.active() or _baseline(config)
    return store.load(requested)


def pin_team_workflow(config):
    """Resolve once and attach a validated manifest for retries and replay."""
    spec = resolve_team_workflow(config)
    return config.model_copy(update={"team_workflow_spec": spec.model_dump(mode="json")})
