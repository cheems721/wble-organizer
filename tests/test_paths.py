from pathlib import Path
from unittest.mock import patch

import pytest

from wble_organizer.models import (
    CATEGORIES,
    AnnotationConflict,
    Course,
    ExtractSummary,
    FileLockedError,
    HistoryCommit,
    LibraryFile,
    ManifestEntry,
    PdfMergeResult,
    SessionExpiredError,
    SyncConflict,
    SyncResult,
    WbleResource,
)
from wble_organizer.paths import (
    atomic_write_bytes,
    clamp_filename_for_root,
    disambiguate_path,
    ensure_study_path_within_root,
    ensure_within_root,
    sanitize_filename,
    sha256_file,
    validate_windows_segment,
)


def test_sanitize_filename_strips_windows_illegal_and_reserved():
    assert sanitize_filename('Topic 1: Intro? <a/b>*|"c"') == "Topic 1 Intro abc"
    assert sanitize_filename("CON.pdf").startswith("_CON")
    assert sanitize_filename("  trailing.  ") == "trailing"
    assert len(sanitize_filename("a" * 200 + ".pdf", max_len=120)) <= 120


def test_sanitize_filename_preserves_extension_and_handles_edge_cases():
    truncated = sanitize_filename("a" * 200 + ".pdf", max_len=120)
    assert len(truncated) == 120
    assert truncated.endswith(".pdf")

    assert sanitize_filename("lpt9.txt") == "_lpt9.txt"
    assert sanitize_filename("aux") == "_aux"
    assert sanitize_filename("   ...  ") == "unnamed"
    assert sanitize_filename("hello\x00\x1fworld.txt") == "helloworld.txt"


def test_ensure_within_root_blocks_traversal(tmp_path: Path):
    inside = ensure_within_root(tmp_path, tmp_path / "UECM1723" / "Lecture" / "a.pdf")
    assert inside.is_relative_to(tmp_path.resolve())
    with pytest.raises(ValueError):
        ensure_within_root(tmp_path, tmp_path / ".." / "escape.pdf")


def test_disambiguate_path_appends_module_id(tmp_path: Path):
    p = tmp_path / "Question.pdf"
    p.write_bytes(b"first")
    alt = disambiguate_path(p, "380999")
    assert alt.name == "Question (m380999).pdf"


def test_atomic_write_and_sha256(tmp_path: Path):
    p = tmp_path / "sub" / "doc.pdf"
    atomic_write_bytes(p, b"hello pdf")
    assert p.read_bytes() == b"hello pdf"
    assert len(sha256_file(p)) == 64


def test_atomic_write_raises_file_locked_error_on_permission_error(tmp_path: Path):
    p = tmp_path / "locked.pdf"
    with patch("wble_organizer.paths.os.replace", side_effect=PermissionError("locked")):
        with pytest.raises(FileLockedError) as exc_info:
            atomic_write_bytes(p, b"new content")
    assert exc_info.value.path == p
    leftover_temps = [f for f in tmp_path.iterdir() if f.name != "locked.pdf"]
    assert leftover_temps == []


def test_manifest_key_and_categories():
    assert CATEGORIES == ("Lecture", "Tutorial", "Practical", "Assignment", "Test", "Others")
    assert ManifestEntry.make_key("380122") == "380122::"
    assert ManifestEntry.make_key("380122", "sub/a.pdf") == "380122::sub/a.pdf"


def test_models_round_trip_serialization():
    course = Course(
        course_id="12345",
        raw_title="UECM1723 Mathematical Techniques",
        folder_name="UECM1723 Mathematical Techniques",
        enabled=True,
    )
    assert Course.from_dict(course.to_dict()) == course

    resource = WbleResource(
        module_id="380122",
        course_id="12345",
        title="Chapter 1",
        url="https://wble.utar.edu.my/mod/resource/view.php?id=380122",
        icon_name="pdf",
        type_hint="resource",
        section_index=1,
        section_label="Week 1",
    )
    assert WbleResource.from_dict(resource.to_dict()) == resource

    entry = ManifestEntry(
        key=ManifestEntry.make_key("380122"),
        module_id="380122",
        sub_path="",
        course_id="12345",
        title="Chapter 1",
        source_url="https://wble.utar.edu.my/mod/resource/view.php?id=380122",
        remote_etag='"abc"',
        last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        original_sha256="0" * 64,
        category="Lecture",
        relative_path="UECM1723/Lecture/Chapter 1.pdf",
        confidence="high",
        user_moved=False,
        deleted=False,
        deleted_at=None,
        updated_at="2026-12-16T00:00:00Z",
        updated_badge=True,
    )
    assert ManifestEntry.from_dict(entry.to_dict()) == entry

    lib_file = LibraryFile(
        relative_path="UECM1723/Lecture/Chapter 1.pdf",
        course_folder="UECM1723",
        category="Lecture",
        filename="Chapter 1.pdf",
        is_wble=True,
        manifest_key="380122::",
        confidence="high",
        updated_badge=False,
        size_bytes=1024,
    )
    assert LibraryFile.from_dict(lib_file.to_dict()) == lib_file

    summary = ExtractSummary(
        course_id="12345",
        downloaded=1,
        skipped=2,
        updated_replaced=0,
        updated_conflicts=0,
        new_files=["UECM1723/Lecture/Chapter 1.pdf"],
        warnings=[],
    )
    assert ExtractSummary.from_dict(summary.to_dict()) == summary

    conflict = AnnotationConflict(
        conflict_id="c1",
        page_index=0,
        kind="overlap",
        subtype="Highlight",
        local_summary="Yellow highlight",
        remote_summary="Blue highlight",
        default_choice="keep_local",
    )
    merge_res = PdfMergeResult(
        base_diverged=False,
        auto_merged_count=1,
        conflicts=[conflict],
        merged_page_annots={0: [{"subtype": "/Highlight"}]},
    )
    assert PdfMergeResult.from_dict(merge_res.to_dict()) == merge_res

    sync_conflict = SyncConflict(
        path="UECM1723/Lecture/Chapter 1.pdf",
        kind="pdf_annotation",
        message="Conflict on page 1",
        pdf_result=merge_res,
    )
    sync_res = SyncResult(
        committed=True,
        pushed=False,
        offline=True,
        auto_merged_pdfs=[],
        conflicts=[sync_conflict],
        oversized_warnings=[],
        message="Offline commit succeeded",
    )
    assert SyncResult.from_dict(sync_res.to_dict()) == sync_res

    commit = HistoryCommit(
        sha="abc1234",
        timestamp="2026-12-16T00:00:00Z",
        message="sync",
        files=["UECM1723/Lecture/Chapter 1.pdf"],
    )
    assert HistoryCommit.from_dict(commit.to_dict()) == commit

    err = FileLockedError(Path("locked.pdf"))
    assert err.path == Path("locked.pdf")
    assert isinstance(SessionExpiredError("expired"), Exception)


def test_ensure_within_root_and_study_path_guards(tmp_path: Path):
    # Drive-relative and rooted-relative paths must be rejected
    for bad in ("C:escape.pdf", "d:sub/escape.pdf", "\\escape.pdf", "/escape.pdf"):
        with pytest.raises(ValueError):
            ensure_within_root(tmp_path, Path(bad))

    # Study path guard blocks root, internal dirs, and .gitignore case-insensitively
    ok = ensure_study_path_within_root(tmp_path, "UECM1723/Lecture/Notes.pdf")
    assert ok == (tmp_path / "UECM1723" / "Lecture" / "Notes.pdf").resolve()

    for blocked in (
        "",
        "   ",
        ".",
        tmp_path,
        ".git",
        ".GIT/config",
        ".wble-organizer/manifest.json",
        "UECM1723/.WBLE-ORGANIZER/secret",
        ".gitignore",
        ".GITIGNORE",
    ):
        with pytest.raises(ValueError):
            ensure_study_path_within_root(tmp_path, blocked)


def test_clamp_filename_for_root_and_validate_windows_segment(tmp_path: Path):
    parent = tmp_path / "UECM1723" / "Lecture"
    parent.mkdir(parents=True)
    long_name = ("A" * 200) + ".pdf"
    max_total = len(str(parent.resolve())) + 1 + 30
    clamped = clamp_filename_for_root(tmp_path, parent, long_name, max_total_len=max_total)
    assert len(str(parent.resolve())) + 1 + len(clamped) <= max_total
    assert clamped.endswith(".pdf")

    assert clamp_filename_for_root(tmp_path, parent, "Short.pdf", max_total_len=max_total) == "Short.pdf"

    with pytest.raises(ValueError):
        clamp_filename_for_root(tmp_path, parent, "a.pdf", max_total_len=len(str(parent.resolve())) + 1)

    assert validate_windows_segment("Week 1") == "Week 1"
    for bad_seg in ("", ".", "..", "CON", "nul.txt", "COM1", "bad:name", "dot.", ".git", ".WBLE-ORGANIZER"):
        with pytest.raises(ValueError):
            validate_windows_segment(bad_seg)
