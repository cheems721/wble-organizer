"""Safe Windows filename sanitization, path containment, hashing, and atomic file writes."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

from wble_organizer.models import FileLockedError

_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WHITESPACE_RE = re.compile(r"\s+")
_IS_JUNCTION = getattr(os.path, "isjunction", lambda _p: False)
_INTERNAL_SEGMENTS = frozenset({".git", ".wble-organizer"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _prefix_reserved_name(name: str) -> str:
    first_part = name.split(".", 1)[0]
    if first_part.upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{name}"
    return name


def sanitize_filename(name: str, max_len: int = 120) -> str:
    """Sanitize a string into a safe Windows filename while preserving extension on truncation."""
    if max_len <= 0:
        return ""

    cleaned = _ILLEGAL_CHARS_RE.sub("", name)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        return "unnamed"[:max_len]

    cleaned = _prefix_reserved_name(cleaned)

    if len(cleaned) > max_len:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and stem and 0 < len(ext) <= 15 and " " not in ext and len(ext) + 1 < max_len:
            suffix = f".{ext}"
            allowed_stem = max_len - len(suffix)
            stem_part = stem[:allowed_stem].rstrip(" .")
            if not stem_part:
                stem_part = "unnamed"[:allowed_stem]
            cleaned = f"{stem_part}{suffix}"
        else:
            cleaned = cleaned[:max_len].rstrip(" .")

    cleaned = _prefix_reserved_name(cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")

    return cleaned or "unnamed"[:max_len]


def is_symlink_or_junction(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows NTFS junction (failing closed on OSError)."""
    try:
        return path.is_symlink() or bool(_IS_JUNCTION(path))
    except OSError:
        return True


def validate_windows_segment(segment: str, label: str = "folder name") -> str:
    """Validate a single path segment against Windows illegal characters, reserved names, and internal dirs."""
    cleaned = segment.strip()
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Invalid {label}: {segment!r}")
    if _ILLEGAL_CHARS_RE.search(cleaned):
        raise ValueError(f"Invalid characters in {label}: {segment!r}")
    if cleaned.endswith("."):
        raise ValueError(f"Trailing dot not allowed in {label}: {segment!r}")
    first_part = cleaned.split(".", 1)[0]
    if first_part.upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"Reserved Windows device name in {label}: {segment!r}")
    if cleaned.lower() in _INTERNAL_SEGMENTS:
        raise ValueError(f"Reserved internal directory in {label}: {segment!r}")
    return cleaned


def ensure_within_root(root: Path, target: Path) -> Path:
    """Resolve `target` and verify it remains inside `root`, raising ValueError on traversal."""
    resolved_root = Path(root).resolve()
    target_path = Path(target)
    if not target_path.is_absolute():
        if target_path.drive or target_path.root:
            raise ValueError(f"Drive-relative or rooted path rejected: {target!r}")
        candidate = (resolved_root / target_path).resolve()
    else:
        candidate = target_path.resolve()

    if not candidate.is_relative_to(resolved_root):
        raise ValueError(f"Path traversal detected: {target!r} escapes root {resolved_root!r}")
    return candidate


def ensure_study_path_within_root(root: Path, target: Path | str) -> Path:
    """Verify `target` resolves inside `root` and is not root or an internal Git/metadata path."""
    if isinstance(target, str) and not target.strip():
        raise ValueError(f"Invalid empty study path: {target!r}")
    resolved_root = Path(root).resolve()
    candidate = ensure_within_root(resolved_root, Path(target))
    if candidate == resolved_root:
        raise ValueError(f"Study path cannot be library root: {target!r}")
    lower_parts = tuple(part.lower() for part in candidate.relative_to(resolved_root).parts)
    if any(part in _INTERNAL_SEGMENTS for part in lower_parts) or lower_parts == (".gitignore",):
        raise ValueError(f"Cannot access internal repository path: {target!r}")
    return candidate


def clamp_filename_for_root(
    root: Path,
    parent_dir: Path,
    filename: str,
    max_total_len: int = 235,
) -> str:
    """Clamp `filename` stem so `parent_dir / filename` stays within `max_total_len` chars for Windows MAX_PATH."""
    resolved_root = Path(root).resolve()
    parent_path = Path(parent_dir)
    if not parent_path.is_absolute():
        parent_path = ensure_within_root(resolved_root, parent_path)
    else:
        parent_path = parent_path.resolve()

    prefix_len = len(str(parent_path)) + 1
    allowed_len = max_total_len - prefix_len
    if allowed_len <= 0:
        raise ValueError(
            f"Parent directory exceeds Windows safe path budget ({prefix_len} >= {max_total_len}): {parent_path}"
        )
    if len(filename) <= allowed_len:
        return filename
    return sanitize_filename(filename, max_len=allowed_len)


def disambiguate_path(path: Path, module_id: str) -> Path:
    """Return a deterministic disambiguated path by appending ` (m<module_id>)` before extension."""
    return path.with_name(f"{path.stem} (m{module_id}){path.suffix}")


def sha256_file(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes via a same-directory temp file, raising FileLockedError on PermissionError."""
    target = Path(path)
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(data)
            tmp_file.flush()
        os.replace(tmp_path, target)
        tmp_path = None
    except PermissionError as exc:
        raise FileLockedError(target) from exc
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
