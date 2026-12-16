"""End-to-end tests for Git-backed sync, 95 MB size guard, conflict orchestration, and history."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Highlight
from pypdf.generic import ArrayObject, DecodedStreamObject, FloatObject, NameObject, TextStringObject

from wble_organizer import git_sync
from wble_organizer.git_sync import (
    MAX_FILE_SIZE_BYTES,
    GitSyncError,
    _extract_locked_path_from_stderr,
    _run_git,
    _validate_branch_name,
    _validate_remote_url,
    complete_merge_and_push,
    extract_version_to_temp,
    get_active_conflicts,
    get_history,
    init_library_repo,
    preview_conflict_pdf,
    resolve_sync_conflict,
    restore_file_version,
    sync_library,
)
from wble_organizer.manifest import load_courses, load_manifest, save_courses, save_manifest
from wble_organizer.models import Course, FileLockedError, ManifestEntry
from wble_organizer.paths import sha256_file


@pytest.fixture(autouse=True)
def _isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_cfg = tmp_path / ".gitconfig_isolated"
    empty_cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_cfg))


def _init_bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def _git_output(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout


def _build_pdf_bytes(page_texts: list[str], highlights: list[tuple[int, tuple[float, float, float, float], str, str | None]] | None = None) -> bytes:
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=612, height=792)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("utf-8"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    for page_idx, rect, contents, nm in highlights or []:
        _add_highlight(writer, page_idx, rect, contents, nm)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _add_highlight(
    writer: PdfWriter,
    page_idx: int,
    rect: tuple[float, float, float, float],
    contents: str,
    nm: str | None = None,
) -> None:
    x1, y1, x2, y2 = rect
    quads = ArrayObject(
        [
            FloatObject(x1),
            FloatObject(y2),
            FloatObject(x2),
            FloatObject(y2),
            FloatObject(x1),
            FloatObject(y1),
            FloatObject(x2),
            FloatObject(y1),
        ]
    )
    hl = Highlight(rect=rect, quad_points=quads)
    hl[NameObject("/Contents")] = TextStringObject(contents)
    if nm is not None:
        hl[NameObject("/NM")] = TextStringObject(nm)
    writer.add_annotation(page_idx, hl)


def _append_highlight_to_bytes(
    pdf_bytes: bytes,
    page_idx: int,
    rect: tuple[float, float, float, float],
    contents: str,
    nm: str | None = None,
) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes)))
    _add_highlight(writer, page_idx, rect, contents, nm)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _edit_highlight_contents(pdf_bytes: bytes, page_idx: int, annot_idx: int, new_contents: str) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes)))
    annot = writer.pages[page_idx]["/Annots"][annot_idx].get_object()
    annot[NameObject("/Contents")] = TextStringObject(new_contents)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _annot_contents(pdf_path: Path, page_idx: int) -> list[str]:
    reader = PdfReader(pdf_path)
    annots = reader.pages[page_idx].get("/Annots") or []
    return [str(a.get_object().get("/Contents", "")) for a in annots]


def _make_manifest_entry(mid: str, rel_path: str, file_path: Path, **kw) -> ManifestEntry:
    defaults = dict(
        key=ManifestEntry.make_key(mid),
        module_id=mid,
        sub_path="",
        course_id="16240",
        title=Path(rel_path).stem,
        source_url=f"https://ewble-sl.utar.edu.my/mod/resource/view.php?id={mid}",
        remote_etag=None,
        last_modified=None,
        original_sha256=sha256_file(file_path),
        category="Lecture",
        relative_path=rel_path,
        confidence="high",
        user_moved=False,
        deleted=False,
        deleted_at=None,
        updated_at="2026-12-16T01:00:00Z",
    )
    defaults.update(kw)
    return ManifestEntry(**defaults)


def test_init_library_repo_idempotent_gitignore_and_conditional_git_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty_gitconfig"))
    (tmp_path / "empty_gitconfig").write_text("", encoding="utf-8")

    repo = tmp_path / "lib_unset"
    init_library_repo(repo, remote_url="https://example.invalid/repo.git", branch="main")
    assert (repo / ".git").is_dir()
    gitignore_text = (repo / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".wble-organizer/local/", "~$*", "*.tmp", "Thumbs.db", "desktop.ini", ".DS_Store"):
        assert pattern in gitignore_text

    assert _git_output(repo, "config", "--local", "--get", "user.name").strip()
    assert _git_output(repo, "config", "--local", "--get", "user.email").strip()

    # Calling again is idempotent and preserves custom .gitignore rules
    (repo / ".gitignore").write_text(gitignore_text + "*.bak\n", encoding="utf-8")
    init_library_repo(repo, remote_url="https://example.invalid/new.git", branch="main")
    updated_gi = (repo / ".gitignore").read_text(encoding="utf-8")
    assert "*.bak" in updated_gi
    assert _git_output(repo, "remote", "get-url", "origin").strip() == "https://example.invalid/new.git"

    # When global user.name/email ARE set, init_library_repo must NOT overwrite local user config
    global_cfg = tmp_path / "with_user_gitconfig"
    global_cfg.write_text("[user]\n\tname = Alice Student\n\temail = alice@utar.my\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))

    repo2 = tmp_path / "lib_with_global"
    init_library_repo(repo2)
    local_cfg = subprocess.run(
        ["git", "config", "--local", "--get", "user.name"],
        cwd=repo2,
        capture_output=True,
        text=True,
    )
    assert local_cfg.returncode != 0


def test_clean_sync_round_trip_ignores_transient_files_and_supports_prepopulated_second_pc(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"

    init_library_repo(laptop, remote_url=str(remote))

    pdf_rel = "UECM1723/Lecture/Topic 1.pdf"
    pdf_path = laptop / pdf_rel
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(_build_pdf_bytes(["Topic 1"]))
    save_manifest(laptop, {"101::": _make_manifest_entry("101", pdf_rel, pdf_path)})

    # Ignored transient files should never enter Git
    (laptop / ".wble-organizer" / "local" / "config.json").parent.mkdir(parents=True, exist_ok=True)
    (laptop / ".wble-organizer" / "local" / "config.json").write_text('{"secret":1}', encoding="utf-8")
    (laptop / "UECM1723" / "Lecture" / "~$Topic 1.pdf").write_bytes(b"lock")
    (laptop / "UECM1723" / "Lecture" / "scratch.tmp").write_bytes(b"tmp")
    (laptop / "UECM1723" / "Lecture" / "Thumbs.db").write_bytes(b"thumb")
    (laptop / "UECM1723" / "Lecture" / "desktop.ini").write_bytes(b"ini")
    (laptop / "UECM1723" / "Lecture" / ".DS_Store").write_bytes(b"ds")

    res_laptop = sync_library(laptop, "Laptop")
    assert res_laptop.committed is True
    assert res_laptop.pushed is True
    assert res_laptop.offline is False
    assert res_laptop.conflicts == []

    # Verify ignored files are not tracked in bare remote
    tracked_remote = _git_output(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert pdf_rel in tracked_remote
    assert ".wble-organizer/manifest.json" in tracked_remote
    for bad in ("config.json", "~$Topic 1.pdf", "scratch.tmp", "Thumbs.db", "desktop.ini", ".DS_Store"):
        assert not any(bad in t for t in tracked_remote)

    # Fresh second PC syncs from populated remote cleanly
    init_library_repo(pc, remote_url=str(remote))
    res_pc = sync_library(pc, "PC")
    assert res_pc.offline is False
    assert res_pc.conflicts == []
    assert (pc / pdf_rel).read_bytes() == pdf_path.read_bytes()
    assert "101::" in load_manifest(pc)

    # Second PC that ALREADY had local personal notes before first sync preserves local edits (Review Focus #5)
    pc_dirty = tmp_path / "pc_dirty"
    init_library_repo(pc_dirty, remote_url=str(remote))
    local_note = pc_dirty / "UECM1723" / "Others" / "My Preexisting Note.txt"
    local_note.parent.mkdir(parents=True, exist_ok=True)
    local_note.write_text("keep me", encoding="utf-8")
    res_dirty = sync_library(pc_dirty, "PC-Dirty")
    assert res_dirty.conflicts == []
    assert res_dirty.pushed is True
    assert local_note.read_text(encoding="utf-8") == "keep me"
    assert (pc_dirty / pdf_rel).exists()


def test_auto_merged_pdf_and_manifest_conflict(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    rel = "UECM1723/Lecture/Chapter 1.pdf"
    base_bytes = _build_pdf_bytes(["Page 1", "Page 2"])
    (laptop / rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop / rel).write_bytes(base_bytes)
    save_manifest(laptop, {"1::": _make_manifest_entry("1", rel, laptop / rel)})
    assert sync_library(laptop, "Laptop").pushed is True
    sync_library(pc, "PC")

    # Laptop highlights page 0 and adds manifest entry 2::
    laptop_pdf = _append_highlight_to_bytes(base_bytes, 0, (70, 680, 200, 700), "Laptop P1", nm="l-p1")
    (laptop / rel).write_bytes(laptop_pdf)
    laptop_only = laptop / "UECM1723" / "Lecture" / "ExtraLaptop.pdf"
    laptop_only.write_bytes(_build_pdf_bytes(["Extra"]))
    m_lap = load_manifest(laptop)
    m_lap["2::"] = _make_manifest_entry("2", "UECM1723/Lecture/ExtraLaptop.pdf", laptop_only, updated_at="2026-12-16T02:00:00Z")
    save_manifest(laptop, m_lap)
    assert sync_library(laptop, "Laptop").pushed is True

    # PC highlights page 1 on same PDF and adds manifest entry 3::
    pc_pdf = _append_highlight_to_bytes(base_bytes, 1, (80, 650, 220, 670), "PC P2", nm="p-p2")
    (pc / rel).write_bytes(pc_pdf)
    pc_only = pc / "UECM1723" / "Tutorial" / "ExtraPC.pdf"
    pc_only.parent.mkdir(parents=True, exist_ok=True)
    pc_only.write_bytes(_build_pdf_bytes(["PC Extra"]))
    m_pc = load_manifest(pc)
    m_pc["3::"] = _make_manifest_entry("3", "UECM1723/Tutorial/ExtraPC.pdf", pc_only, category="Tutorial", updated_at="2026-12-16T02:05:00Z")
    save_manifest(pc, m_pc)

    res_pc = sync_library(pc, "PC")
    assert res_pc.committed is True
    assert res_pc.pushed is True
    assert res_pc.offline is False
    assert res_pc.conflicts == []
    assert res_pc.auto_merged_pdfs == [rel]

    assert _annot_contents(pc / rel, 0) == ["Laptop P1"]
    assert _annot_contents(pc / rel, 1) == ["PC P2"]
    assert set(load_manifest(pc).keys()) == {"1::", "2::", "3::"}
    backups = list((pc / ".wble-organizer" / "local" / "backups").rglob("*.pdf"))
    assert len(backups) == 2

    # Laptop pulls merged PDF cleanly
    res_lap_pull = sync_library(laptop, "Laptop")
    assert res_lap_pull.conflicts == []
    assert _annot_contents(laptop / rel, 0) == ["Laptop P1"]
    assert _annot_contents(laptop / rel, 1) == ["PC P2"]


def test_manual_pdf_conflict_preview_resolve_and_complete_merge(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    rel = "UECM1723/Lecture/Shared.pdf"
    base_bytes = _build_pdf_bytes(
        ["Page 1"],
        highlights=[(0, (70, 700, 210, 720), "Initial note", "hl-shared")],
    )
    (laptop / rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop / rel).write_bytes(base_bytes)
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    # Both edit the same highlight differently
    (laptop / rel).write_bytes(_edit_highlight_contents(base_bytes, 0, 0, "Laptop revision"))
    sync_library(laptop, "Laptop")

    (pc / rel).write_bytes(_edit_highlight_contents(base_bytes, 0, 0, "PC revision"))
    res_pc = sync_library(pc, "PC")
    assert res_pc.committed is True
    assert res_pc.pushed is False
    assert len(res_pc.conflicts) == 1
    conflict = res_pc.conflicts[0]
    assert conflict.path == rel
    assert conflict.kind == "pdf_annotation"
    assert conflict.pdf_result is not None
    assert len(conflict.pdf_result.conflicts) == 1
    cid = conflict.pdf_result.conflicts[0].conflict_id

    # Active conflicts helper reflects unmerged state
    active = get_active_conflicts(pc)
    assert len(active) == 1 and active[0].path == rel

    # Preview merged PDF without resolving Git index
    preview_path = preview_conflict_pdf(pc, rel, {cid: "both"})
    assert preview_path.exists()
    assert ".wble-organizer/local/" in preview_path.as_posix()
    assert _annot_contents(preview_path, 0) == ["PC revision", "Laptop revision"]
    assert len(get_active_conflicts(pc)) == 1

    # Resolve with remote and complete merge + push
    resolve_sync_conflict(pc, rel, "merge", pdf_resolutions={cid: "remote"})
    assert get_active_conflicts(pc) == []
    finish = complete_merge_and_push(pc, "PC")
    assert finish.committed is True
    assert finish.pushed is True
    assert finish.conflicts == []
    assert _annot_contents(pc / rel, 0) == ["Laptop revision"]

    sync_library(laptop, "Laptop")
    assert _annot_contents(laptop / rel, 0) == ["Laptop revision"]


def test_binary_both_and_delete_edit_conflict_resolution(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    bin_rel = "UECM1723/Practical/data.bin"
    del_rel = "UECM1723/Lecture/RemovedOrEdited.pdf"
    (laptop / bin_rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop / del_rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop / bin_rel).write_bytes(b"v1-bin")
    del_bytes = _build_pdf_bytes(["Important"])
    (laptop / del_rel).write_bytes(del_bytes)
    save_manifest(laptop, {"10::": _make_manifest_entry("10", del_rel, laptop / del_rel)})
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    # Laptop updates binary and deletes del_rel (reconcile marks deleted=True)
    (laptop / bin_rel).write_bytes(b"laptop-bin")
    (laptop / del_rel).unlink()
    sync_library(laptop, "Laptop")

    # PC updates binary and edits del_rel
    (pc / bin_rel).write_bytes(b"pc-bin")
    pc_edited_pdf = _append_highlight_to_bytes(del_bytes, 0, (50, 600, 150, 620), "PC kept", nm="keep-1")
    (pc / del_rel).write_bytes(pc_edited_pdf)
    res_pc = sync_library(pc, "PC")
    by_path = {c.path: c for c in res_pc.conflicts}
    assert by_path[bin_rel].kind == "binary"
    assert by_path[del_rel].kind == "delete_edit"

    # Keep both on binary -> local at data.bin, remote at data (Remote).bin
    resolve_sync_conflict(pc, bin_rel, "both")
    assert (pc / bin_rel).read_bytes() == b"pc-bin"
    assert (pc / "UECM1723/Practical/data (Remote).bin").read_bytes() == b"laptop-bin"

    # Keep local edited PDF on delete_edit -> manifest tombstone cleared back to deleted=False
    resolve_sync_conflict(pc, del_rel, "local")
    assert (pc / del_rel).read_bytes() == pc_edited_pdf
    assert load_manifest(pc)["10::"].deleted is False

    done = complete_merge_and_push(pc, "PC")
    assert done.pushed is True
    sync_library(laptop, "Laptop")
    assert (laptop / "UECM1723/Practical/data (Remote).bin").read_bytes() == b"laptop-bin"
    assert (laptop / del_rel).read_bytes() == pc_edited_pdf


def test_precommit_size_guard_excludes_oversized_and_syncs_allowed_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_FILE_SIZE_BYTES == 95 * 1024 * 1024
    monkeypatch.setattr(git_sync, "MAX_FILE_SIZE_BYTES", 1024)

    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    exact_ok = laptop / "UECM1723" / "Lecture" / "Exact1024.pdf"
    too_big = laptop / "UECM1723" / "Lecture" / "Videos" / "BigLecture.mp4"
    exact_ok.parent.mkdir(parents=True, exist_ok=True)
    too_big.parent.mkdir(parents=True, exist_ok=True)
    exact_ok.write_bytes(b"a" * 1024)
    too_big.write_bytes(b"b" * 1025)

    res = sync_library(laptop, "Laptop")
    assert res.committed is True
    assert res.pushed is True
    assert len(res.oversized_warnings) == 1
    assert "UECM1723/Lecture/Videos/BigLecture.mp4" in res.oversized_warnings[0]

    sync_library(pc, "PC")
    assert (pc / "UECM1723/Lecture/Exact1024.pdf").exists()
    assert not (pc / "UECM1723/Lecture/Videos/BigLecture.mp4").exists()


def test_review_focus_2_locked_file_raises_file_locked_error_cleanly(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    rel = "UECM1723/Lecture/LockedDoc.pdf"
    base_bytes = _build_pdf_bytes(["Page 1", "Page 2"])
    (laptop / rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop / rel).write_bytes(base_bytes)
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    v1_sha = get_history(pc, limit=5)[0].sha

    # 1. Locked file during restore_file_version raises FileLockedError without corrupting file or committing
    v2_bytes = _append_highlight_to_bytes(base_bytes, 0, (50, 700, 150, 720), "V2 note", nm="v2")
    (pc / rel).write_bytes(v2_bytes)
    sync_library(pc, "PC")
    history_before = get_history(pc, limit=10)

    target_resolved = (pc / rel).resolve()
    real_replace = os.replace

    def fail_replace_on_target(src, dst):
        if Path(dst).resolve() == target_resolved:
            raise PermissionError("WinError 32: file open in Edge")
        return real_replace(src, dst)

    with patch("wble_organizer.paths.os.replace", side_effect=fail_replace_on_target):
        with pytest.raises(FileLockedError) as exc_info:
            restore_file_version(pc, v1_sha, rel, "PC")

    assert exc_info.value.path.resolve() == target_resolved
    assert (pc / rel).read_bytes() == v2_bytes
    assert len(get_history(pc, limit=10)) == len(history_before)

    # 2. Locked file during sync_library auto-merge raises FileLockedError without corrupting or leaving MERGE_HEAD
    (laptop / rel).write_bytes(_append_highlight_to_bytes(v2_bytes, 1, (60, 660, 160, 680), "Laptop P2", nm="l2"))
    sync_library(laptop, "Laptop")

    pc_local_edit = _append_highlight_to_bytes(v2_bytes, 0, (60, 620, 160, 640), "PC P1", nm="p1")
    (pc / rel).write_bytes(pc_local_edit)

    with patch("wble_organizer.paths.os.replace", side_effect=fail_replace_on_target):
        with pytest.raises(FileLockedError) as exc_merge:
            sync_library(pc, "PC")

    assert exc_merge.value.path.resolve() == target_resolved
    assert (pc / rel).read_bytes() == pc_local_edit
    assert not (pc / ".git" / "MERGE_HEAD").exists()


def test_review_focus_5_offline_commits_history_unicode_and_restore(tmp_path: Path) -> None:
    unreachable = tmp_path / "missing_remote.git"
    laptop = tmp_path / "laptop"
    init_library_repo(laptop, remote_url=str(unreachable))

    rel_unicode = "UECM1723 数学/Lecture/笔记.pdf"
    rel_dash = "UECM1723 数学/Others/-dash-file.txt"
    (laptop / rel_unicode).parent.mkdir(parents=True, exist_ok=True)
    (laptop / rel_dash).parent.mkdir(parents=True, exist_ok=True)
    v1_bytes = _build_pdf_bytes(["Version 1"])
    (laptop / rel_unicode).write_bytes(v1_bytes)
    (laptop / rel_dash).write_text("dash v1", encoding="utf-8")

    offline_res1 = sync_library(laptop, "Laptop")
    assert offline_res1.committed is True
    assert offline_res1.pushed is False
    assert offline_res1.offline is True

    v2_bytes = _append_highlight_to_bytes(v1_bytes, 0, (60, 660, 180, 680), "Added in v2", nm="v2-hl")
    (laptop / rel_unicode).write_bytes(v2_bytes)
    offline_res2 = sync_library(laptop, "Laptop")
    assert offline_res2.committed is True
    assert offline_res2.offline is True

    commits = get_history(laptop, limit=10)
    assert len(commits) == 2
    assert rel_unicode in commits[0].files
    assert rel_unicode in commits[1].files
    assert rel_dash in commits[1].files

    v1_sha = commits[1].sha
    temp_preview = extract_version_to_temp(laptop, v1_sha, rel_unicode)
    assert temp_preview.exists()
    assert temp_preview.read_bytes() == v1_bytes
    assert ".wble-organizer/local/" in temp_preview.as_posix()

    new_sha = restore_file_version(laptop, v1_sha, rel_unicode, "Laptop")
    assert new_sha != commits[0].sha
    assert (laptop / rel_unicode).read_bytes() == v1_bytes

    # Path traversal rejected
    with pytest.raises(ValueError):
        extract_version_to_temp(laptop, v1_sha, "../outside.txt")
    with pytest.raises(ValueError):
        restore_file_version(laptop, v1_sha, "../outside.txt", "Laptop")

    # Once remote becomes reachable, subsequent sync pushes all offline commits cleanly
    _init_bare_remote(unreachable)
    online_res = sync_library(laptop, "Laptop")
    assert online_res.offline is False
    assert online_res.pushed is True
    assert len(_git_output(unreachable, "log", "--oneline", "main").splitlines()) == 3


def test_pdf_base_diverged_conflict_and_offline_init_then_populated_sync(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))

    rel = "UECM1723/Lecture/Slides.pdf"
    (laptop / rel).parent.mkdir(parents=True, exist_ok=True)
    v1_bytes = _build_pdf_bytes(["V1 Content"])
    (laptop / rel).write_bytes(v1_bytes)
    sync_library(laptop, "Laptop")

    # PC starts offline while remote is temporarily pointed to missing path, commits locally,
    # then reconnects to populated remote -> unrelated histories merge cleanly without error
    pc_missing = tmp_path / "temp_unreachable.git"
    init_library_repo(pc, remote_url=str(pc_missing))
    offline_pc = sync_library(pc, "PC")
    assert offline_pc.offline is True
    assert offline_pc.committed is True

    init_library_repo(pc, remote_url=str(remote))
    reconnected_pc = sync_library(pc, "PC")
    assert reconnected_pc.offline is False
    assert reconnected_pc.conflicts == []
    assert (pc / rel).read_bytes() == v1_bytes

    # Base-diverged PDF conflict: Laptop replaces page text; PC adds highlight on old page text
    laptop_v2 = _build_pdf_bytes(["V2 Updated Slides"])
    (laptop / rel).write_bytes(laptop_v2)
    sync_library(laptop, "Laptop")

    pc_annotated = _append_highlight_to_bytes(v1_bytes, 0, (50, 700, 150, 720), "Old slide note", nm="old-n")
    (pc / rel).write_bytes(pc_annotated)
    conflict_res = sync_library(pc, "PC")
    assert len(conflict_res.conflicts) == 1
    assert conflict_res.conflicts[0].kind == "pdf_base_diverged"

    with pytest.raises(ValueError, match="diverged"):
        resolve_sync_conflict(pc, rel, "merge")

    # Locked target during resolve_sync_conflict fails cleanly without clearing MERGE_HEAD
    target_resolved = (pc / rel).resolve()
    real_replace = os.replace

    def fail_target(src, dst):
        if Path(dst).resolve() == target_resolved:
            raise PermissionError("locked in Edge")
        return real_replace(src, dst)

    with patch("wble_organizer.paths.os.replace", side_effect=fail_target):
        with pytest.raises(FileLockedError):
            resolve_sync_conflict(pc, rel, "both")
    assert (pc / ".git" / "MERGE_HEAD").exists()

    # After unlocking, "both" keeps local at Slides.pdf and remote at Slides (Remote).pdf
    resolve_sync_conflict(pc, rel, "both")
    done = complete_merge_and_push(pc, "PC")
    assert done.pushed is True
    assert (pc / rel).read_bytes() == pc_annotated
    assert (pc / "UECM1723/Lecture/Slides (Remote).pdf").read_bytes() == laptop_v2


def test_flag_injection_guards_and_delete_edit_confirm_delete(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        init_library_repo(tmp_path / "bad_branch", branch="-upload-pack=evil")
    with pytest.raises(ValueError):
        init_library_repo(tmp_path / "bad_remote", remote_url="--upload-pack=evil")

    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    rel = "UECM1723/Lecture/-flagged-note.pdf"
    (laptop / rel).parent.mkdir(parents=True, exist_ok=True)
    v1 = _build_pdf_bytes(["Flag test"])
    (laptop / rel).write_bytes(v1)
    save_manifest(laptop, {"99::": _make_manifest_entry("99", rel, laptop / rel)})
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    # Laptop edits; PC deletes -> DU conflict on PC; PC chooses "local" (confirm delete)
    (laptop / rel).write_bytes(_append_highlight_to_bytes(v1, 0, (40, 700, 120, 720), "Edited", nm="ed1"))
    sync_library(laptop, "Laptop")

    (pc / rel).unlink()
    res_pc = sync_library(pc, "PC")
    assert len(res_pc.conflicts) == 1
    assert res_pc.conflicts[0].kind == "delete_edit"

    resolve_sync_conflict(pc, rel, "local")
    assert not (pc / rel).exists()
    assert load_manifest(pc)["99::"].deleted is True
    assert complete_merge_and_push(pc, "PC").pushed is True

    with pytest.raises(ValueError):
        extract_version_to_temp(pc, "--help", rel)
    with pytest.raises(ValueError):
        restore_file_version(pc, "--help", rel, "PC")


def test_courses_json_3way_auto_merge_and_pending_restore_preservation(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    base_courses = [
        Course("1", "UECM1723 Math", "UECM1723 Math", True),
        Course("2", "LIBRARY PROG", "LIBRARY PROG", False),
    ]
    save_courses(laptop, base_courses)
    assert sync_library(laptop, "Laptop").pushed is True
    sync_library(pc, "PC")

    # Laptop renames course 1 folder & discovers course 3
    save_courses(
        laptop,
        [
            Course("1", "UECM1723 Math", "UECM1723 Custom", True),
            Course("2", "LIBRARY PROG", "LIBRARY PROG", False),
            Course("3", "UEME4253 Project", "UEME4253 Project", True),
        ],
    )
    assert sync_library(laptop, "Laptop").pushed is True

    # PC toggles course 1 enabled=False, enables course 2, and discovers course 4
    save_courses(
        pc,
        [
            Course("1", "UECM1723 Math", "UECM1723 Math", False),
            Course("2", "LIBRARY PROG", "LIBRARY PROG", True),
            Course("4", "MPU3102 Ethics", "MPU3102 Ethics", True),
        ],
    )
    res_pc = sync_library(pc, "PC")
    assert res_pc.conflicts == []
    assert res_pc.pushed is True

    merged = {c.course_id: c for c in load_courses(pc)}
    assert set(merged.keys()) == {"1", "2", "3", "4"}
    assert merged["1"].folder_name == "UECM1723 Custom"
    assert merged["1"].enabled is False
    assert merged["2"].enabled is True

    # sync_library must preserve pending_restores without re-tombstoning missing file
    import json

    missing_rel = "UECM1723 Custom/Lecture/ToRedownload.pdf"
    dummy = pc / missing_rel
    dummy.parent.mkdir(parents=True, exist_ok=True)
    dummy.write_bytes(b"temp")
    save_manifest(pc, {"50::": _make_manifest_entry("50", missing_rel, dummy, deleted=False)})
    dummy.unlink()
    sync_state = pc / ".wble-organizer" / "local" / "sync_state.json"
    sync_state.parent.mkdir(parents=True, exist_ok=True)
    sync_state.write_text(json.dumps({"last_wble_sync_at": None, "pending_restores": ["50::"]}), encoding="utf-8")

    sync_library(pc, "PC")
    assert load_manifest(pc)["50::"].deleted is False


def test_git_lock_before_unmerged_and_stderr_quote_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regex handles single-quoted, double-quoted, and unquoted locked paths
    for sample in (
        "error: unable to unlink old 'UECM1723/Lecture/Slide 1.pdf': Permission denied",
        'error: unable to unlink old "UECM1723/Lecture/Slide 1.pdf": Permission denied',
        "error: unable to unlink old UECM1723/Lecture/Slide 1.pdf: Permission denied",
        "UECM1723/Lecture/Slide 1.pdf: Permission denied",
    ):
        extracted = _extract_locked_path_from_stderr(tmp_path, sample)
        assert extracted == (tmp_path / "UECM1723" / "Lecture" / "Slide 1.pdf").resolve()

    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    rel_conflict = "UECM1723/Lecture/Conflict.bin"
    rel_locked = "UECM1723/Lecture/Locked.pdf"
    (laptop / rel_conflict).parent.mkdir(parents=True, exist_ok=True)
    (laptop / rel_conflict).write_bytes(b"base")
    (laptop / rel_locked).write_bytes(b"%PDF-1.4 base")
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    (laptop / rel_conflict).write_bytes(b"laptop")
    (laptop / rel_locked).write_bytes(b"%PDF-1.4 laptop-new")
    sync_library(laptop, "Laptop")

    (pc / rel_conflict).write_bytes(b"pc")

    real_run_git = git_sync._run_git

    def simulated_locked_merge(library_root, args, **kwargs):
        proc = real_run_git(library_root, args, **kwargs)
        if args and args[0] == "merge":
            # Force stderr containing a lock error even though Conflict.bin also left unmerged stages
            return subprocess.CompletedProcess(
                proc.args,
                1,
                stdout="",
                stderr="error: unable to unlink old 'UECM1723/Lecture/Locked.pdf': Permission denied\nCONFLICT (content): Merge conflict in UECM1723/Lecture/Conflict.bin\n",
            )
        return proc

    monkeypatch.setattr(git_sync, "_run_git", simulated_locked_merge)
    with pytest.raises(FileLockedError) as exc_info:
        sync_library(pc, "PC")
    assert exc_info.value.path == (pc / rel_locked).resolve()
    assert not (pc / ".git" / "MERGE_HEAD").exists()


def test_git_security_hardening_longpaths_url_branch_and_cred_redaction(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_library_repo(repo)
    assert _git_output(repo, "config", "--local", "--get", "core.longpaths").strip() == "true"

    for bad_remote in (
        "ext::sh -c calc",
        "fd::17",
        "http://github.com/user/repo.git",
        "\\\\server\\share\\repo.git",
        "//server/share/repo.git",
        "file://remotehost/share/repo.git",
        "https://user:secret@github.com/user/repo.git",
        "https://token@github.com/user/repo.git",
        "ssh://user:secret@github.com/user/repo.git",
        "C:relative_remote.git",
    ):
        with pytest.raises(ValueError):
            _validate_remote_url(bad_remote)

    for good_remote in (
        "https://github.com/user/repo.git",
        "ssh://git@github.com/user/repo.git",
        "git@github.com:user/repo.git",
        "file:///C:/repos/bare.git",
        str(tmp_path / "local.git"),
    ):
        assert _validate_remote_url(good_remote)

    for bad_branch in ("+main", "main@{0}", "feat//bad", "/leading", "trailing/", "bad.lock", "bad."):
        with pytest.raises(ValueError):
            _validate_branch_name(bad_branch)

    with pytest.raises(GitSyncError) as exc_info:
        _run_git(repo, ["ls-remote", "https://user:supersecret@127.0.0.1:1/nonexistent.git"])
    assert "supersecret" not in str(exc_info.value)
    assert "://***@" in str(exc_info.value)


def test_restore_guard_rename_conflict_manifest_delete_edit_and_non_ff_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop = tmp_path / "laptop"
    pc = tmp_path / "pc"
    init_library_repo(laptop, remote_url=str(remote))
    init_library_repo(pc, remote_url=str(remote))

    # 1. Stage-1-only rename/rename conflict
    old_rel = "UECM1723/Lecture/OldName.bin"
    (laptop / old_rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop / old_rel).write_bytes(b"shared-content-identical-for-rename-detection-12345")
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    v1_sha = get_history(pc, limit=5)[0].sha

    # Also test restore_file_version scoped commit (unrelated staged file stays staged!)
    unrelated = pc / "UECM1723" / "Lecture" / "Unrelated.txt"
    unrelated.write_text("keep staged", encoding="utf-8")
    _run_git(pc, ["add", "--", "UECM1723/Lecture/Unrelated.txt"])
    (pc / old_rel).write_bytes(b"modified-locally")
    _run_git(pc, ["add", "--", old_rel])
    _run_git(pc, ["commit", "-m", "modify old", "--", old_rel])
    restored_sha = restore_file_version(pc, v1_sha, old_rel, "PC")
    committed_files = _git_output(pc, "diff-tree", "--no-commit-id", "--name-only", "-r", restored_sha).splitlines()
    assert committed_files == [old_rel]
    assert "UECM1723/Lecture/Unrelated.txt" in _git_output(pc, "diff", "--cached", "--name-only").splitlines()
    _run_git(pc, ["reset", "HEAD", "--", "UECM1723/Lecture/Unrelated.txt"])
    unrelated.unlink()

    # Rename differently on Laptop vs PC -> stage-1-only conflict on OldName.bin
    (laptop / old_rel).rename(laptop / "UECM1723/Lecture/LaptopNamed.bin")
    sync_library(laptop, "Laptop")

    (pc / old_rel).rename(pc / "UECM1723/Lecture/PcNamed.bin")
    res_rename = sync_library(pc, "PC")
    by_path_rename = {c.path: c for c in res_rename.conflicts}
    assert old_rel in by_path_rename
    assert "renamed" in by_path_rename[old_rel].message.lower()

    # restore_file_version is blocked while MERGE_HEAD exists
    with pytest.raises(GitSyncError, match="active merge"):
        restore_file_version(pc, v1_sha, old_rel, "PC")

    for conflict in res_rename.conflicts:
        resolve_sync_conflict(pc, conflict.path, "both")
    assert get_active_conflicts(pc) == []
    done_rename = complete_merge_and_push(pc, "PC")
    assert done_rename.pushed is True
    assert not (pc / old_rel).exists()
    assert (pc / "UECM1723/Lecture/LaptopNamed.bin").exists()
    assert (pc / "UECM1723/Lecture/PcNamed.bin").exists()

    # 2. Manifest delete_edit_conflicts surfaced when not in path-level stages
    sync_library(laptop, "Laptop")
    rel_m = "UECM1723/Others/Tracked.pdf"
    (laptop / rel_m).parent.mkdir(parents=True, exist_ok=True)
    (laptop / rel_m).write_bytes(_build_pdf_bytes(["Tracked"]))
    save_manifest(laptop, {"77::": _make_manifest_entry("77", rel_m, laptop / rel_m)})
    sync_library(laptop, "Laptop")
    sync_library(pc, "PC")

    # Laptop deletes Tracked.pdf; PC moves & edits it into Lecture/Tracked.pdf -> manifest conflict
    (laptop / rel_m).unlink()
    sync_library(laptop, "Laptop")

    moved_m = "UECM1723/Lecture/Tracked.pdf"
    (pc / moved_m).parent.mkdir(parents=True, exist_ok=True)
    (pc / rel_m).unlink()
    (pc / moved_m).write_bytes(_build_pdf_bytes(["Tracked Edited"]))
    m_pc = load_manifest(pc)
    m_pc["77::"].relative_path = moved_m
    m_pc["77::"].category = "Lecture"
    m_pc["77::"].user_moved = True
    m_pc["77::"].updated_at = "2026-12-16T05:00:00Z"
    save_manifest(pc, m_pc)

    res_del_edit = sync_library(pc, "PC")
    assert any(c.kind == "delete_edit" for c in res_del_edit.conflicts)
    active_c = get_active_conflicts(pc)
    assert active_c
    for c in active_c:
        resolve_sync_conflict(pc, c.path, "local")
    assert get_active_conflicts(pc) == []
    assert complete_merge_and_push(pc, "PC").pushed is True

    # 3. Non-fast-forward push rejection sets offline=False with actionable message
    sync_library(laptop, "Laptop")
    (laptop / "UECM1723/Lecture/Ahead.txt").write_text("ahead", encoding="utf-8")
    sync_library(laptop, "Laptop")
    (pc / "UECM1723/Lecture/PcChange.txt").write_text("pc", encoding="utf-8")

    # Force push rejection by patching _push_branch to simulate race between fetch and push
    monkeypatch.setattr(
        git_sync,
        "_push_branch",
        lambda *_a, **_kw: (False, "! [rejected] main -> main (non-fast-forward)\nerror: failed to push some refs"),
    )
    res_rej = sync_library(pc, "PC")
    assert res_rej.pushed is False
    assert res_rej.offline is False
    assert "Remote has newer commits" in res_rej.message

    res_complete_rej = complete_merge_and_push(pc, "PC")
    assert res_complete_rej.pushed is False
    assert res_complete_rej.offline is False
    assert "Remote has newer commits" in res_complete_rej.message

