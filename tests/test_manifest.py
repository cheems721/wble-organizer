"""Tests for manifest store, Explorer reconciliation, file moves, and 3-way manifest merge."""

from __future__ import annotations

from pathlib import Path

import pytest

from wble_organizer.manifest import (
    COURSES_REL_PATH,
    MANIFEST_REL_PATH,
    list_library_files,
    load_courses,
    load_manifest,
    merge_manifests,
    move_library_file,
    reconcile_workspace,
    restore_deleted_entry,
    save_courses,
    save_manifest,
)
from wble_organizer.models import Course, FileLockedError, ManifestEntry
from wble_organizer.paths import sha256_file


def _entry(mid: str, rel: str, sha: str, **kw) -> ManifestEntry:
    defaults = dict(
        key=ManifestEntry.make_key(mid),
        module_id=mid,
        sub_path="",
        course_id="16240",
        title=Path(rel).stem,
        source_url=f"https://ewble-sl.utar.edu.my/mod/resource/view.php?id={mid}",
        remote_etag=None,
        last_modified=None,
        original_sha256=sha,
        category="Others",
        relative_path=rel,
        confidence="high",
        user_moved=False,
        deleted=False,
        deleted_at=None,
        updated_at="2026-12-16T01:00:00Z",
    )
    defaults.update(kw)
    return ManifestEntry(**defaults)


def test_save_and_load_manifest_and_courses_roundtrip(tmp_path: Path) -> None:
    assert load_manifest(tmp_path) == {}
    assert load_courses(tmp_path) == []

    entries = {
        "1::": _entry("1", r"UECM1723\Lecture\Topic 1.pdf", "abc123", category="Lecture"),
    }
    save_manifest(tmp_path, entries)
    assert (tmp_path / MANIFEST_REL_PATH).exists()

    loaded = load_manifest(tmp_path)
    assert list(loaded.keys()) == ["1::"]
    assert loaded["1::"].relative_path == "UECM1723/Lecture/Topic 1.pdf"
    assert loaded["1::"].category == "Lecture"

    courses = [
        Course("16240", "UECM1723 Math", "UECM1723 Math", True),
        Course("17001", "MPU3102 Ethics", "MPU3102 Ethics", False),
    ]
    save_courses(tmp_path, courses)
    assert (tmp_path / COURSES_REL_PATH).exists()
    assert load_courses(tmp_path) == courses


def test_reconcile_detects_explorer_move_to_custom_subfolder_and_sticky_delete(tmp_path: Path) -> None:
    orig = tmp_path / "UECM1723" / "Others" / "Question.pdf"
    orig.parent.mkdir(parents=True)
    orig.write_bytes(b"pdf-a")
    doomed = tmp_path / "UECM1723" / "Others" / "Haze.png"
    doomed.write_bytes(b"img-b")
    entries = {
        "1::": _entry("1", "UECM1723/Others/Question.pdf", sha256_file(orig)),
        "2::": _entry("2", "UECM1723/Others/Haze.png", sha256_file(doomed)),
    }
    # User moves Question.pdf to custom subfolder and deletes Haze.png in Explorer
    new_loc = tmp_path / "UECM1723" / "Assignment" / "Drafts" / "Question.pdf"
    new_loc.parent.mkdir(parents=True)
    orig.rename(new_loc)
    doomed.unlink()

    updated, moved, deleted = reconcile_workspace(tmp_path, entries, now_iso="2026-12-16T02:00:00Z")
    assert moved == ["1::"]
    assert updated["1::"].user_moved is True
    assert updated["1::"].relative_path == "UECM1723/Assignment/Drafts/Question.pdf"
    assert updated["1::"].category == "Assignment"
    assert deleted == ["2::"]
    assert updated["2::"].deleted is True
    assert updated["2::"].deleted_at == "2026-12-16T02:00:00Z"

    # Subsequent reconciliation keeps sticky deleted tombstone without re-reporting deletion
    updated2, moved2, deleted2 = reconcile_workspace(tmp_path, updated, now_iso="2026-12-16T03:00:00Z")
    assert moved2 == []
    assert deleted2 == []
    assert updated2["2::"].deleted is True
    assert updated2["2::"].deleted_at == "2026-12-16T02:00:00Z"


def test_reconcile_matches_renamed_by_sha_and_modified_move_by_filename_within_course(tmp_path: Path) -> None:
    p_sha = tmp_path / "UECM1723" / "Others" / "OldName.pdf"
    p_fn = tmp_path / "UECM1723" / "Lecture" / "Notes.pdf"
    p_other_course = tmp_path / "UEME4253" / "Others" / "Missing.pdf"
    for p, content in ((p_sha, b"same-sha-bytes"), (p_fn, b"v1-bytes"), (p_other_course, b"other-bytes")):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    entries = {
        "1::": _entry("1", "UECM1723/Others/OldName.pdf", sha256_file(p_sha)),
        "2::": _entry("2", "UECM1723/Lecture/Notes.pdf", sha256_file(p_fn), category="Lecture"),
        "3::": _entry("3", "UECM1723/Others/Missing.pdf", "deadbeef"),
    }

    # Rename p_sha in custom subfolder (SHA-256 matches)
    renamed = tmp_path / "UECM1723" / "Practical" / "Renamed.pdf"
    renamed.parent.mkdir(parents=True, exist_ok=True)
    p_sha.rename(renamed)

    # Move AND modify p_fn (SHA-256 differs, exact filename in same course matches)
    moved_fn = tmp_path / "UECM1723" / "Tutorial" / "Notes.pdf"
    moved_fn.parent.mkdir(parents=True, exist_ok=True)
    p_fn.unlink()
    moved_fn.write_bytes(b"v1-bytes-with-annotations")

    # Note: UEME4253/Others/Missing.pdf exists in a DIFFERENT course folder and must NOT match 3::
    updated, moved, deleted = reconcile_workspace(tmp_path, entries, now_iso="2026-12-16T04:00:00Z")
    assert set(moved) == {"1::", "2::"}
    assert updated["1::"].relative_path == "UECM1723/Practical/Renamed.pdf"
    assert updated["1::"].user_moved is True
    assert updated["2::"].relative_path == "UECM1723/Tutorial/Notes.pdf"
    assert updated["2::"].user_moved is True
    assert deleted == ["3::"]
    assert updated["3::"].deleted is True


def test_list_library_files_includes_personal_files_and_subfolders(tmp_path: Path) -> None:
    p1 = tmp_path / "UECM1723" / "Lecture" / "Topic 1.pdf"
    p2 = tmp_path / "UECM1723" / "Assignment" / "Drafts" / "MyDraft.docx"
    p3 = tmp_path / "UECM1723" / "Assignment" / "~$MyDraft.docx"
    p4 = tmp_path / "UECM1723" / "Lecture" / "Thumbs.db"
    p5 = tmp_path / "UECM1723" / "Lecture" / "temp.tmp"
    p6 = tmp_path / ".wble-organizer" / "manifest.json"
    p7 = tmp_path / ".git" / "HEAD"
    for p in (p1, p2, p3, p4, p5, p6, p7):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")

    entries = {"1::": _entry("1", "UECM1723/Lecture/Topic 1.pdf", sha256_file(p1), category="Lecture")}
    files = list_library_files(tmp_path, entries)
    rels = {f.relative_path: f for f in files}
    assert "UECM1723/Lecture/Topic 1.pdf" in rels and rels["UECM1723/Lecture/Topic 1.pdf"].is_wble is True
    assert rels["UECM1723/Lecture/Topic 1.pdf"].manifest_key == "1::"
    assert "UECM1723/Assignment/Drafts/MyDraft.docx" in rels and rels["UECM1723/Assignment/Drafts/MyDraft.docx"].is_wble is False
    assert rels["UECM1723/Assignment/Drafts/MyDraft.docx"].category == "Assignment"
    assert "UECM1723/Assignment/~$MyDraft.docx" not in rels
    assert "UECM1723/Lecture/Thumbs.db" not in rels
    assert "UECM1723/Lecture/temp.tmp" not in rels
    assert ".wble-organizer/manifest.json" not in rels
    assert ".git/HEAD" not in rels


def test_move_library_file_updates_manifest_and_validates_root_and_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "UECM1723" / "Others" / "Lab1.pdf"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"lab-bytes")
    entries = {"10::": _entry("10", "UECM1723/Others/Lab1.pdf", sha256_file(src))}
    save_manifest(tmp_path, entries)

    new_rel = move_library_file(tmp_path, "UECM1723/Others/Lab1.pdf", "Practical", entries, subfolder="Week 2")
    assert new_rel == "UECM1723/Practical/Week 2/Lab1.pdf"
    assert (tmp_path / new_rel).exists()
    assert not src.exists()
    assert entries["10::"].user_moved is True
    assert entries["10::"].category == "Practical"
    assert entries["10::"].relative_path == new_rel
    assert load_manifest(tmp_path)["10::"].relative_path == new_rel

    # Path traversal rejected
    with pytest.raises(ValueError):
        move_library_file(tmp_path, "../outside.pdf", "Lecture", entries)
    with pytest.raises(ValueError):
        move_library_file(tmp_path, new_rel, "Lecture", entries, subfolder="../../escape")

    # Locked file raises FileLockedError cleanly without moving
    def _raise_locked(*args, **kwargs):
        raise PermissionError("WinError 32: file is open in Edge")

    monkeypatch.setattr(Path, "rename", _raise_locked)
    with pytest.raises(FileLockedError) as exc_info:
        move_library_file(tmp_path, new_rel, "Lecture", entries)
    assert exc_info.value.path == (tmp_path / new_rel).resolve() or exc_info.value.path == tmp_path / new_rel
    assert (tmp_path / new_rel).exists()


def test_restore_deleted_entry_clears_tombstone() -> None:
    entries = {
        "1::": _entry(
            "1",
            "C/Lecture/T1.pdf",
            "aaa",
            deleted=True,
            deleted_at="2026-12-16T02:00:00Z",
            updated_at="2026-12-16T02:00:00Z",
        )
    }
    restored = restore_deleted_entry(entries, "1::")
    assert restored.deleted is False
    assert restored.deleted_at is None
    with pytest.raises(KeyError):
        restore_deleted_entry(entries, "999::")


def test_merge_manifests_lww_and_delete_vs_edit_safety() -> None:
    base = {"1::": _entry("1", "C/Lecture/T1.pdf", "aaa", updated_at="2026-12-16T01:00:00Z")}
    local = {"1::": _entry("1", "C/Lecture/T1.pdf", "aaa", deleted=True, deleted_at="2026-12-16T02:00:00Z", updated_at="2026-12-16T02:00:00Z")}
    remote = {"1::": _entry("1", "C/Lecture/T1.pdf", "aaa", updated_at="2026-12-16T01:00:00Z")}
    merged, conflicts = merge_manifests(base, local, remote, set(), {"C/Lecture/T1.pdf"})
    assert len(conflicts) == 1
    assert merged["1::"].deleted is False  # Preserve edited file until user resolves

    # Reverse direction: remote deleted while local edited
    merged_rev, conflicts_rev = merge_manifests(base, remote, local, {"C/Lecture/T1.pdf"}, set())
    assert len(conflicts_rev) == 1
    assert merged_rev["1::"].deleted is False

    # Union + LWW across independent additions and metadata updates
    base2 = {"1::": _entry("1", "C/Others/A.pdf", "aaa", updated_at="2026-12-16T01:00:00Z")}
    local2 = {
        "1::": _entry("1", "C/Lecture/A.pdf", "aaa", category="Lecture", user_moved=True, updated_at="2026-12-16T03:00:00Z"),
        "2::": _entry("2", "C/Others/LocalOnly.pdf", "bbb", updated_at="2026-12-16T02:00:00Z"),
    }
    remote2 = {
        "1::": _entry("1", "C/Tutorial/A.pdf", "aaa", category="Tutorial", user_moved=True, updated_at="2026-12-16T02:00:00Z"),
        "3::": _entry("3", "C/Others/RemoteOnly.pdf", "ccc", updated_at="2026-12-16T02:30:00Z"),
    }
    merged2, conflicts2 = merge_manifests(base2, local2, remote2, set(), set())
    assert conflicts2 == []
    assert set(merged2.keys()) == {"1::", "2::", "3::"}
    assert merged2["1::"].category == "Lecture"
    assert merged2["1::"].relative_path == "C/Lecture/A.pdf"


def test_reconcile_preserve_missing_keys_and_symlink_junction_and_move_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. preserve_missing_keys prevents re-tombstoning pending restores
    kept = tmp_path / "UECM1723" / "Lecture" / "Restored.pdf"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_bytes(b"restored")
    gone = tmp_path / "UECM1723" / "Lecture" / "Deleted.pdf"
    gone.write_bytes(b"gone")
    entries = {
        "1::": _entry("1", "UECM1723/Lecture/Restored.pdf", sha256_file(kept)),
        "2::": _entry("2", "UECM1723/Lecture/Deleted.pdf", sha256_file(gone)),
    }
    kept.unlink()
    gone.unlink()

    updated, moved, deleted = reconcile_workspace(
        tmp_path,
        entries,
        now_iso="2026-12-16T05:00:00Z",
        preserve_missing_keys={"1::"},
    )
    assert moved == []
    assert deleted == ["2::"]
    assert updated["1::"].deleted is False
    assert updated["2::"].deleted is True

    # 2. Case-insensitive internal dirs & junction/symlink pruning in _scan_library_files
    real_file = tmp_path / "UECM1723" / "Lecture" / "Valid.pdf"
    real_file.write_bytes(b"ok")
    (tmp_path / ".GIT").mkdir(exist_ok=True)
    (tmp_path / ".GIT" / "HEAD").write_text("ref", encoding="utf-8")
    (tmp_path / ".GITIGNORE").write_text("*.tmp\n", encoding="utf-8")
    junction_dir = tmp_path / "UECM1723" / "JunctionDir"
    junction_dir.mkdir(exist_ok=True)
    (junction_dir / "Secret.pdf").write_bytes(b"secret")

    import wble_organizer.paths as paths_mod

    orig_is_junction = paths_mod._IS_JUNCTION
    monkeypatch.setattr(paths_mod, "_IS_JUNCTION", lambda p: Path(p).name == "JunctionDir" or orig_is_junction(p))
    listed = {f.relative_path for f in list_library_files(tmp_path, {})}
    assert "UECM1723/Lecture/Valid.pdf" in listed
    assert ".GIT/HEAD" not in listed
    assert ".GITIGNORE" not in listed
    assert "UECM1723/JunctionDir/Secret.pdf" not in listed
    monkeypatch.setattr(paths_mod, "_IS_JUNCTION", orig_is_junction)

    # 3. move_library_file rejects Windows illegal chars, reserved names, and internal dirs
    for bad_cat, bad_sub in (
        ("CON", ""),
        ("bad:cat", ""),
        (".git", ""),
        ("Lecture", "NUL"),
        ("Lecture", "Week<1>"),
        ("Lecture", ".wble-organizer"),
        ("Lecture", "trail."),
    ):
        with pytest.raises(ValueError):
            move_library_file(tmp_path, "UECM1723/Lecture/Valid.pdf", bad_cat, {}, subfolder=bad_sub)
