"""Filesystem boundaries for user workspaces and Agent Skills.

This module deliberately has no dependency on the Telegram agent so the path
policy can be tested independently and reused by every file-facing feature.
"""
from __future__ import annotations

import os
from pathlib import Path


class PathSecurityError(ValueError):
    """Raised when a path resolves outside its permitted workspace."""


def _canonical(path: Path, *, strict: bool = False) -> Path:
    """Resolve a path and expand Windows 8.3 aliases when the target exists.

    pathlib may return a long path for one lookup and an 8.3 short path for
    another lookup of the same Windows directory. Comparing those strings
    breaks containment checks. GetLongPathNameW gives a stable spelling for
    existing paths; on missing targets the already-canonical parent is kept.
    """
    resolved = Path(path).resolve(strict=strict)
    if os.name == "nt":
        try:
            import ctypes
            get_long = ctypes.windll.kernel32.GetLongPathNameW
            needed = get_long(str(resolved), None, 0)
            if needed:
                buffer = ctypes.create_unicode_buffer(needed + 1)
                written = get_long(str(resolved), buffer, len(buffer))
                if written:
                    resolved = Path(buffer.value)
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    return resolved


def _is_within(path: Path, parent: Path) -> bool:
    path, parent = _canonical(path), _canonical(parent)
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _safe_root(root: Path, *, create: bool = True) -> Path:
    root = Path(root)
    if root.is_symlink():
        raise PathSecurityError(f"workspace root must not be a symlink: {root}")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and root.exists():
        root.chmod(0o700)
    resolved = _canonical(root)
    if not resolved.is_dir():
        raise PathSecurityError(f"workspace root is not a directory: {root}")
    return resolved


def user_root(users_dir: Path, owner: int, *, create: bool = True) -> Path:
    """Return a user's canonical root, rejecting cross-user symlink roots."""
    if not isinstance(owner, int) or owner <= 0:
        raise PathSecurityError("invalid user id")
    users = _safe_root(Path(users_dir), create=create)
    root = Path(users_dir) / str(owner)
    if root.is_symlink():
        raise PathSecurityError("user workspace root must not be a symlink")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and root.exists():
        root.chmod(0o700)
    resolved = _canonical(root)
    expected = _canonical(users / str(owner))
    if resolved != expected:
        raise PathSecurityError("user workspace resolves to an unexpected directory")
    return resolved


def workspace_path(path_text: str, owner: int, users_dir: Path, shared_dir: Path) -> Path:
    """Resolve a /workspace or /shared path and enforce its boundary."""
    raw = (path_text or "").strip()
    if "\x00" in raw:
        raise PathSecurityError("NUL bytes are not allowed in paths")

    if raw == "/shared" or raw.startswith("/shared/"):
        root = _safe_root(Path(shared_dir))
        remainder = raw[len("/shared"):].lstrip("/")
    else:
        root = user_root(users_dir, owner)
        if raw == "/workspace":
            remainder = ""
        elif raw.startswith("/workspace/"):
            remainder = raw[len("/workspace/"):]
        else:
            remainder = raw

    candidate = _canonical(root / remainder)
    if candidate != root and not _is_within(candidate, root):
        raise PathSecurityError("path is outside the permitted workspace")
    return candidate


def workspace_display_path(path: Path, owner: int, users_dir: Path, shared_dir: Path) -> str:
    """Convert a validated filesystem path to the matching container path."""
    resolved = _canonical(Path(path))
    shared = _safe_root(Path(shared_dir))
    personal = user_root(users_dir, owner)
    if resolved == shared or _is_within(resolved, shared):
        return "/shared" + ("/" + resolved.relative_to(shared).as_posix() if resolved != shared else "")
    if resolved == personal or _is_within(resolved, personal):
        return "/workspace" + ("/" + resolved.relative_to(personal).as_posix() if resolved != personal else "")
    raise PathSecurityError("path is outside the permitted workspace")


def skill_entry(root: Path, name: str, anchor: Path) -> Path | None:
    """Return a safe SKILL.md path; reject symlinked roots, folders and files."""
    root, anchor = Path(root), Path(anchor)
    try:
        if root.is_symlink() or _canonical(root.parent) != _canonical(anchor):
            return None
        root_real = _canonical(root)
        if _canonical(root_real.parent) != _canonical(anchor):
            return None
        folder = root_real / name
        if folder.is_symlink():
            return None
        folder_real = _canonical(folder, strict=True)
        if folder_real.parent != root_real:
            return None
        skill_file = folder_real / "SKILL.md"
        if skill_file.is_symlink() or not skill_file.is_file():
            return None
        resolved_file = _canonical(skill_file, strict=True)
        if resolved_file.parent != folder_real:
            return None
        return resolved_file
    except (OSError, RuntimeError):
        return None


def skill_reference(skill_dir: Path, relative: Path) -> Path:
    """Resolve a text reference and ensure it remains below its skill folder."""
    root = _canonical(Path(skill_dir), strict=True)
    target = _canonical(root / relative, strict=True)
    if target == root or not _is_within(target, root) or not target.is_file():
        raise PathSecurityError("skill reference escapes its skill directory")
    return target


def ensure_skill_root(root: Path, anchor: Path) -> Path:
    """Create and return <anchor>/skills, refusing a symlinked skills folder."""
    root, anchor = Path(root), Path(anchor)
    anchor_real = _safe_root(anchor)
    if root.is_symlink() or root.parent.resolve() != anchor_real:
        raise PathSecurityError("skills directory must be a real child of its allowed root")
    root.mkdir(parents=True, exist_ok=True)
    result = _canonical(root)
    if result.parent != anchor_real:
        raise PathSecurityError("skills directory resolves outside its allowed root")
    return result
