"""Loads the Markdown skills. deepagents skips invalid files silently, so they are checked here."""
import re
from pathlib import Path

import yaml

from src.config import settings

STAGES = ("diagnose", "fix", "review")
SHARED = "shared"
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n(.+)", re.S)
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def skills_root() -> Path:
    return Path(settings.lifecycle_skills_dir).resolve()


def load_catalog() -> dict[str, dict[str, str]]:
    """Return {folder: {skill name: description}}. Raises ValueError on any invalid skill."""
    root, catalog, problems = skills_root(), {}, []
    if not root.is_dir():
        raise ValueError(f"Skills folder {root} does not exist")
    for stage in (SHARED, *STAGES):
        catalog[stage] = {}
        for folder in sorted(p for p in (root / stage).glob("*") if p.is_dir()):
            try:
                name, description = _read(folder)
                catalog[stage][name] = description
            except (OSError, ValueError, yaml.YAMLError) as exc:
                problems.append(f"{stage}/{folder.name}: {exc}")
    unknown = {p.name for p in root.iterdir() if p.is_dir()} - {SHARED, *STAGES}
    problems += [f"{name}: not a stage; use {', '.join((SHARED, *STAGES))}" for name in sorted(unknown)]
    if problems:
        raise ValueError("Invalid skills:\n" + "\n".join(problems))
    return catalog


def _read(folder: Path) -> tuple[str, str]:
    match = _FRONTMATTER.match((folder / "SKILL.md").read_text(encoding="utf-8"))
    if not match:
        raise ValueError("SKILL.md needs frontmatter between --- lines, followed by instructions")
    meta = yaml.safe_load(match[1])
    if not isinstance(meta, dict):
        raise ValueError("frontmatter must be key: value pairs")
    name, description = meta.get("name"), meta.get("description")
    if not isinstance(name, str) or not _NAME.match(name) or len(name) > 64:
        raise ValueError("name must be lowercase letters, digits and hyphens")
    if name != folder.name:
        raise ValueError(f"name {name!r} must match the folder name")
    if not isinstance(description, str) or not 0 < len(description) <= 1024:
        raise ValueError("description is required, up to 1024 characters")
    return name, description
