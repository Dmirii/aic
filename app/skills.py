"""Skills: owner-managed instruction folders under `skills/<name>/SKILL.md` (ARCHITECTURE section 5).

A skill is a procedure written as Markdown with a small YAML header (name, description).
A skill is text only: it grants no permission and runs nothing. Every action it describes
still goes through the task policy. The folder is created and edited by the owner through the
dashboard; AIC has no direct write access to it by default (owner decision, 28.12.2026).
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = PROJECT_ROOT / "skills"
SKILL_FILE = "SKILL.md"

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MAX_DESCRIPTION_CHARS = 300
MAX_BODY_CHARS = 20000


class SkillError(ValueError):
    """A skill name, header or body does not pass validation."""


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str

    def summary(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description}

    def full(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description, "body": self.body}


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise SkillError("Skill name must be 1-64 lowercase letters, digits or dashes.")
    return name


def _check_description(description: str) -> str:
    text = (description or "").strip()
    if not text or len(text) > MAX_DESCRIPTION_CHARS or "\n" in text or "\r" in text:
        raise SkillError("Description must be one line of 1-300 characters.")
    return text


def _check_body(body: str) -> str:
    text = (body or "").strip()
    if not text or len(text) > MAX_BODY_CHARS:
        raise SkillError("Skill text must be 1-20000 characters.")
    return text


def _parse(name: str, raw: str) -> Skill | None:
    """Read one SKILL.md. A file that does not match its folder name or format is not a skill."""

    if not raw.startswith("---\n"):
        return None
    header_end = raw.find("\n---\n", 4)
    if header_end == -1:
        return None
    header = raw[4:header_end].splitlines()
    fields: dict[str, str] = {}
    for line in header:
        key, sep, value = line.partition(":")
        if not sep:
            return None
        fields[key.strip()] = value.strip()
    if fields.get("name") != name or not fields.get("description"):
        return None
    body = raw[header_end + len("\n---\n"):].strip()
    return Skill(name=name, description=fields["description"], body=body)


class SkillStore:
    """Reads and writes skills under one root folder. Names are checked before any path is built."""

    def __init__(self, root: Path | str = SKILLS_ROOT) -> None:
        self.root = Path(root).resolve()

    def _path(self, name: str) -> Path:
        _check_name(name)
        path = (self.root / name / SKILL_FILE).resolve()
        if path.parent.parent != self.root:
            raise SkillError("Skill path is outside the skills folder.")
        return path

    def list(self) -> list[dict[str, str]]:
        if not self.root.is_dir():
            return []
        rows: list[dict[str, str]] = []
        for folder in sorted(self.root.iterdir()):
            if not folder.is_dir() or not NAME_RE.fullmatch(folder.name):
                continue
            skill = self.get(folder.name)
            if skill is not None:
                rows.append(skill.summary())
        return rows

    def get(self, name: str) -> Skill | None:
        path = self._path(name)
        if not path.is_file():
            return None
        return _parse(name, path.read_text(encoding="utf-8"))

    def save(self, name: str, description: str, body: str) -> Skill:
        """Create or replace one skill. The file is written in full, then moved into place."""

        path = self._path(name)
        description = _check_description(description)
        body = _check_body(body)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"
        temp = path.with_suffix(".md.tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
        return Skill(name=name, description=description, body=body)

    def delete(self, name: str) -> bool:
        path = self._path(name)
        if not path.is_file():
            return False
        shutil.rmtree(path.parent)
        return True

