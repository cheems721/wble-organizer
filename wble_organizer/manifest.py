"""Manifest persistence, workspace reconciliation, file moves, and 3-way manifest merge."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any

from wble_organizer.models import (
    CATEGORIES,
    PAST_YEAR_CATEGORY,
    Course,
    FileLockedError,
    LibraryFile,
    ManifestEntry,
)
from wble_organizer.paths import (
    atomic_write_bytes,
    ensure_study_path_within_root,
    is_symlink_or_junction,
    sha256_file,
    validate_windows_segment,
)

MANIFEST_REL_PATH = ".wble-organizer/manifest.json"
COURSES_REL_PATH = ".wble-organizer/courses.json"

_IGNORED_DIRS = frozenset({".git", ".wble-organizer"})
_IGNORED_EXACT_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
_IGNORED_ROOT_NAMES = frozenset({".gitignore"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_rel_path(rel_path: str | Path) -> str:
    return PurePosixPath(str(rel_path).replace("\\", "/")).as_posix()


def _is_ignored_rel_path(parts: tuple[str, ...]) -> bool:
    lower_parts = tuple(part.lower() for part in parts)
    if any(part in _IGNORED_DIRS for part in lower_parts):
        return True
    if len(lower_parts) == 1 and lower_parts[0] in _IGNORED_ROOT_NAMES:
        return True
    name = parts[-1]
    lower_name = name.lower()
    return name.startswith("~$") or lower_name.endswith(".tmp") or lower_name in _IGNORED_EXACT_NAMES


def _scan_library_files(library_root: Path) -> dict[str, Path]:
    root = Path(library_root)
    if not root.exists():
        return {}

    found: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dir_path = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d.lower() in _IGNORED_DIRS or is_symlink_or_junction(dir_path / d):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            full_path = dir_path / filename
            if is_symlink_or_junction(full_path):
                continue
            rel_posix = full_path.relative_to(root).as_posix()
            parts = tuple(rel_posix.split("/"))
            if _is_ignored_rel_path(parts):
                continue
            found[rel_posix] = full_path
    return dict(sorted(found.items()))


def _clone_entry(entry: ManifestEntry, **updates: Any) -> ManifestEntry:
    return replace(entry, **updates)


def _course_folder_of(rel_posix: str) -> str:
    parts = rel_posix.split("/")
    return parts[0] if len(parts) >= 2 else ""


def _parse_iso(ts: str) -> datetime:
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def load_manifest(library_root: Path) -> dict[str, ManifestEntry]:
    """Load the WBLE manifest from `.wble-organizer/manifest.json`, returning {} if absent."""
    manifest_path = Path(library_root) / MANIFEST_REL_PATH
    if not manifest_path.exists():
        return {}

    raw_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict) and "entries" in raw_data and isinstance(raw_data["entries"], dict):
        raw_entries = raw_data["entries"]
    elif isinstance(raw_data, dict):
        raw_entries = raw_data
    else:
        raise ValueError(f"Invalid manifest JSON format in {manifest_path}")

    entries: dict[str, ManifestEntry] = {}
    for key, item in raw_entries.items():
        normalized = dict(item)
        normalized["relative_path"] = _normalize_rel_path(normalized["relative_path"])
        entries[key] = ManifestEntry.from_dict(normalized)
    return entries


def save_manifest(library_root: Path, entries: dict[str, ManifestEntry]) -> None:
    """Persist the manifest atomically with normalized POSIX forward-slash paths."""
    payload: dict[str, dict[str, Any]] = {}
    for key in sorted(entries.keys()):
        data = entries[key].to_dict()
        data["relative_path"] = _normalize_rel_path(data["relative_path"])
        payload[key] = data

    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write_bytes(Path(library_root) / MANIFEST_REL_PATH, encoded)


def load_courses(library_root: Path) -> list[Course]:
    """Load saved course selections from `.wble-organizer/courses.json`, returning [] if absent."""
    courses_path = Path(library_root) / COURSES_REL_PATH
    if not courses_path.exists():
        return []

    raw_data = json.loads(courses_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict) and "courses" in raw_data and isinstance(raw_data["courses"], list):
        raw_courses = raw_data["courses"]
    elif isinstance(raw_data, list):
        raw_courses = raw_data
    else:
        raise ValueError(f"Invalid courses JSON format in {courses_path}")

    return [Course.from_dict(item) for item in raw_courses]


def save_courses(library_root: Path, courses: list[Course]) -> None:
    """Persist course selections atomically to `.wble-organizer/courses.json`."""
    payload = [course.to_dict() for course in courses]
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write_bytes(Path(library_root) / COURSES_REL_PATH, encoded)


def _apply_reconciled_move(entry: ManifestEntry, new_rel: str, now_iso: str) -> ManifestEntry:
    parts = new_rel.split("/")
    valid_categories = (*CATEGORIES, PAST_YEAR_CATEGORY)
    category = parts[1] if len(parts) >= 3 and parts[1] in valid_categories else entry.category
    return _clone_entry(
        entry,
        relative_path=new_rel,
        category=category,
        user_moved=True,
        updated_at=now_iso,
    )


def reconcile_workspace(
    library_root: Path,
    entries: dict[str, ManifestEntry],
    now_iso: str | None = None,
    preserve_missing_keys: set[str] | None = None,
) -> tuple[dict[str, ManifestEntry], list[str], list[str]]:
    """Reconcile manifest entries against on-disk files to detect Explorer moves and deletions."""
    ts = now_iso or _utc_now_iso()
    disk_files = _scan_library_files(library_root)
    updated: dict[str, ManifestEntry] = {
        key: _clone_entry(entry, relative_path=_normalize_rel_path(entry.relative_path))
        for key, entry in entries.items()
    }

    claimed_paths: set[str] = set()
    missing_keys: list[str] = []

    for key in sorted(updated.keys()):
        entry = updated[key]
        if entry.deleted:
            continue
        if entry.relative_path in disk_files:
            claimed_paths.add(entry.relative_path)
        else:
            missing_keys.append(key)

    unclaimed_by_course: dict[str, list[str]] = {}
    for rel in sorted(disk_files.keys()):
        if rel not in claimed_paths:
            unclaimed_by_course.setdefault(_course_folder_of(rel), []).append(rel)

    sha_cache: dict[str, str] = {}

    def _get_sha(rel: str) -> str:
        if rel not in sha_cache:
            sha_cache[rel] = sha256_file(disk_files[rel])
        return sha_cache[rel]

    moved_keys: list[str] = []
    still_missing: list[str] = []

    # Pass 1: match missing files by original SHA-256 within the same course folder
    for key in missing_keys:
        entry = updated[key]
        course_folder = _course_folder_of(entry.relative_path)
        orig_name = entry.relative_path.rsplit("/", 1)[-1]
        candidates = [
            rel
            for rel in unclaimed_by_course.get(course_folder, [])
            if rel not in claimed_paths and _get_sha(rel) == entry.original_sha256
        ]
        if candidates:
            same_name = [rel for rel in candidates if rel.rsplit("/", 1)[-1] == orig_name]
            matched_rel = same_name[0] if same_name else candidates[0]
            claimed_paths.add(matched_rel)
            updated[key] = _apply_reconciled_move(entry, matched_rel, ts)
            moved_keys.append(key)
        else:
            still_missing.append(key)

    # Pass 2: match remaining missing files by exact filename within the same course folder
    truly_missing: list[str] = []
    for key in still_missing:
        entry = updated[key]
        course_folder = _course_folder_of(entry.relative_path)
        orig_name = entry.relative_path.rsplit("/", 1)[-1]
        candidates = [
            rel
            for rel in unclaimed_by_course.get(course_folder, [])
            if rel not in claimed_paths and rel.rsplit("/", 1)[-1] == orig_name
        ]
        if candidates:
            matched_rel = candidates[0]
            claimed_paths.add(matched_rel)
            updated[key] = _apply_reconciled_move(entry, matched_rel, ts)
            moved_keys.append(key)
        else:
            truly_missing.append(key)

    # Pass 3: mark remaining missing files with sticky deleted tombstones
    preserve = preserve_missing_keys or set()
    deleted_keys: list[str] = []
    for key in truly_missing:
        if key in preserve:
            continue
        entry = updated[key]
        updated[key] = _clone_entry(entry, deleted=True, deleted_at=ts, updated_at=ts)
        deleted_keys.append(key)

    return updated, moved_keys, deleted_keys


def move_library_file(
    library_root: Path,
    relative_path: str,
    new_category: str,
    entries: dict[str, ManifestEntry],
    subfolder: str = "",
) -> str:
    """Move a library file to a category (and optional subfolder) safely within `library_root`."""
    root = Path(library_root).resolve()
    src = ensure_study_path_within_root(root, relative_path)
    raw_path = Path(relative_path)
    if not raw_path.is_absolute() and not raw_path.drive and not raw_path.root:
        cur = root
        for seg in raw_path.parts:
            if seg in {"", "."}:
                continue
            cur = cur / seg
            if is_symlink_or_junction(cur):
                raise ValueError(f"Refusing to move symlink or junction path: {relative_path!r}")
    elif is_symlink_or_junction(raw_path):
        raise ValueError(f"Refusing to move symlink or junction path: {relative_path!r}")

    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Source file not found: {src}")

    src_rel = src.relative_to(root).as_posix()
    src_parts = src_rel.split("/")
    if len(src_parts) < 2:
        raise ValueError(f"File must be inside a course folder: {relative_path!r}")
    course_folder = src_parts[0]

    raw_cat = new_category.strip()
    if not raw_cat or "/" in raw_cat or "\\" in raw_cat:
        raise ValueError(f"Invalid category name: {new_category!r}")
    clean_category = validate_windows_segment(raw_cat, "category")

    clean_subfolder = subfolder.replace("\\", "/").strip("/")
    sub_parts: list[str] = []
    if clean_subfolder:
        for seg in clean_subfolder.split("/"):
            sub_parts.append(validate_windows_segment(seg, "subfolder"))

    target_rel_path = Path(course_folder, clean_category, *sub_parts, src.name)
    target = ensure_study_path_within_root(root, target_rel_path)
    course_root = (root / course_folder).resolve()
    if not target.is_relative_to(course_root):
        raise ValueError(f"Target path escapes course folder: {target_rel_path!r}")

    new_rel = target.relative_to(root).as_posix()
    if target == src:
        return new_rel
    if target.exists():
        raise FileExistsError(f"Destination file already exists: {new_rel}")

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        src.rename(target)
    except PermissionError as exc:
        raise FileLockedError(src) from exc

    ts = _utc_now_iso()
    updated_manifest = False
    for entry in entries.values():
        if not entry.deleted and _normalize_rel_path(entry.relative_path) == src_rel:
            entry.relative_path = new_rel
            entry.category = clean_category
            entry.user_moved = True
            entry.updated_at = ts
            updated_manifest = True

    if updated_manifest:
        save_manifest(root, entries)

    return new_rel


def restore_deleted_entry(entries: dict[str, ManifestEntry], key: str) -> ManifestEntry:
    """Clear the sticky deleted tombstone on a manifest entry so it can be re-downloaded."""
    entry = entries[key]
    entry.deleted = False
    entry.deleted_at = None
    entry.updated_at = _utc_now_iso()
    return entry


def list_library_files(library_root: Path, entries: dict[str, ManifestEntry]) -> list[LibraryFile]:
    """List all non-transient files under `library_root`, annotating WBLE-tracked items."""
    disk_files = _scan_library_files(library_root)
    active_by_path: dict[str, ManifestEntry] = {
        _normalize_rel_path(entry.relative_path): entry
        for entry in entries.values()
        if not entry.deleted
    }

    items: list[LibraryFile] = []
    for rel_posix, full_path in disk_files.items():
        parts = rel_posix.split("/")
        course_folder = parts[0] if len(parts) >= 2 else ""
        category = parts[1] if len(parts) >= 3 else "Others"
        entry = active_by_path.get(rel_posix)

        items.append(
            LibraryFile(
                relative_path=rel_posix,
                course_folder=course_folder,
                category=category,
                filename=full_path.name,
                is_wble=entry is not None,
                manifest_key=entry.key if entry is not None else None,
                confidence=entry.confidence if entry is not None else None,
                updated_badge=entry.updated_badge if entry is not None else False,
                size_bytes=full_path.stat().st_size,
            )
        )
    return items


def merge_manifests(
    base: dict[str, ManifestEntry],
    local: dict[str, ManifestEntry],
    remote: dict[str, ManifestEntry],
    local_modified_paths: set[str],
    remote_modified_paths: set[str],
) -> tuple[dict[str, ManifestEntry], list[dict[str, Any]]]:
    """Perform a 3-way manifest merge using `updated_at` LWW with delete-vs-edit preservation."""
    local_mods = {_normalize_rel_path(p) for p in local_modified_paths}
    remote_mods = {_normalize_rel_path(p) for p in remote_modified_paths}

    merged: dict[str, ManifestEntry] = {}
    delete_edit_conflicts: list[dict[str, Any]] = []

    for key in sorted(base.keys() | local.keys() | remote.keys()):
        b = base.get(key)
        l = local.get(key)
        r = remote.get(key)

        candidate_paths = [
            _normalize_rel_path(entry.relative_path)
            for entry in (l, r, b)
            if entry is not None
        ]

        local_deleted_now = l is not None and l.deleted and (b is None or not b.deleted)
        remote_deleted_now = r is not None and r.deleted and (b is None or not b.deleted)
        local_edited = any(p in local_mods for p in candidate_paths)
        remote_edited = any(p in remote_mods for p in candidate_paths)

        delete_edit_case: tuple[str, str, ManifestEntry | None, ManifestEntry] | None = None
        if local_deleted_now and remote_edited and not (r is not None and r.deleted):
            assert l is not None
            delete_edit_case = ("local", "remote", r, l)
        elif remote_deleted_now and local_edited and not (l is not None and l.deleted):
            assert r is not None
            delete_edit_case = ("remote", "local", l, r)

        if delete_edit_case is not None:
            deleted_by, modified_by, surviving_side, deleting_side = delete_edit_case
            preserved = (
                surviving_side
                if surviving_side is not None and not surviving_side.deleted
                else (b if b is not None and not b.deleted else deleting_side)
            )
            conflict_path = _normalize_rel_path(preserved.relative_path)
            merged[key] = _clone_entry(
                preserved,
                relative_path=conflict_path,
                deleted=False,
                deleted_at=None,
            )
            delete_edit_conflicts.append(
                {
                    "key": key,
                    "path": conflict_path,
                    "deleted_by": deleted_by,
                    "modified_by": modified_by,
                    "message": f"File '{conflict_path}' was deleted {deleted_by}ly but modified {modified_by}ly.",
                }
            )
            continue

        if l is not None and r is not None:
            if l == r:
                winner = l
            elif b is not None and l == b:
                winner = r
            elif b is not None and r == b:
                winner = l
            else:
                winner = r if _parse_iso(r.updated_at) > _parse_iso(l.updated_at) else l
        elif l is not None:
            winner = l
        elif r is not None:
            winner = r
        else:
            assert b is not None
            winner = b

        merged[key] = _clone_entry(
            winner,
            relative_path=_normalize_rel_path(winner.relative_path),
        )

    return merged, delete_edit_conflicts
