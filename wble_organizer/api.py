"""pywebview js_api bridge and configuration manager for WBLE Organizer."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
from typing import Any, Callable, Iterator

import httpx
import webview

from wble_organizer.classifier import MAX_COURSE_FOLDER_LEN, clean_course_folder_name, is_academic_course
from wble_organizer.git_sync import (
    LOCAL_BACKUPS_REL_DIR,
    _validate_branch_name,
    complete_merge_and_push,
    extract_version_to_temp,
    get_active_conflicts,
    get_history as git_get_history,
    init_library_repo,
    preview_conflict_pdf,
    resolve_sync_conflict,
    restore_file_version,
    sync_library,
    update_index_for_case_rename,
)
from wble_organizer.manifest import (
    list_library_files,
    load_courses,
    load_manifest,
    move_library_file,
    reconcile_workspace,
    restore_deleted_entry,
    save_courses,
    save_manifest,
)
from wble_organizer.models import (
    CATEGORIES,
    PAST_YEAR_CATEGORY,
    Course,
    FileLockedError,
    ManifestEntry,
    SessionExpiredError,
)
from wble_organizer.past_paper import (
    PAST_PAPER_LEVELS,
    download_past_papers as pyp_download_past_papers,
    extract_course_codes,
    normalize_course_code,
    resolve_past_paper_course_folder,
    search_past_papers as pyp_search_past_papers,
)
from wble_organizer.paths import (
    atomic_write_bytes,
    ensure_study_path_within_root,
    ensure_within_root,
    is_symlink_or_junction,
    sanitize_filename,
)
from wble_organizer.pdf_merger import migrate_pdf_annotations
from wble_organizer.portal_timetable import (
    build_timetable_ics_events,
    download_exam_auth_slip as portal_download_exam_auth_slip,
    fetch_portal_timetables,
    load_timetable,
    save_timetable,
)
from wble_organizer.study_tools import (
    EXPORTS_REL_DIR,
    build_deadlines_ics_events,
    export_course_revision_summary,
    generate_ics_content,
    load_course_intel,
    save_course_intel,
    search_pdf_library,
)
from wble_organizer.wble_extractor import WBLE_HOST, _fetch_with_redirect_guard, extract_course
from wble_organizer.wble_login import (
    WBLE_HOME_URL,
    build_authenticated_client,
    build_portal_client,
    check_portal_session_alive,
    check_session_alive,
    clear_cached_session,
    load_cached_session,
    open_child_combined_login_window,
    open_child_portal_login_window,
    open_child_wble_login_window,
    open_wble_login_window,
    save_cached_session,
)
from wble_organizer.wble_parser import is_logged_in_html, parse_enrolled_courses

LOCAL_CONFIG_REL_PATH = ".wble-organizer/local/config.json"
LOCAL_SYNC_STATE_REL_PATH = ".wble-organizer/local/sync_state.json"

_EDGE_CANDIDATE_PATHS: tuple[str, ...] = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
_UPDATED_SUFFIX_RE = re.compile(
    r"(?:\s*\(wble updated \d{4}-\d{2}-\d{2}\)|\s*[-–]\s*updated|\s+updated)\s*$",
    re.IGNORECASE,
)
_SAFE_STARTFILE_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".html",
        ".htm",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".txt",
        ".md",
        ".url",
        ".docx",
        ".pptx",
        ".xlsx",
        ".zip",
    }
)


def default_app_data_dir() -> Path:
    """Return the per-user Windows AppData directory for WBLE Organizer settings."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return base / "WBLEOrganizer"


def default_settings_path() -> Path:
    """Return the default path to `%LOCALAPPDATA%/WBLEOrganizer/settings.json`."""
    return default_app_data_dir() / "settings.json"


def default_webview_profile_dir() -> Path:
    """Return the persistent Edge WebView2 profile directory outside the study library."""
    return default_app_data_dir() / "webview_profile"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_device_name() -> str:
    return (os.environ.get("COMPUTERNAME") or socket.gethostname() or "Windows PC").strip() or "Windows PC"


def _normalize_rel_posix(rel_path: str) -> str:
    return rel_path.replace("\\", "/").strip("/")


def _run_git_readonly(library_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GCM_INTERACTIVE", "never")
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=library_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        env=env,
    )


def _find_edge_executable() -> str | None:
    which_edge = shutil.which("msedge")
    if which_edge:
        return which_edge
    for candidate in _EDGE_CANDIDATE_PATHS:
        if Path(candidate).is_file():
            return candidate
    return None


def _default_subprocess_opener(cmd: list[str]) -> None:
    if cmd and cmd[0] == "msedge":
        if len(cmd) < 2:
            raise ValueError("Missing target file path for Microsoft Edge.")
        abs_path = Path(cmd[1]).resolve()
        edge_exe = _find_edge_executable()
        if edge_exe:
            subprocess.Popen([edge_exe, "--", abs_path.as_uri()], shell=False)
            return
        if abs_path.suffix.lower() in _SAFE_STARTFILE_EXTENSIONS and hasattr(os, "startfile"):
            os.startfile(str(abs_path))  # type: ignore[attr-defined]
            return
        raise RuntimeError("Microsoft Edge not found")
    subprocess.Popen(cmd, shell=False)


@dataclass
class LocalConfig:
    library_root: str
    device_name: str
    remote_url: str
    branch: str = "main"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LocalConfig:
        return cls(
            library_root=str(data["library_root"]),
            device_name=str(data["device_name"]),
            remote_url=str(data.get("remote_url") or ""),
            branch=str(data.get("branch") or "main"),
        )


class OrganizerApi:
    """Thread-safe js_api bridge exposed to the pywebview desktop UI."""

    def __init__(
        self,
        settings_path: Path | None = None,
        client_factory: Callable[[dict[str, str], str], httpx.Client] | None = None,
        login_provider: Callable[[Callable[[dict[str, str], str], None]], bool] | None = None,
        opener: Callable[[list[str]], Any] | None = None,
        wble_client: httpx.Client | None = None,
        webview_profile_dir: Path | None = None,
        portal_client_factory: Callable[[dict[str, str], str], httpx.Client] | None = None,
        portal_login_provider: Callable[[Callable[[dict[str, str], str], None]], bool] | None = None,
        portal_client: httpx.Client | None = None,
        session_cache_path: Path | None = None,
        combined_login_provider: Callable[
            [bool, bool, Callable[[dict[str, str], str], None], Callable[[dict[str, str], str], None]],
            dict[str, bool],
        ]
        | None = None,
    ) -> None:
        self._settings_path = Path(settings_path) if settings_path is not None else default_settings_path()
        self._session_cache_path = (
            Path(session_cache_path)
            if session_cache_path is not None
            else (self._settings_path.parent / "session_cache.bin")
        )
        self._webview_profile_dir = (
            Path(webview_profile_dir)
            if webview_profile_dir is not None
            else (self._settings_path.parent / "webview_profile")
        )
        self._client_factory = client_factory or build_authenticated_client
        self._login_provider = login_provider
        self._portal_client_factory = portal_client_factory or build_portal_client
        self._portal_login_provider = portal_login_provider
        self._combined_login_provider = combined_login_provider
        self._opener = opener or _default_subprocess_opener
        self._client: httpx.Client | None = wble_client
        self._owns_client = False
        self._portal_client: httpx.Client | None = portal_client
        self._owns_portal_client = False
        self._window: Any = None
        self._progress_lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._extract_running = False
        self._extract_progress: list[str] = []

    @contextmanager
    def _exclusive_operation(self, busy_message: str | None = None) -> Iterator[None]:
        with self._progress_lock:
            if self._extract_running:
                raise RuntimeError(busy_message or "A WBLE extraction is currently running. Please wait.")
        if not self._op_lock.acquire(blocking=False):
            raise RuntimeError(busy_message or "Another library operation is currently running. Please wait.")
        try:
            yield
        finally:
            self._op_lock.release()

    def _attach_window(self, window: Any) -> None:
        self._window = window

    def _append_progress(self, message: str) -> None:
        with self._progress_lock:
            self._extract_progress.append(message)
            if len(self._extract_progress) > 200:
                self._extract_progress = self._extract_progress[-200:]

    def _load_local_config(self) -> tuple[Path, LocalConfig] | None:
        if not self._settings_path.is_file():
            return None
        try:
            settings_data = json.loads(self._settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        raw_root = str(settings_data.get("library_root") or "").strip()
        if not raw_root:
            return None
        root = Path(raw_root).resolve()
        config_path = root / LOCAL_CONFIG_REL_PATH
        if not config_path.is_file():
            return None
        try:
            cfg = LocalConfig.from_dict(json.loads(config_path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return None
        return root, cfg

    def _require_config(self) -> tuple[Path, LocalConfig]:
        loaded = self._load_local_config()
        if loaded is None:
            raise RuntimeError("Study library is not configured yet.")
        return loaded

    def _read_sync_state(self, root: Path) -> dict[str, Any]:
        state_path = root / LOCAL_SYNC_STATE_REL_PATH
        if not state_path.is_file():
            return {"last_wble_sync_at": None, "pending_restores": []}
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"last_wble_sync_at": None, "pending_restores": []}
            return {
                "last_wble_sync_at": str(data["last_wble_sync_at"]) if data.get("last_wble_sync_at") else None,
                "pending_restores": [str(k) for k in data.get("pending_restores", []) if k],
            }
        except (OSError, json.JSONDecodeError):
            return {"last_wble_sync_at": None, "pending_restores": []}

    def _write_sync_state(
        self,
        root: Path,
        *,
        last_wble_sync_at: str | None = None,
        pending_restores: list[str] | None = None,
    ) -> None:
        current = self._read_sync_state(root)
        if last_wble_sync_at is not None:
            current["last_wble_sync_at"] = last_wble_sync_at
        if pending_restores is not None:
            current["pending_restores"] = list(dict.fromkeys(pending_restores))
        state_path = root / LOCAL_SYNC_STATE_REL_PATH
        encoded = (json.dumps(current, indent=2) + "\n").encode("utf-8")
        atomic_write_bytes(state_path, encoded)

    def _read_last_wble_sync_at(self, root: Path) -> str | None:
        return self._read_sync_state(root)["last_wble_sync_at"]

    def _write_last_wble_sync_at(self, root: Path, timestamp: str) -> None:
        self._write_sync_state(root, last_wble_sync_at=timestamp)

    def _reconcile_preserving_restores(
        self,
        root: Path,
        entries: dict[str, ManifestEntry],
    ) -> tuple[dict[str, ManifestEntry], list[str], list[str], bool]:
        state = self._read_sync_state(root)
        pending = list(state["pending_restores"])
        pending_set = set(pending)

        updated, moved_keys, deleted_keys = reconcile_workspace(
            root,
            entries,
            preserve_missing_keys=pending_set or None,
        )
        if pending_set:
            remaining_pending: list[str] = []
            for key in pending:
                entry = updated.get(key)
                if entry is not None and not entry.deleted:
                    local_path = ensure_within_root(root, Path(entry.relative_path))
                    if not local_path.exists():
                        remaining_pending.append(key)
            if remaining_pending != pending:
                self._write_sync_state(root, pending_restores=remaining_pending)

        changed = updated != entries or bool(moved_keys) or bool(deleted_keys)
        return updated, moved_keys, deleted_keys, changed

    def _validate_study_file_path(self, root: Path, relative_path: str) -> Path:
        raw = str(relative_path or "").strip()
        if not raw or raw == ".":
            raise ValueError(f"Invalid relative file path: {relative_path!r}")
        return ensure_study_path_within_root(root, raw)

    def _open_abs_in_edge(self, abs_path: Path) -> None:
        self._opener(["msedge", str(abs_path)])

    def _open_abs_in_explorer(self, abs_path: Path) -> None:
        if abs_path.is_file():
            self._opener(["explorer", f"/select,{abs_path}"])
        else:
            self._opener(["explorer", str(abs_path)])

    def _compute_sync_status(self, root: Path, cfg: LocalConfig) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        git_dir = root / ".git"
        if not git_dir.exists():
            return (
                {
                    "has_remote": bool(cfg.remote_url),
                    "has_commits": False,
                    "local_changes": 0,
                    "ahead": 0,
                    "behind": 0,
                    "conflicts_count": 0,
                    "merge_in_progress": False,
                    "last_wble_sync_at": self._read_last_wble_sync_at(root),
                    "session_active": self._client is not None,
                },
                [],
            )

        has_remote = _run_git_readonly(root, ["remote", "get-url", "origin"]).returncode == 0
        has_commits = _run_git_readonly(root, ["rev-parse", "--verify", "HEAD"]).returncode == 0

        status_proc = _run_git_readonly(root, ["status", "--porcelain", "-z", "-uall"])
        local_changes = 0
        if status_proc.returncode == 0 and status_proc.stdout:
            tokens = status_proc.stdout.split("\0")
            idx = 0
            while idx < len(tokens):
                tok = tokens[idx]
                if not tok:
                    idx += 1
                    continue
                xy = tok[:2]
                rel = tok[3:].replace("\\", "/")
                if rel != ".wble-organizer/local" and not rel.startswith(".wble-organizer/local/"):
                    local_changes += 1
                idx += 2 if (xy[0] in ("R", "C") or xy[1] in ("R", "C")) else 1

        ahead = 0
        behind = 0
        if has_commits:
            clean_branch = _validate_branch_name(cfg.branch)
            remote_ref = f"refs/remotes/origin/{clean_branch}"
            if _run_git_readonly(root, ["rev-parse", "--verify", remote_ref]).returncode == 0:
                lr = _run_git_readonly(root, ["rev-list", "--left-right", "--count", f"HEAD...{remote_ref}"])
                if lr.returncode == 0:
                    parts = lr.stdout.strip().split()
                    if len(parts) == 2:
                        ahead = int(parts[0])
                        behind = int(parts[1])
            else:
                cnt = _run_git_readonly(root, ["rev-list", "--count", "HEAD"])
                if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
                    ahead = int(cnt.stdout.strip())

        conflicts = get_active_conflicts(root)
        merge_in_progress = (root / ".git" / "MERGE_HEAD").exists()
        return (
            {
                "has_remote": has_remote,
                "has_commits": has_commits,
                "local_changes": local_changes,
                "ahead": ahead,
                "behind": behind,
                "conflicts_count": len(conflicts),
                "merge_in_progress": merge_in_progress,
                "last_wble_sync_at": self._read_last_wble_sync_at(root),
                "session_active": self._client is not None,
            },
            [c.to_dict() for c in conflicts],
        )

    def _run_interactive_login(self) -> tuple[dict[str, str], str] | None:
        auth_holder: dict[str, Any] = {}

        def _on_auth(cookies: dict[str, str], user_agent: str) -> None:
            auth_holder["cookies"] = cookies
            auth_holder["user_agent"] = user_agent

        if self._login_provider is not None:
            ok = bool(self._login_provider(_on_auth))
        elif self._window is not None:
            ok = open_child_wble_login_window(
                on_authenticated=_on_auth,
                profile_dir=self._webview_profile_dir,
            )
        else:
            open_wble_login_window(
                profile_dir=self._webview_profile_dir,
                on_authenticated=_on_auth,
            )
            ok = "cookies" in auth_holder

        if not ok or "cookies" not in auth_holder:
            return None
        return dict(auth_holder["cookies"]), str(auth_holder.get("user_agent") or "")

    def _reset_wble_client(self, *, clear_cache: bool = True) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
        self._client = None
        self._owns_client = False
        if clear_cache:
            clear_cached_session(self._session_cache_path, "wble")

    def _try_restore_wble_client(self) -> bool:
        if self._client is not None:
            if check_session_alive(self._client):
                return True
            self._reset_wble_client(clear_cache=True)

        cached = load_cached_session(self._session_cache_path, "wble")
        if cached is None:
            return False
        cookies, user_agent = cached
        candidate = self._client_factory(cookies, user_agent)
        if check_session_alive(candidate):
            self._client = candidate
            self._owns_client = True
            return True
        candidate.close()
        clear_cached_session(self._session_cache_path, "wble")
        return False

    def _ensure_wble_client(self) -> httpx.Client | None:
        if self._try_restore_wble_client():
            return self._client

        auth = self._run_interactive_login()
        if auth is None:
            return None
        cookies, user_agent = auth
        self._client = self._client_factory(cookies, user_agent)
        self._owns_client = True
        save_cached_session(self._session_cache_path, "wble", cookies, user_agent)
        return self._client

    def _run_portal_interactive_login(self) -> tuple[dict[str, str], str] | None:
        auth_holder: dict[str, Any] = {}

        def _on_auth(cookies: dict[str, str], user_agent: str) -> None:
            auth_holder["cookies"] = cookies
            auth_holder["user_agent"] = user_agent

        if self._portal_login_provider is not None:
            ok = bool(self._portal_login_provider(_on_auth))
        elif self._window is not None:
            ok = open_child_portal_login_window(
                on_authenticated=_on_auth,
                profile_dir=self._webview_profile_dir,
            )
        else:
            raise RuntimeError("Portal 2FA login requires the desktop window.")

        if not ok or "cookies" not in auth_holder:
            return None
        return dict(auth_holder["cookies"]), str(auth_holder.get("user_agent") or "")

    def _try_restore_portal_client(self) -> bool:
        if self._portal_client is not None:
            if check_portal_session_alive(self._portal_client):
                return True
            self._reset_portal_client(clear_cache=True)

        cached = load_cached_session(self._session_cache_path, "portal")
        if cached is None:
            return False
        cookies, user_agent = cached
        candidate = self._portal_client_factory(cookies, user_agent)
        if check_portal_session_alive(candidate):
            self._portal_client = candidate
            self._owns_portal_client = True
            return True
        candidate.close()
        clear_cached_session(self._session_cache_path, "portal")
        return False

    def _ensure_portal_client(self) -> httpx.Client | None:
        if self._try_restore_portal_client():
            return self._portal_client

        auth = self._run_portal_interactive_login()
        if auth is None:
            return None
        cookies, user_agent = auth
        self._portal_client = self._portal_client_factory(cookies, user_agent)
        self._owns_portal_client = True
        save_cached_session(self._session_cache_path, "portal", cookies, user_agent)
        return self._portal_client

    def _reset_portal_client(self, *, clear_cache: bool = True) -> None:
        if self._owns_portal_client and self._portal_client is not None:
            self._portal_client.close()
        self._portal_client = None
        self._owns_portal_client = False
        if clear_cache:
            clear_cached_session(self._session_cache_path, "portal")

    def restore_cached_sessions(self) -> dict[str, Any]:
        """Silently verify and restore any still-live DPAPI-cached WBLE and Portal sessions on relaunch."""
        try:
            wble_ok = self._try_restore_wble_client()
        except Exception:
            wble_ok = False
        try:
            portal_ok = self._try_restore_portal_client()
        except Exception:
            portal_ok = False
        return {"wble_connected": bool(wble_ok), "portal_connected": bool(portal_ok)}

    def connect_utar_accounts(self) -> dict[str, Any]:
        """Sign into WBLE and UTAR Portal sequentially in ONE WebView2 window (skipping live sessions)."""
        with self._exclusive_operation():
            need_wble = not self._try_restore_wble_client()
            need_portal = not self._try_restore_portal_client()
            if not need_wble and not need_portal:
                return {
                    "ok": True,
                    "already_connected": True,
                    "cancelled": False,
                    "wble_connected": True,
                    "portal_connected": True,
                    "message": "Both WBLE and UTAR Portal are already connected.",
                }

            wble_holder: dict[str, Any] = {}
            portal_holder: dict[str, Any] = {}

            def _on_wble(cookies: dict[str, str], ua: str) -> None:
                wble_holder["cookies"] = dict(cookies)
                wble_holder["user_agent"] = str(ua or "")

            def _on_portal(cookies: dict[str, str], ua: str) -> None:
                portal_holder["cookies"] = dict(cookies)
                portal_holder["user_agent"] = str(ua or "")

            if self._combined_login_provider is not None:
                login_res = self._combined_login_provider(need_wble, need_portal, _on_wble, _on_portal)
                wble_done = bool(login_res.get("wble")) or not need_wble
                portal_done = bool(login_res.get("portal")) or not need_portal
            elif self._window is not None:
                login_res = open_child_combined_login_window(
                    need_wble=need_wble,
                    need_portal=need_portal,
                    on_wble_authenticated=_on_wble,
                    on_portal_authenticated=_on_portal,
                    profile_dir=self._webview_profile_dir,
                )
                wble_done = bool(login_res.get("wble"))
                portal_done = bool(login_res.get("portal"))
            else:
                wble_done = not need_wble
                portal_done = not need_portal
                if need_wble:
                    auth_w = self._run_interactive_login()
                    if auth_w is not None:
                        _on_wble(*auth_w)
                        wble_done = True
                if need_portal:
                    auth_p = self._run_portal_interactive_login()
                    if auth_p is not None:
                        _on_portal(*auth_p)
                        portal_done = True

            if need_wble and "cookies" in wble_holder:
                c_w, ua_w = wble_holder["cookies"], wble_holder["user_agent"]
                self._client = self._client_factory(c_w, ua_w)
                self._owns_client = True
                save_cached_session(self._session_cache_path, "wble", c_w, ua_w)
                wble_done = True
            if need_portal and "cookies" in portal_holder:
                c_p, ua_p = portal_holder["cookies"], portal_holder["user_agent"]
                self._portal_client = self._portal_client_factory(c_p, ua_p)
                self._owns_portal_client = True
                save_cached_session(self._session_cache_path, "portal", c_p, ua_p)
                portal_done = True

            wble_connected = bool(self._client is not None and wble_done)
            portal_connected = bool(self._portal_client is not None and portal_done)
            if wble_connected and portal_connected:
                msg = "Both WBLE and UTAR Portal are connected."
            elif wble_connected:
                msg = "WBLE connected (UTAR Portal sign-in was skipped)."
            elif portal_connected:
                msg = "UTAR Portal connected (WBLE sign-in was skipped)."
            else:
                msg = "UTAR sign-in was cancelled."

            return {
                "ok": wble_connected or portal_connected,
                "already_connected": False,
                "cancelled": not (wble_connected or portal_connected),
                "wble_connected": wble_connected,
                "portal_connected": portal_connected,
                "message": msg,
            }

    def _allocate_course_folder(self, raw_title: str, course_id: str, used_lower: set[str]) -> str:
        base = clean_course_folder_name(raw_title) or f"Course {course_id}"
        if base.lower() not in used_lower:
            used_lower.add(base.lower())
            return base
        suffix = f" ({course_id})"
        max_base_len = max(1, MAX_COURSE_FOLDER_LEN - len(suffix))
        trimmed_base = sanitize_filename(base, max_len=max_base_len)
        candidate = sanitize_filename(f"{trimmed_base}{suffix}", max_len=MAX_COURSE_FOLDER_LEN)
        counter = 2
        while candidate.lower() in used_lower:
            suffix_n = f" ({course_id} {counter})"
            max_base_n = max(1, MAX_COURSE_FOLDER_LEN - len(suffix_n))
            trimmed_n = sanitize_filename(base, max_len=max_base_n)
            candidate = sanitize_filename(f"{trimmed_n}{suffix_n}", max_len=MAX_COURSE_FOLDER_LEN)
            counter += 1
        used_lower.add(candidate.lower())
        return candidate

    def get_state(self) -> dict[str, Any]:
        """Return current configuration, courses, sync status, and active conflicts."""
        loaded = self._load_local_config()
        all_categories = [*CATEGORIES, PAST_YEAR_CATEGORY]
        if loaded is None:
            return {
                "configured": False,
                "config": None,
                "default_device_name": _default_device_name(),
                "courses": [],
                "suggested_course_codes": [],
                "sync_status": {
                    "has_remote": False,
                    "has_commits": False,
                    "local_changes": 0,
                    "ahead": 0,
                    "behind": 0,
                    "conflicts_count": 0,
                    "merge_in_progress": False,
                    "last_wble_sync_at": None,
                    "session_active": self._client is not None,
                    "portal_session_active": self._portal_client is not None,
                },
                "active_conflicts_count": 0,
                "conflicts": [],
                "categories": all_categories,
                "past_year_category": PAST_YEAR_CATEGORY,
                "past_year_levels": [{"code": k, "label": v} for k, v in PAST_PAPER_LEVELS.items()],
            }

        root, cfg = loaded
        courses = load_courses(root)
        sync_status, conflicts = self._compute_sync_status(root, cfg)
        sync_status["portal_session_active"] = self._portal_client is not None
        suggested_codes: dict[str, None] = {}
        for c in courses:
            if c.enabled:
                for code in extract_course_codes(c.raw_title):
                    suggested_codes[code] = None
        return {
            "configured": True,
            "config": cfg.to_dict(),
            "default_device_name": _default_device_name(),
            "courses": [c.to_dict() for c in courses],
            "suggested_course_codes": list(suggested_codes.keys()),
            "sync_status": sync_status,
            "active_conflicts_count": len(conflicts),
            "conflicts": conflicts,
            "categories": all_categories,
            "past_year_category": PAST_YEAR_CATEGORY,
            "past_year_levels": [{"code": k, "label": v} for k, v in PAST_PAPER_LEVELS.items()],
        }

    def pick_library_folder(self) -> dict[str, Any]:
        """Open a native Windows folder picker dialog when running inside pywebview."""
        if self._window is None:
            return {"selected": False, "path": ""}
        result = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if not result:
            return {"selected": False, "path": ""}
        return {"selected": True, "path": str(result[0])}

    def get_extract_progress(self) -> dict[str, Any]:
        """Return live WBLE extraction progress messages for UI polling."""
        with self._progress_lock:
            return {
                "running": self._extract_running,
                "messages": list(self._extract_progress),
            }

    def configure_library(
        self,
        library_root: str,
        device_name: str,
        remote_url: str,
        branch: str = "main",
    ) -> dict[str, Any]:
        """Validate and persist local library configuration and initialize its Git repository."""
        with self._exclusive_operation():
            raw_root = str(library_root or "").strip()
            if not raw_root:
                raise ValueError("Library folder path is required.")
            root = Path(raw_root).expanduser().resolve()

            clean_device = str(device_name or "").strip()
            if not clean_device:
                raise ValueError("Device name is required.")

            clean_remote = str(remote_url or "").strip()
            clean_branch = str(branch or "main").strip() or "main"

            init_library_repo(root, remote_url=clean_remote or None, branch=clean_branch)

            cfg = LocalConfig(
                library_root=str(root),
                device_name=clean_device,
                remote_url=clean_remote,
                branch=clean_branch,
            )
            config_encoded = (json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            atomic_write_bytes(root / LOCAL_CONFIG_REL_PATH, config_encoded)

            settings_encoded = (json.dumps({"library_root": str(root)}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            atomic_write_bytes(self._settings_path, settings_encoded)
            return self.get_state()

    def set_course_enabled(self, course_id: str, enabled: bool) -> list[dict[str, Any]]:
        """Enable or disable a WBLE course for incremental extraction."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            courses = load_courses(root)
            target_id = str(course_id)
            found = False
            for course in courses:
                if course.course_id == target_id:
                    course.enabled = bool(enabled)
                    found = True
                    break
            if not found:
                raise ValueError(f"Unknown course ID: {course_id!r}")
            save_courses(root, courses)
            return [c.to_dict() for c in courses]

    def set_course_preferred_code(self, course_id: str, preferred_code: str) -> list[dict[str, Any]]:
        """Pin or clear the preferred cohort course code for a combined WBLE course."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            raw_code = str(preferred_code or "").strip()
            clean_code = normalize_course_code(raw_code) if raw_code else ""
            courses = load_courses(root)
            target_id = str(course_id)
            found = False
            for course in courses:
                if course.course_id == target_id:
                    course.preferred_code = clean_code
                    found = True
                    break
            if not found:
                raise KeyError(f"Unknown course ID: {course_id!r}")
            save_courses(root, courses)
            return [c.to_dict() for c in courses]

    def rename_course_folder(self, course_id: str, folder_name: str) -> list[dict[str, Any]]:
        """Rename a course's local folder cleanly and update manifest entries if files exist."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            raw_name = str(folder_name or "").strip()
            if not raw_name:
                raise ValueError("Course folder name cannot be empty.")
            if raw_name.lower() in {".git", ".wble-organizer", ".gitignore"}:
                raise ValueError(f"Reserved folder name: {raw_name!r}")

            clean_name = sanitize_filename(raw_name, max_len=MAX_COURSE_FOLDER_LEN)
            if clean_name.lower() in {".git", ".wble-organizer", ".gitignore"}:
                raise ValueError(f"Reserved folder name: {clean_name!r}")

            courses = load_courses(root)
            target_id = str(course_id)
            target_course: Course | None = None
            for course in courses:
                if course.course_id == target_id:
                    target_course = course
                    break
            if target_course is None:
                raise ValueError(f"Unknown course ID: {course_id!r}")

            for other in courses:
                if other.course_id != target_id and other.folder_name.lower() == clean_name.lower():
                    raise ValueError(f"Another course already uses folder '{clean_name}'.")

            old_name = target_course.folder_name
            old_dir = ensure_study_path_within_root(root, old_name)
            new_dir = ensure_study_path_within_root(root, clean_name)
            exact_new_dir = root / clean_name

            if old_name != clean_name:
                is_case_only = old_name.lower() == clean_name.lower()
                if old_dir.exists():
                    if is_case_only:
                        tmp_base = f"._renaming_{target_id}_{os.getpid()}"
                        counter = 0
                        while (root / (tmp_base if counter == 0 else f"{tmp_base}_{counter}")).exists():
                            counter += 1
                        tmp_dir = root / (tmp_base if counter == 0 else f"{tmp_base}_{counter}")
                        try:
                            old_dir.rename(tmp_dir)
                        except PermissionError as exc:
                            raise FileLockedError(old_dir) from exc
                        try:
                            tmp_dir.rename(exact_new_dir)
                        except PermissionError as exc:
                            try:
                                tmp_dir.rename(old_dir)
                            except OSError:
                                pass
                            raise FileLockedError(old_dir) from exc
                        update_index_for_case_rename(root, old_name, clean_name)
                    else:
                        if new_dir.exists():
                            raise FileExistsError(f"Destination folder already exists: {clean_name}")
                        try:
                            old_dir.rename(exact_new_dir)
                        except PermissionError as exc:
                            raise FileLockedError(old_dir) from exc

                entries = load_manifest(root)
                old_prefix = f"{old_name}/"
                ts = _utc_now_iso()
                manifest_changed = False
                for entry in entries.values():
                    norm_rel = _normalize_rel_posix(entry.relative_path)
                    if entry.course_id == target_id or norm_rel.startswith(old_prefix):
                        if norm_rel.startswith(old_prefix) or (
                            is_case_only and norm_rel.lower().startswith(old_prefix.lower())
                        ):
                            suffix = norm_rel[len(old_prefix) :]
                            entry.relative_path = f"{clean_name}/{suffix}"
                            entry.updated_at = ts
                            manifest_changed = True
                if manifest_changed:
                    save_manifest(root, entries)

                target_course.folder_name = clean_name
                save_courses(root, courses)

            return [c.to_dict() for c in courses]

    def start_wble_sync(self) -> dict[str, Any]:
        """Authenticate with WBLE if needed, refresh course list, and extract enabled courses."""
        root, _ = self._require_config()
        if not self._op_lock.acquire(blocking=False):
            raise RuntimeError("Another library operation or WBLE extraction is already running.")
        try:
            with self._progress_lock:
                if self._extract_running:
                    raise RuntimeError("A WBLE extraction is already running.")
                self._extract_running = True
                self._extract_progress = ["Checking WBLE session..."]

            client = self._ensure_wble_client()
            if client is None:
                self._append_progress("WBLE login cancelled.")
                return {
                    "ok": False,
                    "cancelled": True,
                    "message": "WBLE login was cancelled before authentication completed.",
                }

            self._append_progress("Discovering enrolled WBLE courses...")
            try:
                home_fetch = _fetch_with_redirect_guard(client, WBLE_HOME_URL)
            except SessionExpiredError:
                self._reset_wble_client(clear_cache=True)
                raise
            if home_fetch.external_url is not None or home_fetch.response is None:
                self._reset_wble_client(clear_cache=True)
                raise SessionExpiredError("WBLE session expired before loading course list.")
            home_resp = home_fetch.response
            if not is_logged_in_html(home_resp.text):
                self._reset_wble_client(clear_cache=True)
                raise SessionExpiredError("WBLE session expired before loading course list.")

            discovered = parse_enrolled_courses(home_resp.text, base_url=f"https://{WBLE_HOST}")
            existing_courses = load_courses(root)
            existing_by_id = {c.course_id: c for c in existing_courses}

            used_folders: set[str] = {c.folder_name.lower() for c in existing_courses if c.folder_name}
            merged_courses: list[Course] = []
            discovered_ids: set[str] = set()
            for cid, raw_title in discovered:
                discovered_ids.add(cid)
                prior = existing_by_id.get(cid)
                if prior is not None:
                    merged_courses.append(
                        Course(
                            course_id=cid,
                            raw_title=raw_title,
                            folder_name=prior.folder_name,
                            enabled=prior.enabled,
                            preferred_code=prior.preferred_code,
                        )
                    )
                else:
                    folder = self._allocate_course_folder(raw_title, cid, used_folders)
                    merged_courses.append(
                        Course(
                            course_id=cid,
                            raw_title=raw_title,
                            folder_name=folder,
                            enabled=is_academic_course(raw_title),
                        )
                    )

            for prior in existing_courses:
                if prior.course_id not in discovered_ids:
                    merged_courses.append(prior)

            save_courses(root, merged_courses)

            self._append_progress("Reconciling local workspace...")
            entries = load_manifest(root)
            entries, moved_keys, deleted_keys, changed = self._reconcile_preserving_restores(root, entries)
            if changed:
                save_manifest(root, entries)

            intel_map = load_course_intel(root)
            summaries = []
            try:
                for course in merged_courses:
                    if not course.enabled or course.course_id not in discovered_ids:
                        continue
                    summary = extract_course(
                        client,
                        course,
                        root,
                        entries,
                        on_progress=self._append_progress,
                        out_intel=intel_map,
                    )
                    save_manifest(root, entries)
                    summaries.append(summary)
            except SessionExpiredError:
                self._reset_wble_client(clear_cache=True)
                raise
            finally:
                save_manifest(root, entries)
                save_course_intel(root, intel_map)

            sync_ts = _utc_now_iso()
            state = self._read_sync_state(root)
            remaining_pending = [
                key
                for key in state["pending_restores"]
                if key in entries
                and not entries[key].deleted
                and not ensure_within_root(root, Path(entries[key].relative_path)).exists()
            ]
            self._write_sync_state(root, last_wble_sync_at=sync_ts, pending_restores=remaining_pending)
            self._append_progress("WBLE extraction complete.")

            all_new_files = [p for s in summaries for p in s.new_files]
            all_warnings = [w for s in summaries for w in s.warnings]
            return {
                "ok": True,
                "cancelled": False,
                "courses": [c.to_dict() for c in merged_courses],
                "summaries": [s.to_dict() for s in summaries],
                "downloaded": sum(s.downloaded for s in summaries),
                "skipped": sum(s.skipped for s in summaries),
                "updated_replaced": sum(s.updated_replaced for s in summaries),
                "updated_conflicts": sum(s.updated_conflicts for s in summaries),
                "new_files": all_new_files,
                "warnings": all_warnings,
                "reconciled_moves": len(moved_keys),
                "reconciled_deletes": len(deleted_keys),
                "last_wble_sync_at": sync_ts,
                "progress": self.get_extract_progress()["messages"],
            }
        finally:
            with self._progress_lock:
                self._extract_running = False
            self._op_lock.release()

    def list_files(
        self,
        course_folder: str | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        """List active study files on disk plus deleted/ignored WBLE manifest items."""
        root, _ = self._require_config()
        entries = load_manifest(root)
        with self._progress_lock:
            extracting = self._extract_running
        if not extracting and not (root / ".git" / "MERGE_HEAD").exists():
            updated, _, _, changed = self._reconcile_preserving_restores(root, entries)
            if changed:
                entries = updated
                save_manifest(root, entries)

        courses = load_courses(root)
        course_id_to_folder = {c.course_id: c.folder_name for c in courses}

        all_files = list_library_files(root, entries)
        course_folders = sorted({f.course_folder for f in all_files if f.course_folder} | {c.folder_name for c in courses if c.folder_name})
        extra_categories = sorted({f.category for f in all_files if f.category and f.category not in CATEGORIES})
        categories = [*CATEGORIES, *extra_categories]

        cf_filter = str(course_folder or "").strip()
        cat_filter = str(category or "").strip()

        filtered = [
            f
            for f in all_files
            if (not cf_filter or f.course_folder == cf_filter)
            and (not cat_filter or f.category == cat_filter)
        ]
        filtered.sort(
            key=lambda f: (
                0 if (f.confidence == "low" or f.updated_badge) else 1,
                f.course_folder.lower(),
                f.category.lower(),
                f.relative_path.lower(),
            )
        )

        ignored_items: list[dict[str, Any]] = []
        for entry in entries.values():
            if not entry.deleted:
                continue
            rel_norm = _normalize_rel_posix(entry.relative_path)
            entry_folder = course_id_to_folder.get(entry.course_id) or (
                rel_norm.split("/", 1)[0] if "/" in rel_norm else ""
            )
            if cf_filter and entry_folder != cf_filter:
                continue
            ignored_items.append(
                {
                    "manifest_key": entry.key,
                    "module_id": entry.module_id,
                    "sub_path": entry.sub_path,
                    "course_id": entry.course_id,
                    "course_folder": entry_folder,
                    "title": entry.title,
                    "category": entry.category,
                    "relative_path": rel_norm,
                    "deleted_at": entry.deleted_at,
                    "source_url": entry.source_url,
                }
            )
        ignored_items.sort(key=lambda item: (item["deleted_at"] or "", item["title"]), reverse=True)

        return {
            "files": [f.to_dict() for f in filtered],
            "ignored_items": ignored_items,
            "course_folders": course_folders,
            "categories": categories,
        }

    def move_file(
        self,
        relative_path: str,
        new_category: str,
        subfolder: str = "",
    ) -> dict[str, Any]:
        """Move a study file into another category/subfolder and mark sticky user_moved if tracked."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            self._validate_study_file_path(root, relative_path)
            entries = load_manifest(root)
            new_rel = move_library_file(root, relative_path, new_category, entries, subfolder=subfolder)
            return {
                "ok": True,
                "old_path": _normalize_rel_posix(relative_path),
                "new_path": new_rel,
            }

    def delete_file(self, relative_path: str) -> dict[str, Any]:
        """Delete a file from disk and mark a sticky deleted tombstone if WBLE-tracked."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            raw = str(relative_path or "").strip()
            target = self._validate_study_file_path(root, raw)
            raw_path = Path(raw)
            if not raw_path.is_absolute() and not raw_path.drive and not raw_path.root:
                cur = root
                for seg in raw_path.parts:
                    if seg in {"", "."}:
                        continue
                    cur = cur / seg
                    if is_symlink_or_junction(cur):
                        raise ValueError(f"Refusing to delete symlink or junction: {relative_path!r}")
            elif is_symlink_or_junction(raw_path):
                raise ValueError(f"Refusing to delete symlink or junction: {relative_path!r}")

            if not target.exists() or not target.is_file():
                raise FileNotFoundError(f"File not found: {relative_path}")

            rel_posix = target.relative_to(root).as_posix()
            try:
                target.unlink()
            except PermissionError as exc:
                raise FileLockedError(target) from exc

            entries = load_manifest(root)
            ts = _utc_now_iso()
            matched_key: str | None = None
            for key, entry in entries.items():
                if not entry.deleted and _normalize_rel_posix(entry.relative_path) == rel_posix:
                    entry.deleted = True
                    entry.deleted_at = ts
                    entry.updated_at = ts
                    entry.updated_badge = False
                    matched_key = key
            if matched_key is not None:
                save_manifest(root, entries)

            return {
                "ok": True,
                "relative_path": rel_posix,
                "wble_tracked": matched_key is not None,
                "manifest_key": matched_key,
            }

    def restore_ignored_item(self, manifest_key: str) -> dict[str, Any]:
        """Clear a sticky deleted tombstone so the item can be re-downloaded on next WBLE sync."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            entries = load_manifest(root)
            if manifest_key not in entries:
                raise ValueError(f"Unknown manifest key: {manifest_key!r}")
            entry = restore_deleted_entry(entries, manifest_key)
            save_manifest(root, entries)
            state = self._read_sync_state(root)
            self._write_sync_state(root, pending_restores=[*state["pending_restores"], manifest_key])
            return {
                "ok": True,
                "manifest_key": manifest_key,
                "entry": entry.to_dict(),
                "message": f"Restored '{entry.title}'. Click Sync from WBLE to re-download it.",
            }

    def open_in_edge(self, relative_path: str, page: int | None = None) -> dict[str, Any]:
        """Open a validated study file inside Microsoft Edge (optionally jumping to `#page=N` for PDFs)."""
        root, _ = self._require_config()
        target = self._validate_study_file_path(root, relative_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {relative_path}")
        if page is not None and target.suffix.lower() == ".pdf":
            page_num = int(page)
            if page_num >= 1:
                self._opener(["msedge", f"{target.as_uri()}#page={page_num}"])
                return {"ok": True, "path": str(target), "page": page_num}
        self._open_abs_in_edge(target)
        return {"ok": True, "path": str(target)}

    def open_folder(self, relative_path: str = "") -> dict[str, Any]:
        """Open Windows Explorer at the library folder or selecting the given file."""
        root, _ = self._require_config()
        raw = str(relative_path or "").strip()
        if not raw or raw == ".":
            self._open_abs_in_explorer(root)
            return {"ok": True, "path": str(root)}
        target = ensure_study_path_within_root(root, raw)
        if not target.exists():
            raise FileNotFoundError(f"Path not found: {relative_path}")
        self._open_abs_in_explorer(target)
        return {"ok": True, "path": str(target)}

    def sync_now(self) -> dict[str, Any]:
        """Commit local study changes under the 95 MB guard and sync with the Git remote."""
        with self._exclusive_operation():
            root, cfg = self._require_config()
            if not (root / ".git").exists():
                init_library_repo(root, remote_url=cfg.remote_url or None, branch=cfg.branch)
            try:
                result = sync_library(root, device_name=cfg.device_name, branch=cfg.branch)
            except FileLockedError as exc:
                return {
                    "committed": False,
                    "pushed": False,
                    "offline": False,
                    "auto_merged_pdfs": [],
                    "conflicts": [c.to_dict() for c in get_active_conflicts(root)],
                    "oversized_warnings": [],
                    "locked_file": str(exc.path),
                    "message": f"File is open or locked (close it in Edge and retry): {exc.path}",
                }
            data = result.to_dict()
            data["locked_file"] = None
            return data

    def get_history(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return recent Git sync/extract commits with changed relative file paths."""
        root, _ = self._require_config()
        if not (root / ".git").exists():
            return []
        return [commit.to_dict() for commit in git_get_history(root, limit=limit)]

    def preview_history_file(self, commit_sha: str, relative_path: str) -> dict[str, Any]:
        """Extract a historical file version into `.wble-organizer/local/previews/` and open it in Edge."""
        root, _ = self._require_config()
        self._validate_study_file_path(root, relative_path)
        try:
            preview_path = extract_version_to_temp(root, commit_sha, relative_path)
        except FileLockedError as exc:
            return {
                "ok": False,
                "locked_file": str(exc.path),
                "message": f"Preview file is currently open in Edge: {exc.path}",
            }
        self._open_abs_in_edge(preview_path)
        return {
            "ok": True,
            "preview_path": str(preview_path),
            "relative_path": _normalize_rel_posix(relative_path),
            "commit_sha": commit_sha,
        }

    def restore_history_file(self, commit_sha: str, relative_path: str) -> dict[str, Any]:
        """Restore a historical file version cleanly as a new Git commit."""
        with self._exclusive_operation():
            root, cfg = self._require_config()
            self._validate_study_file_path(root, relative_path)
            try:
                new_sha = restore_file_version(
                    root,
                    commit_sha,
                    relative_path,
                    device_name=cfg.device_name,
                )
            except FileLockedError as exc:
                return {
                    "ok": False,
                    "locked_file": str(exc.path),
                    "message": f"Cannot restore while file is open in Edge: {exc.path}",
                }
            return {
                "ok": True,
                "commit_sha": new_sha,
                "relative_path": _normalize_rel_posix(relative_path),
            }

    def preview_merged_pdf(
        self,
        conflict_path: str,
        resolutions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Generate a temporary merged PDF preview for an active conflict and open it in Edge."""
        root, _ = self._require_config()
        self._validate_study_file_path(root, conflict_path)
        try:
            preview_path = preview_conflict_pdf(root, conflict_path, pdf_resolutions=resolutions or {})
        except FileLockedError as exc:
            return {
                "ok": False,
                "locked_file": str(exc.path),
                "message": f"Preview PDF is currently open in Edge: {exc.path}",
            }
        self._open_abs_in_edge(preview_path)
        return {
            "ok": True,
            "preview_path": str(preview_path),
            "conflict_path": _normalize_rel_posix(conflict_path),
        }

    def resolve_conflict(
        self,
        conflict_path: str,
        choice: str,
        resolutions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve one active conflict using `local`, `remote`, `both`, or `merge`."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            self._validate_study_file_path(root, conflict_path)
            try:
                resolve_sync_conflict(root, conflict_path, choice, pdf_resolutions=resolutions)
            except FileLockedError as exc:
                return {
                    "ok": False,
                    "locked_file": str(exc.path),
                    "message": f"Cannot apply resolution while file is open in Edge: {exc.path}",
                }
            remaining = get_active_conflicts(root)
            return {
                "ok": True,
                "conflict_path": _normalize_rel_posix(conflict_path),
                "remaining_conflicts": [c.to_dict() for c in remaining],
                "remaining_count": len(remaining),
            }

    def complete_merge(self) -> dict[str, Any]:
        """Commit resolved merge conflicts and push to the configured remote branch."""
        with self._exclusive_operation():
            root, cfg = self._require_config()
            result = complete_merge_and_push(root, device_name=cfg.device_name, branch=cfg.branch)
            data = result.to_dict()
            data["locked_file"] = None
            return data

    def search_past_papers(self, course_code: str, level: str = "") -> dict[str, Any]:
        """Sign into UTAR Student Intranet (+ 2FA) if needed and search past year papers."""
        code = normalize_course_code(course_code)
        with self._exclusive_operation():
            root, _ = self._require_config()
            client = self._ensure_portal_client()
            if client is None:
                return {
                    "ok": False,
                    "cancelled": True,
                    "message": "UTAR Student Intranet sign-in was cancelled.",
                }
            try:
                papers = pyp_search_past_papers(client, code, level=level)
            except SessionExpiredError:
                self._reset_portal_client()
                raise

            entries = load_manifest(root)
            courses = load_courses(root)
            first_title = next((p.course_title for p in papers if p.course_title), "")
            _, course_folder = resolve_past_paper_course_folder(code, first_title, courses)

            items: list[dict[str, Any]] = []
            for paper in papers:
                key = ManifestEntry.make_key(f"pyp:{paper.file_id}")
                existing = entries.get(key)
                ignored = bool(existing and existing.deleted)
                downloaded = False
                if existing and not existing.deleted:
                    try:
                        downloaded = ensure_study_path_within_root(root, existing.relative_path).exists()
                    except ValueError:
                        downloaded = False
                row = paper.to_dict()
                row["manifest_key"] = key
                row["already_downloaded"] = downloaded
                row["ignored"] = ignored
                items.append(row)

            return {
                "ok": True,
                "cancelled": False,
                "course_code": code,
                "course_title": first_title,
                "target_folder": f"{course_folder}/{PAST_YEAR_CATEGORY}",
                "papers": items,
            }

    def download_past_papers(
        self,
        course_code: str,
        level: str = "",
        file_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Download selected (or all) past year papers for `course_code` into `<Course>/Past Year Papers/`."""
        code = normalize_course_code(course_code)
        root, _ = self._require_config()
        if not self._op_lock.acquire(blocking=False):
            raise RuntimeError("Another library operation or extraction is already running.")
        try:
            with self._progress_lock:
                if self._extract_running:
                    raise RuntimeError("An extraction is already running.")
                self._extract_running = True
                self._extract_progress = [f"Checking UTAR Student Intranet session for {code}..."]

            client = self._ensure_portal_client()
            if client is None:
                self._append_progress("UTAR Student Intranet sign-in cancelled.")
                return {
                    "ok": False,
                    "cancelled": True,
                    "message": "UTAR Student Intranet sign-in was cancelled.",
                }

            entries = load_manifest(root)
            entries, _, _, changed = self._reconcile_preserving_restores(root, entries)
            if changed:
                save_manifest(root, entries)
            courses = load_courses(root)
            selected = {str(fid).strip() for fid in file_ids if str(fid).strip()} if file_ids is not None else None

            try:
                summary = pyp_download_past_papers(
                    client,
                    code,
                    root,
                    entries,
                    courses,
                    level=level,
                    selected_file_ids=selected,
                    on_progress=self._append_progress,
                )
            except SessionExpiredError:
                self._reset_portal_client()
                raise
            finally:
                save_manifest(root, entries)

            target_folder = ""
            if summary.new_files:
                parts = summary.new_files[0].split("/")
                target_folder = "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
            else:
                _, folder = resolve_past_paper_course_folder(code, "", courses)
                target_folder = f"{folder}/{PAST_YEAR_CATEGORY}"

            return {
                "ok": True,
                "cancelled": False,
                "course_code": code,
                "target_folder": target_folder,
                "downloaded": summary.downloaded,
                "skipped": summary.skipped,
                "new_files": summary.new_files,
                "warnings": summary.warnings,
                "progress": list(self._extract_progress),
            }
        finally:
            with self._progress_lock:
                self._extract_running = False
            self._op_lock.release()

    def find_updated_pdf_pairs(self, course_folder: str = "") -> list[dict[str, Any]]:
        """Suggest `(original_pdf -> updated_pdf)` pairs within the same folder for highlight migration."""
        root, _ = self._require_config()
        course_filter = str(course_folder or "").strip()
        pdfs = [lf for lf in list_library_files(root, {}) if lf.filename.lower().endswith(".pdf")]
        if course_filter:
            pdfs = [lf for lf in pdfs if lf.course_folder == course_filter]

        by_dir: dict[str, dict[str, Any]] = {}
        for lf in pdfs:
            parent = str(Path(lf.relative_path).parent).replace("\\", "/")
            stem_key = Path(lf.filename).stem.strip().lower()
            by_dir.setdefault(parent, {})[stem_key] = lf

        pairs: list[dict[str, Any]] = []
        for lf in pdfs:
            stem = Path(lf.filename).stem
            stripped = _UPDATED_SUFFIX_RE.sub("", stem).strip()
            if not stripped or stripped.lower() == stem.lower():
                continue
            parent = str(Path(lf.relative_path).parent).replace("\\", "/")
            base_lf = by_dir.get(parent, {}).get(stripped.lower())
            if base_lf is not None and base_lf.relative_path != lf.relative_path:
                pairs.append(
                    {
                        "source_path": base_lf.relative_path,
                        "target_path": lf.relative_path,
                        "source_name": base_lf.filename,
                        "target_name": lf.filename,
                        "course_folder": lf.course_folder,
                    }
                )
        pairs.sort(key=lambda p: (p["course_folder"].lower(), p["source_name"].lower()))
        return pairs

    def migrate_highlights(
        self,
        source_rel_path: str,
        target_rel_path: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Copy PDF highlights and notes from `source_rel_path` onto matching pages of `target_rel_path`."""
        def _run() -> dict[str, Any]:
            root, _ = self._require_config()
            src = self._validate_study_file_path(root, source_rel_path)
            dst = self._validate_study_file_path(root, target_rel_path)
            if not src.is_file():
                raise FileNotFoundError(f"Source PDF not found: {source_rel_path}")
            if not dst.is_file():
                raise FileNotFoundError(f"Target PDF not found: {target_rel_path}")
            if src.suffix.lower() != ".pdf" or dst.suffix.lower() != ".pdf":
                raise ValueError("Both source and target files must be PDFs.")
            if src.resolve() == dst.resolve():
                raise ValueError("Source and target PDFs must be different files.")
            try:
                return migrate_pdf_annotations(
                    src,
                    dst,
                    root / LOCAL_BACKUPS_REL_DIR,
                    dry_run=bool(dry_run),
                )
            except FileLockedError as exc:
                return {
                    "ok": False,
                    "locked_file": str(exc.path),
                    "message": f"Target PDF is open or locked (close it in Edge and retry): {exc.path}",
                }

        if dry_run:
            return _run()
        with self._exclusive_operation():
            return _run()

    def get_study_hub(self) -> dict[str, Any]:
        """Return course notices/MS Teams intel, pulled UTAR timetables, updated PDF pairs, and courses."""
        root, _ = self._require_config()
        courses = load_courses(root)
        return {
            "course_intel": load_course_intel(root),
            "timetable": load_timetable(root),
            "updated_pairs": self.find_updated_pdf_pairs(),
            "courses": [c.to_dict() for c in courses],
        }

    def search_library_content(
        self,
        query: str,
        course_folder: str = "",
        notes_only: bool = False,
    ) -> dict[str, Any]:
        """Search inside PDFs and Edge sticky notes using the local incremental SQLite FTS5 index."""
        root, _ = self._require_config()
        return search_pdf_library(
            root,
            query,
            course_folder=str(course_folder or ""),
            notes_only=bool(notes_only),
        )

    def export_revision_summary(
        self,
        course_folder: str,
        output_format: str = "md",
        open_after: bool = True,
    ) -> dict[str, Any]:
        """Compile all Edge highlights and notes for `course_folder` into a Markdown or printable HTML file."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            result = export_course_revision_summary(root, course_folder, output_format=output_format)
            if open_after:
                abs_out = ensure_study_path_within_root(root, result["relative_path"])
                if result["format"] == "html":
                    self._open_abs_in_edge(abs_out)
                else:
                    self._open_abs_in_explorer(abs_out)
            return result

    def export_deadlines_ics(self, course_id: str = "") -> dict[str, Any]:
        """Export extracted WBLE notices/deadlines to an `.ics` calendar file and reveal it in Explorer."""
        root, _ = self._require_config()
        intel = load_course_intel(root)
        events = build_deadlines_ics_events(intel, course_id=str(course_id or "").strip())
        if not events:
            return {"ok": False, "event_count": 0, "message": "No dated notices or deadlines found to export."}
        cal_label = "UTAR WBLE Deadlines"
        stem = sanitize_filename(f"wble-deadlines-{course_id}" if course_id else "wble-deadlines", max_len=60)
        ics_path = root / EXPORTS_REL_DIR / f"{stem}.ics"
        atomic_write_bytes(ics_path, generate_ics_content(events, cal_name=cal_label).encode("utf-8"))
        self._open_abs_in_explorer(ics_path)
        return {"ok": True, "path": str(ics_path), "event_count": len(events)}

    def fetch_utar_timetable(self) -> dict[str, Any]:
        """Pull class and final exam timetables from UTAR Student Intranet using the portal WebView2 session."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            client = self._ensure_portal_client()
            if client is None:
                return {
                    "ok": False,
                    "cancelled": True,
                    "message": "UTAR Student Intranet sign-in was cancelled.",
                }
            try:
                data = fetch_portal_timetables(client)
            except SessionExpiredError:
                self._reset_portal_client()
                raise
            save_timetable(root, data)
            return {"ok": True, "cancelled": False, "timetable": data}

    def download_exam_auth_slip(self, open_after: bool = True) -> dict[str, Any]:
        """Download the UTAR Exam Authorization Slip into `UTAR Exams/` using the portal WebView2 session."""
        with self._exclusive_operation():
            root, _ = self._require_config()
            client = self._ensure_portal_client()
            if client is None:
                return {
                    "ok": False,
                    "cancelled": True,
                    "message": "UTAR Student Intranet sign-in was cancelled.",
                }
            try:
                res = portal_download_exam_auth_slip(client, root)
            except SessionExpiredError:
                self._reset_portal_client()
                raise
            res["cancelled"] = False
            if res.get("ok") and open_after:
                abs_out = ensure_study_path_within_root(root, res["relative_path"])
                self._open_abs_in_edge(abs_out)
            return res

    def export_timetable_ics(self, kind: str = "all") -> dict[str, Any]:
        """Export saved UTAR class/exam timetable entries to an `.ics` calendar file and reveal it in Explorer."""
        root, _ = self._require_config()
        tt = load_timetable(root)
        events = build_timetable_ics_events(tt, kind=str(kind or "all"))
        if not events:
            return {"ok": False, "event_count": 0, "message": "No timetable entries available to export."}
        mode = (kind or "all").strip().lower()
        stem = sanitize_filename(f"utar-timetable-{mode}", max_len=60)
        ics_path = root / EXPORTS_REL_DIR / f"{stem}.ics"
        atomic_write_bytes(ics_path, generate_ics_content(events, cal_name="UTAR Timetable").encode("utf-8"))
        self._open_abs_in_explorer(ics_path)
        return {"ok": True, "path": str(ics_path), "event_count": len(events)}
