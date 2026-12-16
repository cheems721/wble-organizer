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

from wble_organizer.manifest import MANIFEST_REL_PATH, load_manifest, merge_manifests, save_manifest, reconcile_workspace
from wble_organizer.models import FileLockedError, HistoryCommit, ManifestEntry, PdfMergeResult, SyncConflict, SyncResult
from wble_organizer.paths import atomic_write_bytes, ensure_within_root
from wble_organizer.pdf_merger import analyze_pdf_merge, apply_pdf_merge

MAX_FILE_SIZE_BYTES = 95 * 1024 * 1024

LOCAL_BACKUPS_REL_DIR = ".wble-organizer/local/backups"
LOCAL_PREVIEWS_REL_DIR = ".wble-organizer/local/previews"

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

_LOCKED_UNLINK_RE = re.compile(r"unable to (?:unlink old|create file) '([^']+)'", re.IGNORECASE)
_LOCKED_PATH_QUOTED_RE = re.compile(r"'([^']+)': Permission denied", re.IGNORECASE)


class GitSyncError(RuntimeError):
    """Raised when a Git synchronization operation fails unexpectedly."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GCM_INTERACTIVE", "never")
    return env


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
        detail = (stderr or stdout).strip()
        raise GitSyncError(f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc


def _validate_branch_name(branch: str) -> str:
    cleaned = branch.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or ".." in cleaned
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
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
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
    ):
        raise ValueError(f"Invalid Git commit reference: {commit_sha!r}")
    return cleaned


def _validate_remote_url(remote_url: str) -> str:
    cleaned = remote_url.strip()
    if not cleaned or cleaned.startswith("-") or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Invalid Git remote URL: {remote_url!r}")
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


def _reconcile_manifest_if_present(library_root: Path) -> None:
    root = Path(library_root).resolve()
    manifest_file = root / MANIFEST_REL_PATH
    if not manifest_file.exists():
        return
    manifest = load_manifest(root)
    updated, moved_keys, deleted_keys = reconcile_workspace(root, manifest)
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
            rel = match.group(1)
            try:
                return ensure_within_root(library_root, Path(rel.replace("\\", "/")))
            except ValueError:
                return Path(library_root) / rel
    return None


def _abort_merge_safely(library_root: Path) -> None:
    if _has_merge_head(library_root):
        _run_git(library_root, ["merge", "--abort"], check=False)


def _push_branch(library_root: Path, branch: str, *, set_upstream: bool = False) -> tuple[bool, str]:
    args = ["push"]
    if set_upstream:
        args.append("-u")
    args.extend(["origin", branch])
    proc = _run_git(library_root, args, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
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

    if MANIFEST_REL_PATH in stages_map:
        _auto_resolve_manifest_conflict(root)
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
    return SyncResult(
        committed=True,
        pushed=pushed,
        offline=not pushed,
        auto_merged_pdfs=auto_merged_pdfs,
        conflicts=[],
        oversized_warnings=oversized_warnings,
        message=(
            "Synced and pushed merged updates."
            if pushed
            else f"Merged locally; push pending (offline): {push_err}"
        ),
    )


def get_active_conflicts(library_root: Path) -> list[SyncConflict]:
    """Return active unresolved merge conflicts from the repository index."""
    root = Path(library_root).resolve()
    if not _has_merge_head(root):
        return []
    stages_map = _list_unmerged_stages(root)
    return [
        _build_conflict_descriptor(root, rel_path, stages_map[rel_path])
        for rel_path in sorted(stages_map.keys())
    ]


def sync_library(
    library_root: Path,
    device_name: str,
    branch: str = "main",
    max_file_size_bytes: int | None = None,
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

    _reconcile_manifest_if_present(root)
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
        detail = (fetch_proc.stderr or fetch_proc.stdout).strip()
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
        return SyncResult(
            committed=committed,
            pushed=pushed,
            offline=not pushed,
            oversized_warnings=oversized_warnings,
            message="Synced and pushed initial branch." if pushed else f"Push failed (offline): {push_err}",
        )

    merge_args = ["merge", "--no-edit"]
    common_base = _run_git(root, ["merge-base", "HEAD", remote_ref], check=False)
    if common_base.returncode != 0:
        merge_args.append("--allow-unrelated-histories")
    merge_args.append(remote_ref)

    merge_proc = _run_git(root, merge_args, check=False)
    if merge_proc.returncode != 0:
        unmerged = _list_unmerged_stages(root)
        if not unmerged:
            detail = (merge_proc.stderr or merge_proc.stdout).strip()
            if _is_git_lock_error(detail):
                locked = _extract_locked_path_from_stderr(root, detail) or root
                _abort_merge_safely(root)
                raise FileLockedError(locked)
            raise GitSyncError(f"git merge failed: {detail}")
        return _orchestrate_merge_conflicts(
            root, device_name, clean_branch, committed, oversized_warnings
        )

    ahead = _ahead_commit_count(root, clean_branch)
    pushed = False
    offline = False
    if ahead > 0:
        pushed, push_err = _push_branch(root, clean_branch, set_upstream=True)
        offline = not pushed
        if offline:
            return SyncResult(
                committed=committed,
                pushed=False,
                offline=True,
                oversized_warnings=oversized_warnings,
                message=f"Merged locally; push pending (offline): {push_err}",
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
) -> None:
    root = Path(library_root).resolve()
    manifest_file = root / MANIFEST_REL_PATH
    if not manifest_file.exists():
        return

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
    if not stages:
        raise ValueError(f"Path is not an active conflict: {rel_posix}")

    target = ensure_within_root(root, Path(rel_posix))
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

    if not _has_remote(root, "origin"):
        return SyncResult(
            committed=committed,
            pushed=False,
            offline=False,
            message="Merge committed locally (no remote configured)." if committed else "Nothing to push.",
        )

    pushed, push_err = _push_branch(root, clean_branch, set_upstream=True)
    return SyncResult(
        committed=committed,
        pushed=pushed,
        offline=not pushed,
        conflicts=[],
        message="Conflict resolution committed and pushed." if pushed else f"Committed locally; push pending (offline): {push_err}",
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


def restore_file_version(
    library_root: Path,
    commit_sha: str,
    relative_path: str,
    device_name: str,
) -> str:
    """Restore a file's bytes from `commit_sha` via atomic write and create a new commit."""
    root = Path(library_root).resolve()
    full_sha, rel_posix, blob = _read_commit_file_blob(root, commit_sha, relative_path)

    target = ensure_within_root(root, Path(rel_posix))
    atomic_write_bytes(target, blob)
    _run_git(root, ["add", "--", rel_posix])
    _update_manifest_for_delete_edit_resolution(root, rel_posix, keep_file=True)

    if _staged_change_count(root) > 0:
        _run_git(root, ["commit", "-m", f"{device_name}: restored {rel_posix} from {full_sha[:7]}"])

    return _run_git(root, ["rev-parse", "HEAD"]).stdout.strip()
