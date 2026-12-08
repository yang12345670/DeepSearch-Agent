"""Load only explicitly configured Markdown skills and their routing metadata."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.config import PROJECT_ROOT, settings


@dataclass(frozen=True)
class SkillDefinition:
    name: str
    description: str
    instructions: str


def _skill_path(filename: str) -> Path:
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Skill filenames must be nonempty strings")
    path = Path(filename)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    if path.suffix.lower() != ".md":
        raise ValueError("Skill file entries must be Markdown files")
    return path


def _frontmatter_value(value: str) -> str:
    """Read the single-line string scalars used by this project's skill files.

    Reject unsupported YAML forms instead of interpreting them as metadata.
    Keeping this format deliberately small avoids a runtime YAML dependency.
    """
    value = value.strip()
    if not value or value[0] in "|>![{&*":
        raise ValueError("Skill metadata must contain nonempty single-line strings")
    if value.startswith('"'):
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("Invalid quoted skill metadata") from None
    elif value.startswith("'"):
        if not value.endswith("'") or len(value) < 2:
            raise ValueError("Invalid quoted skill metadata")
        value = value[1:-1].replace("''", "'")
    elif value.lower() in {"null", "~", "true", "false"}:
        raise ValueError("Skill metadata must be strings")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Skill metadata must not be empty")
    return value.strip()


def load_skill_catalog(config=settings) -> dict[str, SkillDefinition]:
    """Validate the routing allowlist; never discover skills from model output.

    Invalid, duplicate, mismatched or empty entries raise instead of exposing a
    partially validated catalog. Each file requires name/description frontmatter.
    """
    if not config.intent_skill_files:
        raise ValueError("INTENT_SKILL_FILES must not be empty")
    return _load_skill_files(config.intent_skill_files)


def load_team_skill_catalog(config=settings) -> dict[str, SkillDefinition]:
    """Add configured internal member capabilities without adding public routes."""
    if not config.intent_skill_files:
        raise ValueError("INTENT_SKILL_FILES must not be empty")
    return _load_skill_files([*config.intent_skill_files, *config.team_skill_files])


def _load_skill_files(filenames: list[str]) -> dict[str, SkillDefinition]:
    catalog: dict[str, SkillDefinition] = {}
    paths: set[Path] = set()
    for filename in filenames:
        path = _skill_path(filename)
        resolved = path.resolve()
        if resolved in paths:
            raise ValueError(f"Duplicate skill file: {path.name}")
        paths.add(resolved)
        content = path.read_text(encoding="utf-8").strip()
        lines = content.splitlines()
        if not lines or lines[0] != "---":
            raise ValueError(f"Missing skill frontmatter: {path.name}")
        try:
            end = lines.index("---", 1)
        except ValueError:
            raise ValueError(f"Invalid skill frontmatter: {path.name}") from None
        metadata: dict[str, str] = {}
        for line in lines[1:end]:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition(":")
            if not separator or key not in {"name", "description"} or key in metadata:
                raise ValueError(f"Invalid skill metadata: {path.name}")
            metadata[key] = _frontmatter_value(value)
        if set(metadata) != {"name", "description"}:
            raise ValueError(f"Missing skill metadata: {path.name}")
        name = metadata["name"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or name != path.stem:
            raise ValueError(f"Skill name must match its filename: {path.name}")
        if name in catalog:
            raise ValueError(f"Duplicate skill name: {name}")
        instructions = "\n".join(lines[end + 1:]).strip()
        if not instructions:
            raise ValueError(f"Empty skill: {path.name}")
        catalog[name] = SkillDefinition(name, metadata["description"], instructions)
    return catalog


def load_skill_instructions(skill_id: str | None = None) -> str:
    if skill_id is not None:
        catalog = load_team_skill_catalog()
        if not isinstance(skill_id, str) or skill_id not in catalog:
            raise ValueError("Unknown skill identifier")
        skill = catalog[skill_id]
        return f"## Skill: {skill.name}.md\n\n{skill.instructions}"

    # Preserve the existing REACT_SKILL_FILES behavior when routing is disabled.
    sections = []
    for filename in settings.react_skill_files:
        path = _skill_path(filename)
        content = path.read_text(encoding="utf-8").strip()
        if content.startswith("---\n"):
            _, separator, content = content[4:].partition("\n---")
            if not separator:
                raise ValueError(f"Invalid skill frontmatter: {path.name}")
        if not content.strip():
            raise ValueError(f"Empty skill: {path.name}")
        sections.append(f"## Skill: {path.name}\n\n{content.strip()}")
    return "\n\n".join(sections)
