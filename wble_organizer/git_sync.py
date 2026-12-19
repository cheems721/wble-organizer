"""Git-backed sync engine, 95 MB pre-commit size guard, conflict orchestrator, and version history."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from wble_organizer.manifest import (
    COURSES_REL_PATH,
    MANIFEST_REL_PATH,
    load_manifest,
    merge_manifests,
    reconcile_workspace,
    save_courses,
    save_manifest,
)
from wble_organizer.models import (
    Course,
    FileLockedError,
    HistoryCommit,
    ManifestEntry,
    PdfMergeResult,
    SyncConflict,
    SyncResult,
)
from wble_organizer.paths import atomic_write_bytes, ensure_within_root
from wble_organizer.pdf_merger import analyze_pdf_merge, apply_pdf_merge
from wble_organizer.portal_timetable import TIMETABLE_REL_PATH, save_timetable
from wble_organizer.study_tools import COURSE_INTEL_REL_PATH, save_course_intel

MAX_FILE_SIZE_BYTES = 95 * 1024 * 1024

LOCAL_BACKUPS_REL_DIR = ".wble-organizer/local/backups"
LOCAL_PREVIEWS_REL_DIR = ".wble-organizer/local/previews"
LOCAL_SYNC_STATE_REL_PATH = ".wble-organizer/local/sync_state.json"
LOCAL_PENDING_DELETE_EDIT_REL_PATH = ".wble-organizer/local/pending_delete_edit.json"

GITIGNORE_PATTERNS: tuple[str, ...] = (
    ".wble-organizer/local/",
    "~$*",
    "*.tmp",
    "Thumbs.db",
    "desktop.ini",
    ".DS_Store",
)

_DEFAULT_GIT_USER_NAME = "WBLE Organizer"
_DEFAULT_GIT_USER_EMAIL = "wble-organizer@local"
_STAGE_BATCH_SIZE = 50
_VALID_CONFLICT_CHOICES = frozenset({"local", "remote", "both", "merge"})

_URL_CREDS_RE = re.compile(r"://[^/\s@]+@")
_HELPER_PREFIX_RE = re.compile(r"^[A-Za-z0-9_.-]+::")
_WIN_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SCP_REMOTE_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:")
_LOCKED_UNLINK_RE = re.compile(
    r"""unable to (?:unlink old|create(?: file)?)\s+(?:'([^']+)'|"([^"]+)"|([^\r\n(:]+?))(?=\s*[:(\r\n]|$)""",
    re.IGNORECASE,
)
_LOCKED_PATH_QUOTED_RE = re.compile(
    r"""(?:'([^']+)'|"([^"]+)"|(?:^|:\s+)([^\r\n:'"]+))\s*:\s*Permission denied""",
    re.IGNORECASE | re.MULTILINE,
)


class GitSyncError(RuntimeError):
    """Raised when a Git synchronization operation fails unexpectedly."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GCM_INTERACTIVE", "never")
    return env


def _redact_git_text(text: str) -> str:
    return _URL_CREDS_RE.sub("://***@", text)


def _run_git(
    library_root: Path,
    args: list[str],
    *,
    check: bool = True,
    text: bool = True,
    quotepath_off: bool = True,
) -> subprocess.CompletedProcess[Any]:
    cmd = ["git"]
    if quotepath_off:
        cmd.extend(["-c", "core.quotepath=false"])
    cmd.extend(args)
    proc = subprocess.run(
        cmd,
        cwd=Path(library_root),
        capture_output=True,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
        shell=False,
        env=_git_env(),
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode("utf-8", errors="replace")
        stdout = proc.stdout if isinstance(proc.stdout, str) else proc.stdout.decode("utf-8", errors="replace")
        detail = _redact_git_text((stderr or stdout).strip())
        safe_args = _redact_git_text(" ".join(args))
        raise GitSyncError(f"git {safe_args} failed (exit {proc.returncode}): {detail}")
    return proc


def _validate_branch_name(branch: str) -> str:
    cleaned = branch.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or cleaned.startswith("+")
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.endswith(".")
        or cleaned.endswith(".lock")
        or ".." in cleaned
        or "@{" in cleaned
        or "//" in cleaned
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
        or any(bad in cleaned for bad in ("\\", ":", "~", "^", "?", "*", "["))
    ):
        raise ValueError(f"Invalid Git branch name: {branch!r}")
    return cleaned


def _validate_commit_ref(commit_sha: str) -> str:
    cleaned = commit_sha.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or ".." in cleaned
        or ":" in cleaned
        or "@{" in cleaned
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise ValueError(f"Invalid Git commit reference: {commit_sha!r}")
    return cleaned


def _validate_remote_url(remote_url: str) -> str:
    cleaned = remote_url.strip()
    if not cleaned or cleaned.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"Invalid Git remote URL: {remote_url!r}")
    if _HELPER_PREFIX_RE.match(cleaned):
        raise ValueError(f"Unsupported Git remote helper URL: {remote_url!r}")
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError(f"UNC paths are not allowed for Git remote URL: {remote_url!r}")

    if "://" in cleaned:
        parsed = urlparse(cleaned)
        scheme = parsed.scheme.lower()
        if scheme == "https":
            if not parsed.hostname:
                raise ValueError(f"Git remote URL missing host: {remote_url!r}")
            if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
                raise ValueError(f"Embedded credentials are not allowed in HTTPS Git remote URL: {remote_url!r}")
            return cleaned
        if scheme == "ssh":
            if not parsed.hostname:
                raise ValueError(f"Git remote URL missing host: {remote_url!r}")
            if parsed.password is not None:
                raise ValueError(f"Embedded password is not allowed in SSH Git remote URL: {remote_url!r}")
            return cleaned
        if scheme == "file":
            if parsed.netloc or not parsed.path.strip("/"):
                raise ValueError(f"Only local file:/// paths are allowed for Git file remotes: {remote_url!r}")
            return cleaned
        raise ValueError(f"Unsupported Git remote URL scheme: {remote_url!r}")

    if _WIN_DRIVE_ABS_RE.match(cleaned) or _SCP_REMOTE_RE.match(cleaned):
        return cleaned
    if ":" in cleaned:
        raise ValueError(f"Unsupported Git remote URL format: {remote_url!r}")
    return cleaned


def _to_rel_posix(library_root: Path, relative_path: str | Path) -> str:
    root = Path(library_root).resolve()
    raw = str(relative_path).replace("\\", "/").strip()
    if not raw or raw == ".":
        raise ValueError(f"Invalid relative path: {relative_path!r}")
    target = ensure_within_root(root, Path(raw))
    if target == root:
        raise ValueError(f"Relative path cannot be repository root: {relative_path!r}")
    return target.relative_to(root).as_posix()


def _has_head(library_root: Path) -> bool:
    proc = _run_git(library_root, ["rev-parse", "--verify", "HEAD"], check=False)
    return proc.returncode == 0


def _has_merge_head(library_root: Path) -> bool:
    proc = _run_git(library_root, ["rev-parse", "--verify", "MERGE_HEAD"], check=False)
    return proc.returncode == 0


def _has_remote(library_root: Path, name: str = "origin") -> bool:
    proc = _run_git(library_root, ["remote", "get-url", name], check=False)
    return proc.returncode == 0


def _remote_branch_exists(library_root: Path, branch: str, remote: str = "origin") -> bool:
    proc = _run_git(
        library_root,
        ["rev-parse", "--verify", f"refs/remotes/{remote}/{branch}"],
        check=False,
    )
    return proc.returncode == 0


def _ensure_gitignore(library_root: Path) -> bool:
    gi_path = Path(library_root) / ".gitignore"
    existing_text = ""
    if gi_path.exists():
        existing_text = gi_path.read_text(encoding="utf-8", errors="replace")

    lines = existing_text.splitlines()
    present = {line.strip() for line in lines if line.strip()}
    missing = [pattern for pattern in GITIGNORE_PATTERNS if pattern not in present]

    if gi_path.exists() and not missing:
        return False

    new_lines = list(lines) + missing
    content = "\n".join(new_lines).rstrip("\n") + "\n"
    atomic_write_bytes(gi_path, content.encode("utf-8"))
    return True


def _ensure_git_user_if_unset(library_root: Path) -> None:
    name_proc = _run_git(library_root, ["config", "--get", "user.name"], check=False)
    if name_proc.returncode != 0 or not name_proc.stdout.strip():
        _run_git(library_root, ["config", "--local", "user.name", _DEFAULT_GIT_USER_NAME])

    email_proc = _run_git(library_root, ["config", "--get", "user.email"], check=False)
    if email_proc.returncode != 0 or not email_proc.stdout.strip():
        _run_git(library_root, ["config", "--local", "user.email", _DEFAULT_GIT_USER_EMAIL])


def init_library_repo(
    library_root: Path,
    remote_url: str | None = None,
    branch: str = "main",
) -> None:
    """Initialize a Git repository for the library, writing `.gitignore` and optional `origin` remote."""
    clean_branch = _validate_branch_name(branch)
    root = Path(library_root).resolve()
    root.mkdir(parents=True, exist_ok=True)

    if not (root / ".git").exists():
        init_proc = _run_git(root, ["init", "-b", clean_branch], check=False)
        if init_proc.returncode != 0:
            _run_git(root, ["init"])
            _run_git(root, ["symbolic-ref", "HEAD", f"refs/heads/{clean_branch}"])
    elif not _has_head(root):
        _run_git(root, ["symbolic-ref", "HEAD", f"refs/heads/{clean_branch}"])

    _run_git(root, ["config", "--local", "core.quotepath", "false"])
    _run_git(root, ["config", "--local", "core.autocrlf", "false"])
    _run_git(root, ["config", "--local", "core.longpaths", "true"])
    _ensure_git_user_if_unset(root)
    _ensure_gitignore(root)

    if remote_url is not None and remote_url.strip():
        clean_url = _validate_remote_url(remote_url)
        existing_proc = _run_git(root, ["remote", "get-url", "origin"], check=False)
        if existing_proc.returncode == 0:
            if existing_proc.stdout.strip() != clean_url:
                _run_git(root, ["remote", "set-url", "origin", clean_url])
        else:
            _run_git(root, ["remote", "add", "origin", clean_url])


def _parse_status_porcelain_z(raw: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    tokens = raw.split("\0")
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if not token:
            idx += 1
            continue
        xy = token[:2]
        rel_path = token[3:]
        entries.append((xy, rel_path))
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            idx += 2
        else:
            idx += 1
    return entries


def _list_nul_paths(library_root: Path, args: list[str]) -> list[str]:
    proc = _run_git(library_root, args)
    return [p for p in proc.stdout.split("\0") if p]


def _stage_paths_in_batches(library_root: Path, paths: list[str]) -> None:
    for idx in range(0, len(paths), _STAGE_BATCH_SIZE):
        batch = paths[idx : idx + _STAGE_BATCH_SIZE]
        _run_git(library_root, ["add", "--", *batch])


def _unstage_path(library_root: Path, rel_path: str) -> None:
    if _has_head(library_root):
        _run_git(library_root, ["reset", "-q", "HEAD", "--", rel_path], check=False)
    else:
        _run_git(library_root, ["rm", "--cached", "-q", "--", rel_path], check=False)


def _scan_and_stage_allowed_files(library_root: Path, size_limit: int) -> list[str]:
    root = Path(library_root).resolve()
    status_proc = _run_git(root, ["status", "--porcelain", "-z", "-uall"])
    entries = _parse_status_porcelain_z(status_proc.stdout)

    oversized_warnings: list[str] = []
    stage_paths: list[str] = []

    for xy, rel in entries:
        rel_posix = PurePosixPath(rel.replace("\\", "/")).as_posix()
        if rel_posix == ".wble-organizer/local" or rel_posix.startswith(".wble-organizer/local/"):
            continue
        full_path = ensure_within_root(root, Path(rel_posix))
        if full_path.exists() and full_path.is_file():
            size = full_path.stat().st_size
            if size > size_limit:
                oversized_warnings.append(
                    f"Skipped oversized file '{rel_posix}' ({size} bytes exceeds limit of {size_limit} bytes)."
                )
                if xy[0] not in (" ", "?"):
                    _unstage_path(root, rel_posix)
                continue
        stage_paths.append(rel_posix)

    if stage_paths:
        _stage_paths_in_batches(root, stage_paths)
    return oversized_warnings


def _staged_change_count(library_root: Path) -> int:
    if _has_head(library_root):
        return len(_list_nul_paths(library_root, ["diff", "--cached", "--name-only", "-z"]))
    return len(_list_nul_paths(library_root, ["ls-files", "--cached", "-z"]))


def _read_pending_restores(library_root: Path) -> set[str]:
    state_path = Path(library_root) / LOCAL_SYNC_STATE_REL_PATH
    if not state_path.is_file():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()
    raw = data.get("pending_restores")
    if not isinstance(raw, list):
        return set()
    return {str(k) for k in raw if k}


def _reconcile_manifest_if_present(
    library_root: Path,
    preserve_missing_keys: set[str] | None = None,
) -> None:
    root = Path(library_root).resolve()
    manifest_file = root / MANIFEST_REL_PATH
    if not manifest_file.exists():
        return
    manifest = load_manifest(root)
    preserve = set(preserve_missing_keys or ()) | _read_pending_restores(root)
    updated, moved_keys, deleted_keys = reconcile_workspace(
        root,
        manifest,
        preserve_missing_keys=preserve or None,
    )
    if updated != manifest or moved_keys or deleted_keys:
        save_manifest(root, updated)


def _read_git_blob(library_root: Path, spec: str) -> bytes | None:
    proc = _run_git(library_root, ["show", spec], check=False, text=False, quotepath_off=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _parse_manifest_bytes(raw: bytes | None) -> dict[str, ManifestEntry]:
    if not raw:
        return {}
    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, dict) and "entries" in data and isinstance(data["entries"], dict):
        raw_entries = data["entries"]
    elif isinstance(data, dict):
        raw_entries = data
    else:
        raise ValueError("Invalid manifest JSON in Git stage")
    entries: dict[str, ManifestEntry] = {}
    for key, item in raw_entries.items():
        normalized = dict(item)
        normalized["relative_path"] = PurePosixPath(
            str(normalized["relative_path"]).replace("\\", "/")
        ).as_posix()
        entries[key] = ManifestEntry.from_dict(normalized)
    return entries


def _list_unmerged_stages(library_root: Path) -> dict[str, set[int]]:
    proc = _run_git(library_root, ["ls-files", "-u", "-z"])
    stages_by_path: dict[str, set[int]] = {}
    for record in proc.stdout.split("\0"):
        if not record or "\t" not in record:
            continue
        meta, rel_path = record.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3:
            continue
        stage = int(parts[2])
        rel_posix = PurePosixPath(rel_path.replace("\\", "/")).as_posix()
        stages_by_path.setdefault(rel_posix, set()).add(stage)
    return stages_by_path


def _merge_modified_path_sets(library_root: Path) -> tuple[set[str], set[str]]:
    base_proc = _run_git(library_root, ["merge-base", "HEAD", "MERGE_HEAD"], check=False)
    if base_proc.returncode == 0 and base_proc.stdout.strip():
        base_sha = base_proc.stdout.strip()
        local_mods = set(_list_nul_paths(library_root, ["diff", "--name-only", "-z", base_sha, "HEAD"]))
        remote_mods = set(_list_nul_paths(library_root, ["diff", "--name-only", "-z", base_sha, "MERGE_HEAD"]))
        return local_mods, remote_mods

    local_mods = set(_list_nul_paths(library_root, ["ls-tree", "-r", "--name-only", "-z", "HEAD"]))
    remote_mods = set(_list_nul_paths(library_root, ["ls-tree", "-r", "--name-only", "-z", "MERGE_HEAD"]))
    return local_mods, remote_mods


def _auto_resolve_gitignore_conflict(library_root: Path) -> None:
    root = Path(library_root).resolve()
    local_raw = _read_git_blob(root, ":2:.gitignore") or b""
    remote_raw = _read_git_blob(root, ":3:.gitignore") or b""
    merged_lines: list[str] = []
    seen: set[str] = set()
    for text_block in (local_raw.decode("utf-8", errors="replace"), remote_raw.decode("utf-8", errors="replace")):
        for line in text_block.splitlines():
            stripped = line.strip()
            if stripped and stripped not in seen:
                seen.add(stripped)
                merged_lines.append(stripped)
    for pattern in GITIGNORE_PATTERNS:
        if pattern not in seen:
            seen.add(pattern)
            merged_lines.append(pattern)
    atomic_write_bytes(root / ".gitignore", ("\n".join(merged_lines) + "\n").encode("utf-8"))
    _run_git(root, ["add", "--", ".gitignore"])


def _parse_courses_bytes(raw: bytes | None) -> list[Course]:
    if not raw:
        return []
    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, dict) and "courses" in data and isinstance(data["courses"], list):
        raw_courses = data["courses"]
    elif isinstance(data, list):
        raw_courses = data
    else:
        raise ValueError("Invalid courses JSON in Git stage")
    return [Course.from_dict(item) for item in raw_courses]


def _merge_course_field(base_val: Any, local_val: Any, remote_val: Any, has_base: bool) -> Any:
    if local_val == remote_val:
        return local_val
    if has_base:
        if local_val == base_val:
            return remote_val
        if remote_val == base_val:
            return local_val
    return local_val


def _auto_resolve_courses_conflict(library_root: Path) -> None:
    root = Path(library_root).resolve()
    base_list = _parse_courses_bytes(_read_git_blob(root, f":1:{COURSES_REL_PATH}"))
    local_list = _parse_courses_bytes(_read_git_blob(root, f":2:{COURSES_REL_PATH}"))
    remote_list = _parse_courses_bytes(_read_git_blob(root, f":3:{COURSES_REL_PATH}"))

    base_by_id = {c.course_id: c for c in base_list}
    local_by_id = {c.course_id: c for c in local_list}
    remote_by_id = {c.course_id: c for c in remote_list}

    ordered_ids = list(
        dict.fromkeys(
            [
                *(c.course_id for c in local_list),
                *(c.course_id for c in remote_list),
                *(c.course_id for c in base_list),
            ]
        )
    )

    merged: list[Course] = []
    for cid in ordered_ids:
        b = base_by_id.get(cid)
        l = local_by_id.get(cid)
        r = remote_by_id.get(cid)
        if l is not None and r is not None:
            has_base = b is not None
            merged.append(
                Course(
                    course_id=cid,
                    raw_title=_merge_course_field(b.raw_title if b else None, l.raw_title, r.raw_title, has_base),
                    folder_name=_merge_course_field(b.folder_name if b else None, l.folder_name, r.folder_name, has_base),
                    enabled=_merge_course_field(b.enabled if b else None, l.enabled, r.enabled, has_base),
                    preferred_code=_merge_course_field(
                        b.preferred_code if b else None, l.preferred_code, r.preferred_code, has_base
                    ),
                )
            )
        elif l is not None:
            if b is None or l != b:
                merged.append(l)
        elif r is not None:
            if b is None or r != b:
                merged.append(r)

    save_courses(root, merged)
    _run_git(root, ["add", "--", COURSES_REL_PATH])


def _parse_json_dict_bytes(raw: bytes | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _auto_resolve_course_intel_conflict(library_root: Path) -> None:
    root = Path(library_root).resolve()
    local_map = _parse_json_dict_bytes(_read_git_blob(root, f":2:{COURSE_INTEL_REL_PATH}"))
    remote_map = _parse_json_dict_bytes(_read_git_blob(root, f":3:{COURSE_INTEL_REL_PATH}"))
    merged: dict[str, dict[str, Any]] = {}
    for cid in dict.fromkeys([*local_map.keys(), *remote_map.keys()]):
        l_val = local_map.get(cid)
        r_val = remote_map.get(cid)
        if isinstance(l_val, dict) and isinstance(r_val, dict):
            l_ts = str(l_val.get("updated_at") or "")
            r_ts = str(r_val.get("updated_at") or "")
            merged[cid] = r_val if r_ts > l_ts else l_val
        elif isinstance(l_val, dict):
            merged[cid] = l_val
        elif isinstance(r_val, dict):
            merged[cid] = r_val
    save_course_intel(root, merged)
    _run_git(root, ["add", "--", COURSE_INTEL_REL_PATH])


def _auto_resolve_timetable_conflict(library_root: Path) -> None:
    root = Path(library_root).resolve()
    local_data = _parse_json_dict_bytes(_read_git_blob(root, f":2:{TIMETABLE_REL_PATH}"))
    remote_data = _parse_json_dict_bytes(_read_git_blob(root, f":3:{TIMETABLE_REL_PATH}"))
    l_ts = str(local_data.get("fetched_at") or "")
    r_ts = str(remote_data.get("fetched_at") or "")
    chosen = remote_data if r_ts > l_ts else (local_data or remote_data)
    if not chosen:
        chosen = {"fetched_at": None, "classes": [], "exams": [], "warnings": []}
    save_timetable(root, chosen)
    _run_git(root, ["add", "--", TIMETABLE_REL_PATH])


def _auto_resolve_manifest_conflict(library_root: Path) -> list[dict[str, Any]]:
    root = Path(library_root).resolve()
    base_entries = _parse_manifest_bytes(_read_git_blob(root, f":1:{MANIFEST_REL_PATH}"))
    local_entries = _parse_manifest_bytes(_read_git_blob(root, f":2:{MANIFEST_REL_PATH}"))
    remote_entries = _parse_manifest_bytes(_read_git_blob(root, f":3:{MANIFEST_REL_PATH}"))
    local_mods, remote_mods = _merge_modified_path_sets(root)
    merged, delete_edit_conflicts = merge_manifests(
        base_entries, local_entries, remote_entries, local_mods, remote_mods
    )
    save_manifest(root, merged)
    _run_git(root, ["add", "--", MANIFEST_REL_PATH])
    return delete_edit_conflicts


def _is_git_lock_error(detail: str) -> bool:
    lower = detail.lower()
    return "permission denied" in lower or "unable to unlink" in lower or "unable to create" in lower


def _read_conflict_pdf_blobs(
    library_root: Path,
    rel_posix: str,
    stages: set[int],
) -> tuple[bytes | None, bytes, bytes]:
    base_bytes = _read_git_blob(library_root, f":1:{rel_posix}") if 1 in stages else None
    local_bytes = _read_git_blob(library_root, f":2:{rel_posix}")
    remote_bytes = _read_git_blob(library_root, f":3:{rel_posix}")
    if local_bytes is None or remote_bytes is None:
        raise GitSyncError(f"Missing PDF conflict stages for {rel_posix}")
    return base_bytes, local_bytes, remote_bytes


def _build_conflict_descriptor(
    library_root: Path,
    rel_path: str,
    stages: set[int],
) -> SyncConflict:
    has_local = 2 in stages
    has_remote = 3 in stages
    if not has_local and not has_remote:
        return SyncConflict(
            path=rel_path,
            kind="delete_edit",
            message=(
                f"File '{rel_path}' was renamed or removed differently on both sides. "
                "Resolve to clear the obsolete path while keeping renamed copies."
            ),
        )
    if not has_local or not has_remote:
        deleted_side = "locally" if not has_local else "on remote"
        modified_side = "on remote" if not has_local else "locally"
        return SyncConflict(
            path=rel_path,
            kind="delete_edit",
            message=f"File '{rel_path}' was deleted {deleted_side} but modified {modified_side}.",
        )

    if rel_path.lower().endswith(".pdf"):
        try:
            base_bytes, local_bytes, remote_bytes = _read_conflict_pdf_blobs(
                library_root, rel_path, stages
            )
            pdf_result: PdfMergeResult = analyze_pdf_merge(base_bytes, local_bytes, remote_bytes)
        except Exception as exc:
            return SyncConflict(
                path=rel_path,
                kind="binary",
                message=f"PDF '{rel_path}' could not be parsed for annotation merge ({exc}). Choose Local, Remote, or Keep Both.",
            )
        if pdf_result.base_diverged:
            return SyncConflict(
                path=rel_path,
                kind="pdf_base_diverged",
                message=f"PDF content in '{rel_path}' changed on both sides. Choose Local, Remote, or Keep Both.",
                pdf_result=pdf_result,
            )
        if pdf_result.conflicts:
            return SyncConflict(
                path=rel_path,
                kind="pdf_annotation",
                message=f"{len(pdf_result.conflicts)} annotation conflict(s) in '{rel_path}'.",
                pdf_result=pdf_result,
            )

    return SyncConflict(
        path=rel_path,
        kind="binary",
        message=f"Conflicting changes in '{rel_path}'. Choose Local, Remote, or Keep Both.",
    )


def _extract_locked_path_from_stderr(library_root: Path, stderr: str) -> Path | None:
    for pattern in (_LOCKED_UNLINK_RE, _LOCKED_PATH_QUOTED_RE):
        match = pattern.search(stderr)
        if match:
            rel = next((group for group in match.groups() if group), "").strip()
            if not rel:
                continue
            try:
                return ensure_within_root(library_root, Path(rel.replace("\\", "/")))
            except ValueError:
                return Path(library_root) / rel
    return None


def _read_pending_delete_edit_conflicts(library_root: Path) -> list[dict[str, Any]]:
    path = Path(library_root) / LOCAL_PENDING_DELETE_EDIT_REL_PATH
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _write_pending_delete_edit_conflicts(library_root: Path, items: list[dict[str, Any]]) -> None:
    path = Path(library_root) / LOCAL_PENDING_DELETE_EDIT_REL_PATH
    if not items:
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        return
    atomic_write_bytes(path, (json.dumps(items, indent=2) + "\n").encode("utf-8"))


def _abort_merge_safely(library_root: Path) -> None:
    if _has_merge_head(library_root):
        _run_git(library_root, ["merge", "--abort"], check=False)
    _write_pending_delete_edit_conflicts(library_root, [])


def _is_push_non_fast_forward(detail: str) -> bool:
    lower = detail.lower()
    return (
        "non-fast-forward" in lower
        or "fetch first" in lower
        or "[rejected]" in lower
        or "rejected" in lower
    )


def _format_push_failure(push_err: str, offline_prefix: str) -> tuple[bool, str]:
    if _is_push_non_fast_forward(push_err):
        return False, "Remote has newer commits — click Sync Now again to merge."
    return True, f"{offline_prefix}: {push_err}"


def _push_branch(library_root: Path, branch: str, *, set_upstream: bool = False) -> tuple[bool, str]:
    args = ["push"]
    if set_upstream:
        args.append("-u")
    args.extend(["origin", branch])
    proc = _run_git(library_root, args, check=False)
    if proc.returncode != 0:
        detail = _redact_git_text((proc.stderr or proc.stdout).strip())
        return False, detail
    return True, ""


def _ahead_commit_count(library_root: Path, branch: str) -> int:
    if not _has_head(library_root):
        return 0
    if not _remote_branch_exists(library_root, branch):
        return int(_run_git(library_root, ["rev-list", "--count", "HEAD"]).stdout.strip() or "0")
    proc = _run_git(
        library_root,
        ["rev-list", "--count", f"refs/remotes/origin/{branch}..HEAD"],
        check=False,
    )
    if proc.returncode != 0:
        return 0
    return int(proc.stdout.strip() or "0")


def _try_initial_unborn_pull(library_root: Path, branch: str) -> SyncResult | None:
    """Handle a clean second PC (no commits and no local files beyond `.gitignore`) pulling a populated remote."""
    root = Path(library_root).resolve()
    entries = _parse_status_porcelain_z(_run_git(root, ["status", "--porcelain", "-z", "-uall"]).stdout)
    non_gi = [rel for _, rel in entries if PurePosixPath(rel.replace("\\", "/")).as_posix() != ".gitignore"]
    if non_gi:
        return None

    fetch_proc = _run_git(root, ["fetch", "origin"], check=False)
    if fetch_proc.returncode != 0:
        return None
    if not _remote_branch_exists(root, branch):
        return None

    gi_path = root / ".gitignore"
    if gi_path.exists():
        try:
            gi_path.unlink()
        except PermissionError as exc:
            raise FileLockedError(gi_path) from exc

    checkout_proc = _run_git(
        root,
        ["checkout", "-B", branch, f"refs/remotes/origin/{branch}"],
        check=False,
    )
    if checkout_proc.returncode != 0:
        _ensure_gitignore(root)
        detail = (checkout_proc.stderr or checkout_proc.stdout).strip()
        if _is_git_lock_error(detail):
            locked = _extract_locked_path_from_stderr(root, detail) or root
            raise FileLockedError(locked)
        raise GitSyncError(f"Initial remote checkout failed: {detail}")

    _ensure_gitignore(root)
    return SyncResult(
        committed=False,
        pushed=False,
        offline=False,
        message=f"Synced initial library from origin/{branch}.",
    )


def _preserve_surviving_delete_edit_file(library_root: Path, rel_path: str, stages: set[int]) -> None:
    root = Path(library_root).resolve()
    target = ensure_within_root(root, Path(rel_path))
    if 2 in stages and 3 not in stages:
        surviving_bytes = _read_git_blob(root, f":2:{rel_path}")
    elif 3 in stages and 2 not in stages:
        surviving_bytes = _read_git_blob(root, f":3:{rel_path}")
    else:
        return

    if surviving_bytes is None:
        return
    if not target.exists() or target.read_bytes() != surviving_bytes:
        atomic_write_bytes(target, surviving_bytes)


def _orchestrate_merge_conflicts(
    library_root: Path,
    device_name: str,
    branch: str,
    committed: bool,
    oversized_warnings: list[str],
) -> SyncResult:
    root = Path(library_root).resolve()
    stages_map = _list_unmerged_stages(root)

    if ".gitignore" in stages_map:
        _auto_resolve_gitignore_conflict(root)
        stages_map.pop(".gitignore", None)

    if COURSES_REL_PATH in stages_map:
        _auto_resolve_courses_conflict(root)
        stages_map.pop(COURSES_REL_PATH, None)

    if COURSE_INTEL_REL_PATH in stages_map:
        _auto_resolve_course_intel_conflict(root)
        stages_map.pop(COURSE_INTEL_REL_PATH, None)

    if TIMETABLE_REL_PATH in stages_map:
        _auto_resolve_timetable_conflict(root)
        stages_map.pop(TIMETABLE_REL_PATH, None)

    manifest_delete_edits: list[dict[str, Any]] = []
    if MANIFEST_REL_PATH in stages_map:
        manifest_delete_edits = _auto_resolve_manifest_conflict(root)
        stages_map.pop(MANIFEST_REL_PATH, None)

    auto_merged_pdfs: list[str] = []
    conflicts: list[SyncConflict] = []
    backup_dir = root / LOCAL_BACKUPS_REL_DIR

    for rel_path in sorted(stages_map.keys()):
        stages = stages_map[rel_path]
        if 2 not in stages or 3 not in stages:
            try:
                _preserve_surviving_delete_edit_file(root, rel_path, stages)
            except FileLockedError:
                _abort_merge_safely(root)
                raise
            conflicts.append(_build_conflict_descriptor(root, rel_path, stages))
            continue

        if rel_path.lower().endswith(".pdf"):
            try:
                base_bytes, local_bytes, remote_bytes = _read_conflict_pdf_blobs(
                    root, rel_path, stages
                )
                pdf_result = analyze_pdf_merge(base_bytes, local_bytes, remote_bytes)
            except Exception:
                pdf_result = None

            if pdf_result is not None and not pdf_result.base_diverged and not pdf_result.conflicts:
                target = ensure_within_root(root, Path(rel_path))
                try:
                    apply_pdf_merge(local_bytes, remote_bytes, pdf_result, {}, target, backup_dir)
                except FileLockedError:
                    _abort_merge_safely(root)
                    raise
                _run_git(root, ["add", "--", rel_path])
                auto_merged_pdfs.append(rel_path)
                continue

        conflicts.append(_build_conflict_descriptor(root, rel_path, stages))

    conflict_paths = {c.path for c in conflicts}
    pending_manifest_conflicts: list[dict[str, Any]] = []
    for item in manifest_delete_edits:
        c_path = str(item.get("path") or "")
        if c_path and c_path not in conflict_paths:
            conflicts.append(
                SyncConflict(
                    path=c_path,
                    kind="delete_edit",
                    message=str(item.get("message") or f"File '{c_path}' has a delete vs edit conflict."),
                )
            )
            conflict_paths.add(c_path)
            pending_manifest_conflicts.append(item)

    _write_pending_delete_edit_conflicts(root, pending_manifest_conflicts)

    if conflicts:
        return SyncResult(
            committed=committed,
            pushed=False,
            offline=False,
            auto_merged_pdfs=auto_merged_pdfs,
            conflicts=conflicts,
            oversized_warnings=oversized_warnings,
            message=f"Sync paused with {len(conflicts)} conflict(s) to resolve.",
        )

    merge_msg = (
        f"{device_name}: merged remote updates ({len(auto_merged_pdfs)} PDF(s) auto-merged)"
        if auto_merged_pdfs
        else f"{device_name}: merged remote updates"
    )
    _run_git(root, ["commit", "-m", merge_msg])
    pushed, push_err = _push_branch(root, branch, set_upstream=True)
    if pushed:
        offline, message = False, "Synced and pushed merged updates."
    else:
        offline, message = _format_push_failure(push_err, "Merged locally; push pending (offline)")
    return SyncResult(
        committed=True,
        pushed=pushed,
        offline=offline,
        auto_merged_pdfs=auto_merged_pdfs,
        conflicts=[],
        oversized_warnings=oversized_warnings,
        message=message,
    )


def get_active_conflicts(library_root: Path) -> list[SyncConflict]:
    """Return active unresolved merge conflicts from the repository index."""
    root = Path(library_root).resolve()
    if not _has_merge_head(root):
        return []
    stages_map = _list_unmerged_stages(root)
    conflicts = [
        _build_conflict_descriptor(root, rel_path, stages_map[rel_path])
        for rel_path in sorted(stages_map.keys())
    ]
    seen_paths = {c.path for c in conflicts}
    for item in _read_pending_delete_edit_conflicts(root):
        c_path = str(item.get("path") or "")
        if c_path and c_path not in seen_paths:
            conflicts.append(
                SyncConflict(
                    path=c_path,
                    kind="delete_edit",
                    message=str(item.get("message") or f"File '{c_path}' has a delete vs edit conflict."),
                )
            )
            seen_paths.add(c_path)
    return conflicts


def sync_library(
    library_root: Path,
    device_name: str,
    branch: str = "main",
    max_file_size_bytes: int | None = None,
    preserve_missing_keys: set[str] | None = None,
) -> SyncResult:
    """Reconcile workspace, commit allowed changes under size guard, fetch, merge, and push."""
    clean_branch = _validate_branch_name(branch)
    root = Path(library_root).resolve()
    size_limit = MAX_FILE_SIZE_BYTES if max_file_size_bytes is None else max_file_size_bytes

    if _has_merge_head(root):
        active = get_active_conflicts(root)
        if active:
            return SyncResult(
                committed=False,
                pushed=False,
                offline=False,
                conflicts=active,
                message=f"Resolve {len(active)} pending sync conflict(s) before syncing again.",
            )
        return complete_merge_and_push(root, device_name, branch=clean_branch)

    if not _has_head(root) and _has_remote(root, "origin"):
        initial_pull = _try_initial_unborn_pull(root, clean_branch)
        if initial_pull is not None:
            return initial_pull

    _reconcile_manifest_if_present(root, preserve_missing_keys=preserve_missing_keys)
    oversized_warnings = _scan_and_stage_allowed_files(root, size_limit)

    staged_count = _staged_change_count(root)
    committed = False
    if staged_count > 0:
        _run_git(root, ["commit", "-m", f"{device_name}: updated {staged_count} file(s)"])
        committed = True

    if not _has_remote(root, "origin"):
        return SyncResult(
            committed=committed,
            pushed=False,
            offline=False,
            oversized_warnings=oversized_warnings,
            message="Committed locally (no remote configured)." if committed else "Nothing to sync.",
        )

    fetch_proc = _run_git(root, ["fetch", "origin"], check=False)
    if fetch_proc.returncode != 0:
        detail = _redact_git_text((fetch_proc.stderr or fetch_proc.stdout).strip())
        return SyncResult(
            committed=committed,
            pushed=False,
            offline=True,
            oversized_warnings=oversized_warnings,
            message=f"Offline or remote unreachable ({detail}). Local state preserved.",
        )

    remote_ref = f"refs/remotes/origin/{clean_branch}"
    if not _remote_branch_exists(root, clean_branch):
        if not _has_head(root):
            return SyncResult(
                committed=False,
                pushed=False,
                offline=False,
                oversized_warnings=oversized_warnings,
                message="Nothing to sync yet.",
            )
        pushed, push_err = _push_branch(root, clean_branch, set_upstream=True)
        if pushed:
            offline, message = False, "Synced and pushed initial branch."
        else:
            offline, message = _format_push_failure(push_err, "Push failed (offline)")
        return SyncResult(
            committed=committed,
            pushed=pushed,
            offline=offline,
            oversized_warnings=oversized_warnings,
            message=message,
        )

    merge_args = ["merge", "--no-edit"]
    common_base = _run_git(root, ["merge-base", "HEAD", remote_ref], check=False)
    if common_base.returncode != 0:
        merge_args.append("--allow-unrelated-histories")
    merge_args.append(remote_ref)

    merge_proc = _run_git(root, merge_args, check=False)
    if merge_proc.returncode != 0:
        detail = _redact_git_text((merge_proc.stderr or merge_proc.stdout).strip())
        if _is_git_lock_error(detail):
            locked = _extract_locked_path_from_stderr(root, detail) or root
            _abort_merge_safely(root)
            raise FileLockedError(locked)
        unmerged = _list_unmerged_stages(root)
        if not unmerged:
            raise GitSyncError(f"git merge failed: {detail}")
        return _orchestrate_merge_conflicts(
            root, device_name, clean_branch, committed, oversized_warnings
        )

    ahead = _ahead_commit_count(root, clean_branch)
    pushed = False
    offline = False
    if ahead > 0:
        pushed, push_err = _push_branch(root, clean_branch, set_upstream=True)
        if not pushed:
            offline, message = _format_push_failure(push_err, "Merged locally; push pending (offline)")
            return SyncResult(
                committed=committed,
                pushed=False,
                offline=offline,
                oversized_warnings=oversized_warnings,
                message=message,
            )

    return SyncResult(
        committed=committed,
        pushed=pushed,
        offline=offline,
        oversized_warnings=oversized_warnings,
        message="Library synced cleanly.",
    )


def _update_manifest_for_delete_edit_resolution(
    library_root: Path,
    rel_posix: str,
    keep_file: bool,
) -> bool:
    root = Path(library_root).resolve()
    manifest_file = root / MANIFEST_REL_PATH
    if not manifest_file.exists():
        return False

    entries = load_manifest(root)
    ts = _utc_now_iso()
    changed = False
    for entry in entries.values():
        entry_rel = PurePosixPath(entry.relative_path.replace("\\", "/")).as_posix()
        if entry_rel != rel_posix:
            continue
        if keep_file and entry.deleted:
            entry.deleted = False
            entry.deleted_at = None
            entry.updated_at = ts
            changed = True
        elif not keep_file and not entry.deleted:
            entry.deleted = True
            entry.deleted_at = ts
            entry.updated_at = ts
            changed = True

    if changed:
        save_manifest(root, entries)
        _run_git(root, ["add", "--", MANIFEST_REL_PATH])
    return changed


def _choose_remote_sibling_path(target: Path) -> Path:
    candidate = target.with_name(f"{target.stem} (Remote){target.suffix}")
    counter = 2
    while candidate.exists():
        candidate = target.with_name(f"{target.stem} (Remote {counter}){target.suffix}")
        counter += 1
    return candidate


def _preview_output_path(library_root: Path, rel_posix: str, suffix_tag: str) -> Path:
    root = Path(library_root).resolve()
    src = Path(rel_posix)
    path_hash = hashlib.sha256(rel_posix.encode("utf-8")).hexdigest()[:8]
    filename = f"{suffix_tag}_{path_hash}_{src.name}"
    return ensure_within_root(root, Path(LOCAL_PREVIEWS_REL_DIR) / filename)


def preview_conflict_pdf(
    library_root: Path,
    conflict_path: str,
    pdf_resolutions: dict[str, str] | None = None,
) -> Path:
    """Render a temporary merged preview PDF for an active PDF conflict without altering the repo."""
    root = Path(library_root).resolve()
    rel_posix = _to_rel_posix(root, conflict_path)
    if not _has_merge_head(root):
        raise GitSyncError("No merge in progress")

    stages_map = _list_unmerged_stages(root)
    stages = stages_map.get(rel_posix)
    if not stages or 2 not in stages or 3 not in stages:
        raise ValueError(f"Path does not have both local and remote PDF stages: {rel_posix}")

    base_bytes, local_bytes, remote_bytes = _read_conflict_pdf_blobs(root, rel_posix, stages)
    pdf_result = analyze_pdf_merge(base_bytes, local_bytes, remote_bytes)
    preview_path = _preview_output_path(root, rel_posix, "merge_preview")
    apply_pdf_merge(
        local_bytes,
        remote_bytes,
        pdf_result,
        pdf_resolutions or {},
        preview_path,
        root / LOCAL_BACKUPS_REL_DIR,
    )
    return preview_path


def resolve_sync_conflict(
    library_root: Path,
    conflict_path: str,
    choice: str,
    pdf_resolutions: dict[str, str] | None = None,
) -> None:
    """Resolve one unmerged file using `local`, `remote`, `both`, or `merge` and stage the result."""
    if choice not in _VALID_CONFLICT_CHOICES:
        raise ValueError(f"Invalid conflict resolution choice: {choice!r}")

    root = Path(library_root).resolve()
    rel_posix = _to_rel_posix(root, conflict_path)
    if not _has_merge_head(root):
        raise GitSyncError("No merge in progress")

    stages_map = _list_unmerged_stages(root)
    stages = stages_map.get(rel_posix)
    target = ensure_within_root(root, Path(rel_posix))

    if not stages:
        pending_items = _read_pending_delete_edit_conflicts(root)
        matched_idx = next(
            (idx for idx, item in enumerate(pending_items) if str(item.get("path") or "") == rel_posix),
            None,
        )
        if matched_idx is None:
            raise ValueError(f"Path is not an active conflict: {rel_posix}")
        if choice == "merge":
            raise ValueError(f"Annotation merge is only valid for two-sided PDF conflicts: {rel_posix}")
        item = pending_items.pop(matched_idx)
        deleted_by = str(item.get("deleted_by") or "")
        confirm_delete = (choice == "local" and deleted_by == "local") or (
            choice == "remote" and deleted_by == "remote"
        )
        if confirm_delete:
            if target.exists():
                try:
                    target.unlink()
                except PermissionError as exc:
                    raise FileLockedError(target) from exc
            _run_git(root, ["rm", "-f", "--ignore-unmatch", "--", rel_posix])
            _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=False)
        else:
            if target.exists():
                _run_git(root, ["add", "--", rel_posix])
            _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=True)
        _write_pending_delete_edit_conflicts(root, pending_items)
        return

    has_local = 2 in stages
    has_remote = 3 in stages

    if choice == "merge":
        if not rel_posix.lower().endswith(".pdf") or not (has_local and has_remote):
            raise ValueError(f"Annotation merge is only valid for two-sided PDF conflicts: {rel_posix}")
        base_bytes, local_bytes, remote_bytes = _read_conflict_pdf_blobs(root, rel_posix, stages)
        pdf_result = analyze_pdf_merge(base_bytes, local_bytes, remote_bytes)
        if pdf_result.base_diverged:
            raise ValueError(
                f"Cannot annotation-merge '{rel_posix}' because base PDF content diverged; choose 'local', 'remote', or 'both'."
            )
        apply_pdf_merge(
            local_bytes,
            remote_bytes,
            pdf_result,
            pdf_resolutions or {},
            target,
            root / LOCAL_BACKUPS_REL_DIR,
        )
        _run_git(root, ["add", "--", rel_posix])
        return

    if choice in ("local", "remote"):
        stage_num = 2 if choice == "local" else 3
        has_side = has_local if choice == "local" else has_remote
        if has_side:
            chosen_bytes = _read_git_blob(root, f":{stage_num}:{rel_posix}")
            assert chosen_bytes is not None
            atomic_write_bytes(target, chosen_bytes)
            _run_git(root, ["add", "--", rel_posix])
            _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=True)
        else:
            if target.exists():
                try:
                    target.unlink()
                except PermissionError as exc:
                    raise FileLockedError(target) from exc
            _run_git(root, ["rm", "-f", "--ignore-unmatch", "--", rel_posix])
            _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=False)
        return

    # choice == "both"
    if has_local and has_remote:
        local_bytes = _read_git_blob(root, f":2:{rel_posix}")
        remote_bytes = _read_git_blob(root, f":3:{rel_posix}")
        assert local_bytes is not None and remote_bytes is not None
        remote_copy = _choose_remote_sibling_path(target)
        remote_copy_rel = remote_copy.relative_to(root).as_posix()
        atomic_write_bytes(target, local_bytes)
        atomic_write_bytes(remote_copy, remote_bytes)
        _run_git(root, ["add", "--", rel_posix, remote_copy_rel])
    elif not has_local and not has_remote:
        if target.exists():
            try:
                target.unlink()
            except PermissionError as exc:
                raise FileLockedError(target) from exc
        _run_git(root, ["rm", "-f", "--ignore-unmatch", "--", rel_posix])
        _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=False)
    else:
        surviving_spec = f":2:{rel_posix}" if has_local else f":3:{rel_posix}"
        surviving_bytes = _read_git_blob(root, surviving_spec)
        if surviving_bytes is not None:
            atomic_write_bytes(target, surviving_bytes)
            _run_git(root, ["add", "--", rel_posix])
            _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=True)


def complete_merge_and_push(
    library_root: Path,
    device_name: str,
    branch: str = "main",
) -> SyncResult:
    """Commit a resolved merge and push changes to `origin/<branch>`."""
    clean_branch = _validate_branch_name(branch)
    root = Path(library_root).resolve()

    active = get_active_conflicts(root)
    if active:
        return SyncResult(
            committed=False,
            pushed=False,
            offline=False,
            conflicts=active,
            message=f"{len(active)} conflict(s) remain unresolved.",
        )

    committed = False
    if _has_merge_head(root):
        _run_git(root, ["commit", "-m", f"{device_name}: resolved sync conflicts"])
        committed = True
    _write_pending_delete_edit_conflicts(root, [])

    if not _has_remote(root, "origin"):
        return SyncResult(
            committed=committed,
            pushed=False,
            offline=False,
            message="Merge committed locally (no remote configured)." if committed else "Nothing to push.",
        )

    pushed, push_err = _push_branch(root, clean_branch, set_upstream=True)
    if pushed:
        offline, message = False, "Conflict resolution committed and pushed."
    else:
        offline, message = _format_push_failure(push_err, "Committed locally; push pending (offline)")
    return SyncResult(
        committed=committed,
        pushed=pushed,
        offline=offline,
        conflicts=[],
        message=message,
    )


def get_history(library_root: Path, limit: int = 30) -> list[HistoryCommit]:
    """Return up to `limit` recent commits with changed relative file paths."""
    root = Path(library_root).resolve()
    if limit <= 0 or not _has_head(root):
        return []

    proc = _run_git(
        root,
        [
            "log",
            "-n",
            str(limit),
            "-m",
            "--name-only",
            "-z",
            "--format=%x1e%H%x1f%aI%x1f%s%x1f",
        ],
    )

    by_sha: dict[str, HistoryCommit] = {}
    for record in proc.stdout.split("\x1e"):
        if not record:
            continue
        sha, timestamp, tail = record.split("\x1f", 2)
        message, files_raw = tail.rsplit("\x1f", 1)
        cleaned_files = [
            item
            for item in files_raw.lstrip("\x00\r\n").split("\x00")
            if item
        ]

        existing = by_sha.get(sha)
        if existing is None:
            by_sha[sha] = HistoryCommit(
                sha=sha,
                timestamp=timestamp,
                message=message,
                files=list(dict.fromkeys(cleaned_files)),
            )
        else:
            merged_files = list(dict.fromkeys([*existing.files, *cleaned_files]))
            existing.files = merged_files

    return list(by_sha.values())


def _read_commit_file_blob(
    library_root: Path,
    commit_sha: str,
    relative_path: str,
) -> tuple[str, str, bytes]:
    root = Path(library_root).resolve()
    clean_sha = _validate_commit_ref(commit_sha)
    rel_posix = _to_rel_posix(root, relative_path)

    resolved_proc = _run_git(root, ["rev-parse", "--verify", f"{clean_sha}^{{commit}}"], check=False)
    if resolved_proc.returncode != 0:
        raise GitSyncError(f"Unknown commit reference: {commit_sha!r}")
    full_sha = resolved_proc.stdout.strip()

    blob = _read_git_blob(root, f"{full_sha}:{rel_posix}")
    if blob is None:
        raise FileNotFoundError(f"File '{rel_posix}' does not exist at commit {full_sha[:7]}")
    return full_sha, rel_posix, blob


def extract_version_to_temp(
    library_root: Path,
    commit_sha: str,
    relative_path: str,
) -> Path:
    """Extract a historical version of `relative_path` into `.wble-organizer/local/previews/`."""
    root = Path(library_root).resolve()
    full_sha, rel_posix, blob = _read_commit_file_blob(root, commit_sha, relative_path)
    temp_path = _preview_output_path(root, rel_posix, full_sha[:10])
    atomic_write_bytes(temp_path, blob)
    return temp_path


def update_index_for_case_rename(library_root: Path, old_folder: str, new_folder: str) -> None:
    """Update Git index path casing after a Windows NTFS case-only folder rename."""
    root = Path(library_root).resolve()
    if not (root / ".git").exists() or _has_merge_head(root):
        return
    tracked = _list_nul_paths(root, ["ls-files", "-z", "--", old_folder])
    if not tracked:
        return
    old_prefix = f"{old_folder}/"
    new_paths: list[str] = []
    for rel in tracked:
        if rel.lower().startswith(old_prefix.lower()):
            new_paths.append(f"{new_folder}/{rel[len(old_prefix):]}")
        elif rel.lower() == old_folder.lower():
            new_paths.append(new_folder)
    for idx in range(0, len(tracked), _STAGE_BATCH_SIZE):
        _run_git(root, ["rm", "--cached", "-q", "--ignore-unmatch", "--", *tracked[idx : idx + _STAGE_BATCH_SIZE]])
    if new_paths:
        _stage_paths_in_batches(root, new_paths)


def restore_file_version(
    library_root: Path,
    commit_sha: str,
    relative_path: str,
    device_name: str,
) -> str:
    """Restore a file's bytes from `commit_sha` via atomic write and create a new commit."""
    root = Path(library_root).resolve()
    if _has_merge_head(root):
        raise GitSyncError("Finish or resolve the active merge before restoring a file version.")

    full_sha, rel_posix, blob = _read_commit_file_blob(root, commit_sha, relative_path)

    target = ensure_within_root(root, Path(rel_posix))
    atomic_write_bytes(target, blob)
    _run_git(root, ["add", "--", rel_posix])
    manifest_updated = _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=True)

    commit_paths = [rel_posix]
    if manifest_updated:
        commit_paths.append(MANIFEST_REL_PATH)
    staged_for_restore = _list_nul_paths(
        root,
        ["diff", "--cached", "--name-only", "-z", "--", *commit_paths],
    )
    if staged_for_restore:
        _run_git(
            root,
            [
                "commit",
                "-m",
                f"{device_name}: restored {rel_posix} from {full_sha[:7]}",
                "--",
                *staged_for_restore,
            ],
        )

    return _run_git(root, ["rev-parse", "HEAD"]).stdout.strip()
