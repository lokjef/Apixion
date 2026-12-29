"""Agent Skills: разбор SKILL.md."""
from __future__ import annotations

import json
import re
from pathlib import Path

from config import BASE, SHARED_SKILLS, user_dir


# Agent Skills (SKILL.md + YAML frontmatter)
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

SKILL_DESC_RE = re.compile(r"(?m)^description:\s*(.*?)\s*$")

SKILL_FRONT_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)

SKILL_MAX_FILE_CHARS = 20000

SKILL_MAX_INSTRUCTIONS = 60000

SKILL_MAX_REFERENCE_FILE = 50000

SKILL_MAX_REFERENCE_TOTAL = 150000

def _frontmatter_value(block: str, key: str) -> str:
    m = re.search(rf"(?m)^{re.escape(key)}:\s*(.*?)\s*$", block)
    if not m:
        return ""
    value = m.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
        if value[0] == '"':
            try:
                return str(json.loads(value))
            except Exception:
                pass
        return value[1:-1]
    return value

def parse_skill_document(content: str) -> tuple[str, str, str]:
    """Return (name, description, instructions); require minimal valid frontmatter."""
    m = SKILL_FRONT_RE.match(content or "")
    if not m:
        raise ValueError("SKILL.md must start with YAML frontmatter delimited by ---.")
    block = m.group(1)
    name = _frontmatter_value(block, "name")
    description = _frontmatter_value(block, "description")
    if not SKILL_NAME_RE.fullmatch(name):
        raise ValueError("frontmatter name must be a lowercase slug (a-z, 0-9, hyphens).")
    if not description:
        raise ValueError("frontmatter description is required.")
    return name, description, content[m.end():].strip()

def skill_roots(owner: int) -> list[tuple[str, Path]]:
    """Lookup priority: private user skills, shared skills, then bundled skills."""
    return [
        ("user", user_dir(owner) / "skills"),
        ("shared", SHARED_SKILLS),
        ("builtin", BASE / "skills"),
    ]

def _safe_skill_relative(path_text: str) -> Path:
    raw = (path_text or "SKILL.md").replace("\\", "/").strip()
    rel = Path(raw)
    if not raw or rel.is_absolute() or any(part in ("", ".", "..") for part in raw.split("/")):
        raise ValueError("file must be a safe relative path inside the skill folder.")
    if rel.suffix.lower() not in {".md", ".txt", ".json", ".yaml", ".yml", ".csv"}:
        raise ValueError("only text reference files are supported (.md, .txt, .json, .yaml, .yml, .csv).")
    return rel
