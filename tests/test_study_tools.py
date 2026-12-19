"""Tests for the 6 Study Power features: cohort filter, highlight migration, notices/teams/ICS, PDF search, revision summary, and UTAR timetable."""

from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import subprocess

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

from wble_organizer.git_sync import (
    _auto_resolve_course_intel_conflict,
    _auto_resolve_courses_conflict,
    _auto_resolve_timetable_conflict,
    init_library_repo,
)
from wble_organizer.manifest import COURSES_REL_PATH, save_courses
from wble_organizer.models import Course, FileLockedError, SessionExpiredError
from wble_organizer.pdf_merger import migrate_pdf_annotations
from wble_organizer.portal_timetable import (
    AUTH_SLIP_URL,
    CLASS_TIMETABLE_URL,
    EXAM_TIMETABLE_INDEX_URL,
    EXAM_TIMETABLE_URL,
    TIMETABLE_REL_PATH,
    build_timetable_ics_events,
    download_exam_auth_slip,
    extract_auth_slip_statement_url,
    fetch_portal_timetables,
    parse_class_timetable_html,
    parse_exam_timetable_html,
    save_timetable,
)
from wble_organizer.study_tools import (
    COURSE_INTEL_REL_PATH,
    build_deadlines_ics_events,
    export_course_revision_summary,
    generate_ics_content,
    parse_course_intel,
    save_course_intel,
    search_pdf_library,
)
from wble_organizer.wble_extractor import _should_skip_by_cohort, extract_course


def _make_text_pdf_bytes(pages_text: list[str]) -> bytes:
    """Create a real multi-page PDF with extractable Helvetica text using pypdf."""
    writer = PdfWriter()
    for text in pages_text:
        page = writer.add_blank_page(width=612, height=792)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        resources = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            }
        )
        page[NameObject("/Resources")] = resources
        safe_text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_data = f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET".encode("latin-1", errors="replace")
        stream = StreamObject()
        stream._data = stream_data
        stream_ref = writer._add_object(stream)
        page[NameObject("/Contents")] = stream_ref
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _add_annot_to_pdf(
    pdf_bytes: bytes,
    page_index: int,
    *,
    subtype: str = "/Text",
    contents: str = "My sticky note",
    rect: tuple[float, float, float, float] = (70, 700, 120, 740),
    with_popup: bool = False,
) -> bytes:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter(clone_from=reader)
    page = writer.pages[page_index]
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject(subtype),
            NameObject("/Rect"): ArrayObject([FloatObject(v) for v in rect]),
            NameObject("/Contents"): TextStringObject(contents),
            NameObject("/T"): TextStringObject("Student"),
            NameObject("/P"): page.indirect_reference,
        }
    )
    if subtype == "/Highlight":
        x0, y0, x1, y1 = rect
        annot[NameObject("/QuadPoints")] = ArrayObject(
            [FloatObject(v) for v in (x0, y1, x1, y1, x0, y0, x1, y0)]
        )
        annot[NameObject("/C")] = ArrayObject([FloatObject(1.0), FloatObject(1.0), FloatObject(0.0)])
    annot_ref = writer._add_object(annot)
    annots = list(page.get("/Annots") or [])
    annots.append(annot_ref)

    if with_popup:
        popup = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Popup"),
                NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (200, 680, 360, 760)]),
                NameObject("/Parent"): annot_ref,
                NameObject("/P"): page.indirect_reference,
                NameObject("/Contents"): TextStringObject(contents),
            }
        )
        popup_ref = writer._add_object(popup)
        annot[NameObject("/Popup")] = popup_ref
        annots.append(popup_ref)

    page[NameObject("/Annots")] = ArrayObject(annots)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )


# ---------------------------------------------------------------------------
# Feature 6: Combined-Course Cohort Filter
# ---------------------------------------------------------------------------


def test_cohort_filter_and_backwards_compat() -> None:
    legacy = Course.from_dict(
        {"course_id": "16240", "raw_title": "UECM1723 / UECM1733 Math Tech", "folder_name": "Math", "enabled": True}
    )
    assert legacy.preferred_code == ""
    assert _should_skip_by_cohort(legacy, "UECM1733 Syllabus") == (False, None)

    eng = Course("16240", "UECM1723 / UECM1733 Mathematical Techniques", "UECM1723 Math", True, preferred_code="UECM1723")
    assert _should_skip_by_cohort(eng, "UECM1733 Syllabus")[0] is True
    assert _should_skip_by_cohort(eng, "OBE slides - Physics (UECM1733)")[0] is True
    assert _should_skip_by_cohort(eng, "UECM1723 Syllabus")[0] is False
    assert _should_skip_by_cohort(eng, "Topic 3 Z-Transform")[0] is False
    assert _should_skip_by_cohort(eng, "UECM1723 / UECM1733 Combined Briefing")[0] is False


def test_extract_course_skips_other_cohort_and_captures_intel(tmp_path: Path) -> None:
    course_html = """
    <html><body>
      <a href="https://ewble-sl.utar.edu.my/login/logout.php">Logout</a>
      <table>
        <tr id="section-1"><td>
          <ul>
            <li class="activity label">
              Dear students, MS Teams code: abc1234. Test (20%) on 23 November 2026, 6.30pm - 7.45pm. Venue: KB206.
            </li>
            <li class="activity resource" id="module-101">
              <a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=101">UECM1723 Syllabus</a>
            </li>
            <li class="activity resource" id="module-102">
              <a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=102">UECM1733 Syllabus</a>
            </li>
          </ul>
        </td></tr>
      </table>
    </body></html>
    """
    requested: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        requested.append(u)
        if "course/view.php" in u:
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "id=101" in u:
            return httpx.Response(200, content=b"%PDF-1.4 eng", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Should not have downloaded foreign cohort URL: {u}")

    course = Course("16240", "UECM1723 / UECM1733 Math Tech", "Math", True, preferred_code="UECM1723")
    entries: dict = {}
    intel: dict = {}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        summary = extract_course(client, course, tmp_path, entries, out_intel=intel)

    assert summary.downloaded == 1
    assert summary.skipped == 1
    assert not any("id=102" in u for u in requested)
    assert intel["16240"]["teams_codes"] == ["abc1234"]
    assert intel["16240"]["notices"][0]["date_iso"] == "2026-11-23"


def test_courses_json_merge_preserves_preferred_code(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_library_repo(repo)
    _git(repo, "config", "user.email", "test@local")
    _git(repo, "config", "user.name", "Test")
    save_courses(repo, [Course("1", "UECM1723 / UECM1733 Math", "Math", True, preferred_code="")])
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    _git(repo, "checkout", "-b", "other")
    save_courses(repo, [Course("1", "UECM1723 / UECM1733 Math", "Math", False, preferred_code="UECM1723")])
    _git(repo, "add", COURSES_REL_PATH)
    _git(repo, "commit", "-m", "remote sets preferred code")

    _git(repo, "checkout", "main")
    save_courses(repo, [Course("1", "UECM1723 / UECM1733 Math", "Math Renamed", True, preferred_code="")])
    _git(repo, "add", COURSES_REL_PATH)
    _git(repo, "commit", "-m", "local renames folder")

    merge_proc = subprocess.run(["git", "merge", "other"], cwd=str(repo), capture_output=True, text=True)
    assert merge_proc.returncode != 0
    _auto_resolve_courses_conflict(repo)
    merged = json.loads((repo / COURSES_REL_PATH).read_text(encoding="utf-8"))[0]
    assert merged["folder_name"] == "Math Renamed"
    assert merged["enabled"] is False
    assert merged["preferred_code"] == "UECM1723"


# ---------------------------------------------------------------------------
# Feature 1: Migrate Highlights to Updated Slides
# ---------------------------------------------------------------------------


def test_migrate_pdf_annotations_shifted_pages_and_dedupe(tmp_path: Path) -> None:
    src_base = _make_text_pdf_bytes(
        [
            "Lecture 2 Matrices Introduction eigenvalues eigenvectors determinant",
            "Topic 3 Z-Transform Region of Convergence poles zeros",
            "Unique old deleted slide zebra platypus quantum banana",
        ]
    )
    src_bytes = _add_annot_to_pdf(src_base, 1, subtype="/Highlight", contents="Remember ROC rule", with_popup=True)
    src_bytes = _add_annot_to_pdf(src_bytes, 2, subtype="/Text", contents="Old slide note")

    dst_bytes = _make_text_pdf_bytes(
        [
            "Lecture 2 Matrices Introduction eigenvalues eigenvectors determinant",
            "NEW INSERTED COVER SLIDE errata update notice 2026",
            "Topic 3 Z-Transform Region of Convergence poles zeros",
        ]
    )
    src_pdf = tmp_path / "Topic3.pdf"
    dst_pdf = tmp_path / "Topic3 Updated.pdf"
    backup_dir = tmp_path / "backups"
    src_pdf.write_bytes(src_bytes)
    dst_pdf.write_bytes(dst_bytes)

    preview = migrate_pdf_annotations(src_pdf, dst_pdf, backup_dir, dry_run=True)
    assert preview["dry_run"] is True
    assert preview["copied_count"] == 1
    assert len(preview["unmatched_pages"]) == 1
    assert preview["unmatched_pages"][0]["source_page"] == 3
    assert preview["matched_pages"][0]["source_page"] == 2
    assert preview["matched_pages"][0]["target_page"] == 3
    assert not backup_dir.exists()

    applied = migrate_pdf_annotations(src_pdf, dst_pdf, backup_dir, dry_run=False)
    assert applied["copied_count"] == 1
    assert applied["backup_path"] is not None
    assert Path(applied["backup_path"]).is_file()

    # Verify target page 3 (index 2) got the highlight + popup
    dst_reader = PdfReader(str(dst_pdf))
    annots = dst_reader.pages[2].get("/Annots") or []
    contents = [str(a.get_object().get("/Contents") or "") for a in annots]
    assert "Remember ROC rule" in contents

    # Re-running skips duplicates cleanly
    rerun = migrate_pdf_annotations(src_pdf, dst_pdf, backup_dir, dry_run=False)
    assert rerun["copied_count"] == 0
    assert rerun["skipped_duplicate_count"] == 1


# ---------------------------------------------------------------------------
# Feature 2: Notices, Deadlines & MS Teams Codes + ICS + Git auto-resolve
# ---------------------------------------------------------------------------


def test_parse_course_intel_and_ics() -> None:
    html = """
    <html><body><table>
      <tr id="section-1"><td><ul>
        <li class="activity label">
          MS Teams Code: bdd536x
        </li>
        <li class="activity label">
          Notice 1: Cancellation and Replacement Lecture (week 1)
          Dear students, the lecture on 26 Oct 2026 will be cancelled.
          The replacement lecture will be conducted as follows:
          Date: 29 October 2026 (Thursday, week 1)
          Time: 1.00pm - 4.00pm
          Venue: KB213
        </li>
        <li class="activity assignment" id="module-99">
          <a href="mod/assignment/view.php?id=99">Submission of assignment due at 5pm on 27 November 2026<span class="accesshide"> Assignment</span></a>
        </li>
      </ul></td></tr>
    </table></body></html>
    """
    intel = parse_course_intel(html, "10", "UEME4253", "UEME4253 Project Management")
    assert intel["teams_codes"] == ["bdd536x"]
    repl = [n for n in intel["notices"] if n["kind"] == "replacement"][0]
    assert repl["date_iso"] == "2026-10-29"
    assert repl["start_time"] == "13:00"
    assert repl["end_time"] == "16:00"
    assert "KB213" in repl["venue"]

    asgn = [n for n in intel["notices"] if n["kind"] == "assignment"][0]
    assert asgn["date_iso"] == "2026-11-27"
    assert asgn["start_time"] == "17:00"

    events = build_deadlines_ics_events({"10": intel})
    ics = generate_ics_content(events)
    assert "BEGIN:VCALENDAR\r\n" in ics
    assert "DTSTART:20261029T130000\r\n" in ics
    assert "LOCATION:KB213\r\n" in ics
    assert "END:VCALENDAR\r\n" in ics


def test_parse_course_intel_on_real_local_wble_fixtures() -> None:
    root = Path(__file__).resolve().parent.parent
    uecm = list(root.glob("Course_ UECM1723*.html"))
    ueme = list(root.glob("Course_ UEME4253*.html"))
    if not uecm or not ueme:
        pytest.skip("Local WBLE HTML fixtures not present")

    uecm_intel = parse_course_intel(uecm[0].read_text(encoding="utf-8", errors="replace"), "16240", "UECM1723", "UECM1723 Math")
    assert "5d50o7r" in uecm_intel["teams_codes"]
    assert any(n["date_iso"] == "2026-11-23" for n in uecm_intel["notices"])
    assert any(n["date_iso"] == "2026-10-29" and "KB213" in n["venue"] for n in uecm_intel["notices"])

    ueme_intel = parse_course_intel(ueme[0].read_text(encoding="utf-8", errors="replace"), "16241", "UEME4253", "UEME4253 PM")
    assert "bdd536x" in ueme_intel["teams_codes"]
    assert any(n["date_iso"] == "2026-11-27" and n["kind"] == "assignment" for n in ueme_intel["notices"])


# ---------------------------------------------------------------------------
# Feature 3: Search Inside PDFs & Notes
# ---------------------------------------------------------------------------


def test_search_pdf_library_text_notes_incremental_and_special_chars(tmp_path: Path) -> None:
    lib = tmp_path / "Lib"
    lec_dir = lib / "UECM1723" / "Lecture"
    lec_dir.mkdir(parents=True)
    raw = _make_text_pdf_bytes(["Intro to Matrices", "Fourier Transform and Convolution"])
    raw = _add_annot_to_pdf(raw, 1, subtype="/Text", contents="Exam tip: memorize Z-Transform table!")
    pdf_path = lec_dir / "Topic4.pdf"
    pdf_path.write_bytes(raw)

    res_text = search_pdf_library(lib, "Fourier")
    assert res_text["stats"]["indexed_files"] == 1
    assert any(r["page_num"] == 2 and r["source_kind"] == "text" for r in res_text["results"])

    res_note = search_pdf_library(lib, "memorize Z-Transform", notes_only=True)
    assert len(res_note["results"]) == 1
    assert res_note["results"][0]["source_kind"] == "note"
    assert res_note["results"][0]["page_num"] == 2
    assert "<" not in res_note["results"][0]["snippet"]

    # Special FTS5 characters must not crash
    safe = search_pdf_library(lib, 'Fourier" AND (OR* : )')
    assert safe["ok"] is True

    # Removing file cleans index incrementally
    pdf_path.unlink()
    after_del = search_pdf_library(lib, "Fourier")
    assert after_del["stats"]["removed_files"] == 1
    assert after_del["results"] == []


# ---------------------------------------------------------------------------
# Feature 4: Revision Summary Export
# ---------------------------------------------------------------------------


def test_export_course_revision_summary_md_and_escaped_html(tmp_path: Path) -> None:
    lib = tmp_path / "Lib"
    lec_dir = lib / "UECM1723" / "Lecture"
    lec_dir.mkdir(parents=True)
    raw = _make_text_pdf_bytes(["Eigenvalues determine stability"])
    raw = _add_annot_to_pdf(raw, 0, subtype="/Highlight", contents="Check <script>alert(1)</script> sign!", rect=(70, 710, 260, 735))
    (lec_dir / "Topic2.pdf").write_bytes(raw)

    md_res = export_course_revision_summary(lib, "UECM1723", "md")
    assert md_res["ok"] is True
    assert md_res["annotation_count"] == 1
    md_text = (lib / md_res["relative_path"]).read_text(encoding="utf-8")
    assert "Topic2.pdf" in md_text
    assert "Check <script>alert(1)</script> sign!" in md_text

    html_res = export_course_revision_summary(lib, "UECM1723", "html")
    html_text = (lib / html_res["relative_path"]).read_text(encoding="utf-8")
    assert "Content-Security-Policy" in html_text
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text


# ---------------------------------------------------------------------------
# Feature 5: UTAR Class & Final Exam Timetable Pull + Git auto-resolve
# ---------------------------------------------------------------------------


def test_timetable_parsers_frameset_and_ics() -> None:
    row_html = """
    <html><body><table>
      <tr><th>Day</th><th>Time</th><th>Course Code</th><th>Type</th><th>Venue</th><th>Weeks</th></tr>
      <tr><td>Mon</td><td>08:00 AM - 10:00 AM</td><td>UECM1723 Mathematical Tech</td><td>L</td><td>KB213</td><td>1-14</td></tr>
    </table></body></html>
    """
    classes = parse_class_timetable_html(row_html)
    assert len(classes) == 1
    assert classes[0]["day"] == "Monday"
    assert classes[0]["start_time"] == "08:00"
    assert classes[0]["end_time"] == "10:00"
    assert classes[0]["session_type"] == "Lecture"
    assert classes[0]["venue"] == "KB213"

    grid_html = """
    <html><body><table>
      <tr><th>Day</th><th>08:00 AM - 09:00 AM</th><th>09:00 AM - 10:00 AM</th><th>10:00 AM - 11:00 AM</th></tr>
      <tr><td>Wednesday</td><td></td><td colspan="2">UEME4253 (T) KB301</td></tr>
    </table></body></html>
    """
    grid_classes = parse_class_timetable_html(grid_html)
    assert len(grid_classes) == 1
    assert grid_classes[0]["course_code"] == "UEME4253"
    assert grid_classes[0]["start_time"] == "09:00"
    assert grid_classes[0]["end_time"] == "11:00"
    assert grid_classes[0]["session_type"] == "Tutorial"

    exam_html = """
    <html><body><table>
      <tr><th>Date</th><th>Time</th><th>Unit</th><th>Description</th><th>Venue</th><th>Seat</th></tr>
      <tr><td>18/01/2027</td><td>09:00 AM - 11:00 AM</td><td>UECM1723</td><td>Math Tech</td><td>DEWAN TUN DR LING</td><td>A12</td></tr>
    </table></body></html>
    """
    exams = parse_exam_timetable_html(exam_html)
    assert len(exams) == 1
    assert exams[0]["date_iso"] == "2027-01-18"
    assert exams[0]["seat"] == "A12"

    ics_events = build_timetable_ics_events(
        {"classes": classes, "exams": exams},
        anchor_date=datetime(2026, 12, 14),
    )
    ics = generate_ics_content(ics_events)
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=14\r\n" in ics
    assert "DTSTART:20270118T090000\r\n" in ics


def test_fetch_portal_timetables_follows_frame_and_detects_expiry() -> None:
    frameset = """
    <html><frameset>
      <frame name="menu" src="menu.jsp">
      <frame name="main" src="timetableContent.jsp">
    </frameset></html>
    """
    content = """
    <html><body><table>
      <tr><th>Day</th><th>Time</th><th>Course</th><th>Venue</th></tr>
      <tr><td>Tue</td><td>10:00 AM - 12:00 PM</td><td>UECM1723</td><td>KB206</td></tr>
    </table></body></html>
    """

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == CLASS_TIMETABLE_URL:
            return httpx.Response(200, text=frameset)
        if "timetableContent.jsp" in u:
            return httpx.Response(200, text=content)
        if u == EXAM_TIMETABLE_URL:
            return httpx.Response(200, text="<html><body><p>No exam released</p></body></html>")
        if u == EXAM_TIMETABLE_INDEX_URL:
            return httpx.Response(200, text="<html><body><p>Not open yet</p></body></html>")
        if u == AUTH_SLIP_URL:
            return httpx.Response(200, text="<html><body><p>No record</p></body></html>")
        raise AssertionError(f"Unexpected URL: {u}")

    assert EXAM_TIMETABLE_URL == "https://portal.utar.edu.my/stuIntranet/examination/examTimetable/examTimetableView.jsp?status=M"

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        data = fetch_portal_timetables(client)
    assert len(data["classes"]) == 1
    assert data["exams"] == []
    assert data["warnings"]

    def expired_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='<html><body><input type="password" name="reqPassword"></body></html>')

    with httpx.Client(transport=httpx.MockTransport(expired_handler)) as client:
        with pytest.raises(SessionExpiredError):
            fetch_portal_timetables(client)


def test_locked_class_timetable_and_exam_fallbacks() -> None:
    auth_html_with_exam = """
    <html><body><table>
      <tr><th>Date</th><th>Time</th><th>Unit</th><th>Description</th><th>Venue</th><th>Seat</th></tr>
      <tr><td>20/01/2027</td><td>02:00 PM - 04:00 PM</td><td>UECM1723</td><td>Math Tech</td><td>KB206</td><td>B05</td></tr>
    </table></body></html>
    """

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == CLASS_TIMETABLE_URL:
            return httpx.Response(200, text="<html><body><p>Timetable is currently not available yet.</p></body></html>")
        if u == EXAM_TIMETABLE_URL:
            return httpx.Response(200, text="<html><body><p>Empty</p></body></html>")
        if u == EXAM_TIMETABLE_INDEX_URL:
            return httpx.Response(200, text="<html><body><p>Empty index</p></body></html>")
        if u == AUTH_SLIP_URL:
            return httpx.Response(200, text=auth_html_with_exam)
        raise AssertionError(f"Unexpected URL: {u}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        data = fetch_portal_timetables(client)
    assert data["classes"] == []
    assert any("locked or not yet released" in w for w in data["warnings"])
    assert len(data["exams"]) == 1
    assert data["exams"][0]["date_iso"] == "2027-01-20"
    assert data["exams"][0]["seat"] == "B05"


def test_extract_and_download_exam_auth_slip(tmp_path: Path) -> None:
    expected = (
        "https://portal.utar.edu.my/stuIntranet/examination/authorizationSlip/"
        "getStatement.jsp?fkey=AAA&fkey2=BBB&fkey3=CCC"
    )
    assert extract_auth_slip_statement_url(
        '<a href="getStatement.jsp?fkey=AAA&amp;fkey2=BBB&amp;fkey3=CCC">Slip</a>'
    ) == expected
    assert extract_auth_slip_statement_url(
        '<iframe src="getStatement.jsp?fkey=AAA&amp;fkey2=BBB&amp;fkey3=CCC"></iframe>'
    ) == expected
    assert extract_auth_slip_statement_url(
        '<form action="getStatement.jsp"><input name="fkey" value="AAA">'
        '<input name="fkey2" value="BBB"><input name="fkey3" value="CCC"></form>'
    ) == expected
    assert extract_auth_slip_statement_url(
        "<script>window.open('getStatement.jsp?fkey=AAA&fkey2=BBB&fkey3=CCC');</script>"
    ) == expected
    # Refuse non-portal host
    assert extract_auth_slip_statement_url(
        '<a href="https://evil.example/getStatement.jsp?fkey=AAA">Bad</a>'
    ) is None

    def pdf_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == AUTH_SLIP_URL:
            return httpx.Response(200, text='<a href="getStatement.jsp?fkey=AAA&amp;fkey2=BBB&amp;fkey3=CCC">View</a>')
        if "getStatement.jsp" in u:
            return httpx.Response(200, content=b"%PDF-1.4 auth slip", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Unexpected URL: {u}")

    with httpx.Client(transport=httpx.MockTransport(pdf_handler)) as client:
        res_pdf = download_exam_auth_slip(client, tmp_path)
    assert res_pdf["ok"] is True
    assert res_pdf["format"] == "pdf"
    assert res_pdf["relative_path"] == "UTAR Exams/Exam Authorization Slip.pdf"
    assert (tmp_path / res_pdf["relative_path"]).read_bytes() == b"%PDF-1.4 auth slip"
    assert "fkey=" not in json.dumps(res_pdf)

    def html_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == AUTH_SLIP_URL:
            return httpx.Response(200, text="<script>open('getStatement.jsp?fkey=AAA&fkey2=BBB&fkey3=CCC');</script>")
        if "getStatement.jsp" in u:
            return httpx.Response(
                200,
                text="<html><head><title>Slip</title></head><body onload='evil()'><script>alert(1)</script><p>Seat A1</p></body></html>",
                headers={"content-type": "text/html"},
            )
        raise AssertionError(f"Unexpected URL: {u}")

    with httpx.Client(transport=httpx.MockTransport(html_handler)) as client:
        res_html = download_exam_auth_slip(client, tmp_path)
    assert res_html["ok"] is True
    assert res_html["format"] == "html"
    saved_html = (tmp_path / res_html["relative_path"]).read_text(encoding="utf-8")
    assert "Content-Security-Policy" in saved_html
    assert "<script" not in saved_html.lower()
    assert "onload=" not in saved_html.lower()
    assert "Seat A1" in saved_html

    def empty_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><p>Not available yet</p></body></html>")

    with httpx.Client(transport=httpx.MockTransport(empty_handler)) as client:
        res_empty = download_exam_auth_slip(client, tmp_path)
    assert res_empty["ok"] is False

    def expired_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='<html><body><input type="password" name="reqPassword"></body></html>')

    with httpx.Client(transport=httpx.MockTransport(expired_handler)) as client:
        with pytest.raises(SessionExpiredError):
            download_exam_auth_slip(client, tmp_path)


def test_git_sync_auto_resolves_course_intel_and_timetable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_library_repo(repo)
    _git(repo, "config", "user.email", "test@local")
    _git(repo, "config", "user.name", "Test")
    save_course_intel(repo, {"1": {"course_id": "1", "updated_at": "2026-01-01T00:00:00Z", "teams_codes": ["old111"], "notices": []}})
    save_timetable(repo, {"fetched_at": "2026-01-01T00:00:00Z", "classes": [], "exams": [], "warnings": []})
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    _git(repo, "checkout", "-b", "other")
    save_course_intel(repo, {"1": {"course_id": "1", "updated_at": "2026-01-03T00:00:00Z", "teams_codes": ["new999"], "notices": []}})
    save_timetable(repo, {"fetched_at": "2026-01-03T00:00:00Z", "classes": [{"course_code": "UECM1723"}], "exams": [], "warnings": []})
    _git(repo, "add", COURSE_INTEL_REL_PATH, TIMETABLE_REL_PATH)
    _git(repo, "commit", "-m", "remote newer")

    _git(repo, "checkout", "main")
    save_course_intel(repo, {"1": {"course_id": "1", "updated_at": "2026-01-02T00:00:00Z", "teams_codes": ["mid222"], "notices": []}})
    save_timetable(repo, {"fetched_at": "2026-01-02T00:00:00Z", "classes": [], "exams": [], "warnings": []})
    _git(repo, "add", COURSE_INTEL_REL_PATH, TIMETABLE_REL_PATH)
    _git(repo, "commit", "-m", "local older")

    proc = subprocess.run(["git", "merge", "other"], cwd=str(repo), capture_output=True, text=True)
    assert proc.returncode != 0
    _auto_resolve_course_intel_conflict(repo)
    _auto_resolve_timetable_conflict(repo)

    intel_after = json.loads((repo / COURSE_INTEL_REL_PATH).read_text(encoding="utf-8"))
    tt_after = json.loads((repo / TIMETABLE_REL_PATH).read_text(encoding="utf-8"))
    assert intel_after["1"]["teams_codes"] == ["new999"]
    assert tt_after["classes"][0]["course_code"] == "UECM1723"


def test_nested_exam_table_rowspan_and_utar_time_formats() -> None:
    nested_html = """
    <html><body>
      <table class="outer-layout">
        <tr><td>
          <table class="inner-exam">
            <tr><th colspan="6">Final Examination Timetable</th></tr>
            <tr><th>Date</th><th>Time</th><th>Course Code</th><th>Title</th><th>Venue</th><th>Seat</th></tr>
            <tr>
              <td rowspan="2">19/12/2026</td>
              <td rowspan="2">9.00 a.m. - 11.30 a.m.</td>
              <td>UALB1003</td>
              <td>Intro to Law</td>
              <td>DEWAN TUN DR LING</td>
              <td>C12</td>
            </tr>
            <tr>
              <td>UALF1003</td>
              <td>Intro to Finance</td>
              <td>DEWAN TUN DR LING</td>
              <td>C14</td>
            </tr>
            <tr>
              <td>21/12/2026</td>
              <td>2.00 p.m.</td>
              <td>UEEA1243</td>
              <td>Circuits</td>
              <td>KB HALL</td>
              <td>D03</td>
            </tr>
            <tr>
              <td>22/12/2026</td>
              <td>0900 - 1130</td>
              <td>UEEA2543</td>
              <td>Signals</td>
              <td>KB213</td>
              <td>E01</td>
            </tr>
            <tr>
              <td>23/12/2026</td>
              <td>9am - 11am</td>
              <td>UECM1723</td>
              <td>Math Tech</td>
              <td>KB206</td>
              <td>A05</td>
            </tr>
            <tr>
              <td>24/12/2026</td>
              <td>Morning</td>
              <td>UEME4253</td>
              <td>Project Mgmt</td>
              <td>KB209</td>
              <td>B09</td>
            </tr>
          </table>
        </td></tr>
      </table>
    </body></html>
    """
    exams = parse_exam_timetable_html(nested_html)
    assert len(exams) == 6
    by_code = {e["course_code"]: e for e in exams}

    assert by_code["UALB1003"]["date_iso"] == "2026-12-19"
    assert by_code["UALB1003"]["start_time"] == "09:00"
    assert by_code["UALB1003"]["end_time"] == "11:30"
    assert by_code["UALB1003"]["venue"] == "DEWAN TUN DR LING"
    assert by_code["UALB1003"]["seat"] == "C12"

    # Rowspan propagated date and time to the second course row
    assert by_code["UALF1003"]["date_iso"] == "2026-12-19"
    assert by_code["UALF1003"]["start_time"] == "09:00"
    assert by_code["UALF1003"]["end_time"] == "11:30"
    assert by_code["UALF1003"]["seat"] == "C14"

    # Single p.m. time
    assert by_code["UEEA1243"]["start_time"] == "14:00"
    assert by_code["UEEA1243"]["time_raw"] == "2.00 p.m."

    # 4-digit 24-hour range
    assert by_code["UEEA2543"]["start_time"] == "09:00"
    assert by_code["UEEA2543"]["end_time"] == "11:30"

    # Hour-only am range
    assert by_code["UECM1723"]["start_time"] == "09:00"
    assert by_code["UECM1723"]["end_time"] == "11:00"

    # Session label preserved verbatim
    assert by_code["UEME4253"]["time_raw"] == "Morning"
    assert by_code["UEME4253"]["venue"] == "KB209"
    assert by_code["UEME4253"]["seat"] == "B09"


def test_styles_css_uses_only_defined_study_hub_variables() -> None:
    css = (Path(__file__).resolve().parent.parent / "wble_organizer" / "ui" / "styles.css").read_text(encoding="utf-8")
    assert "var(--accent)" not in css
    assert "var(--text-" not in css
    assert ".study-tab.active" in css
    assert "var(--color-primary)" in css
    assert "var(--color-on-primary)" in css


def test_parse_utar_tblexam_multirow_synthetic() -> None:
    html = """
    <html><body>
      <table class="tblexam">
        <tr><td colspan="2">Date</td><td colspan="4">3E</td></tr>
        <tr><td colspan="6"></td></tr>
        <tr><td>14/12/2026</td><td>1400</td><td colspan="2">MPU32193 ENGLISH FOR PROFESSIONAL COMMUNICATIONS</td><td>2 hours</td></tr>
        <tr><td>Monday</td><td></td><td>B3E-1</td><td colspan="2">KA506 (1) U00382EB3EF-U00382EB3EF</td></tr>
        <tr><td colspan="6"></td></tr>
        <tr><td>15/12/2026</td><td>0900</td><td colspan="2">UECM1723 MATHEMATICAL TECHNIQUES FOR ENGINEERING</td><td>2 hours</td></tr>
        <tr><td>Tuesday</td><td></td><td>B3E-95</td><td colspan="2">KA401 (1-60) U00003EB3EF-U00392EB3EF</td></tr>
        <tr><td></td><td></td><td></td><td colspan="2">KA512 (62-96) U00393EB3EF-U00602EB3EF</td></tr>
      </table>
    </body></html>
    """
    exams = parse_exam_timetable_html(html)
    assert len(exams) == 2
    by_code = {e["course_code"]: e for e in exams}

    mpu = by_code["MPU32193"]
    assert mpu["date_iso"] == "2026-12-14"
    assert mpu["start_time"] == "14:00"
    assert mpu["end_time"] == "16:00"
    assert "2:00 PM - 4:00 PM" in mpu["time_raw"]
    assert "2 hours" in mpu["time_raw"]
    assert mpu["course_title"] == "ENGLISH FOR PROFESSIONAL COMMUNICATIONS"
    assert mpu["venue"] == "KA506"
    assert mpu["seat"] == "1"

    uecm = by_code["UECM1723"]
    assert uecm["date_iso"] == "2026-12-15"
    assert uecm["start_time"] == "09:00"
    assert uecm["end_time"] == "11:00"
    assert "9:00 AM - 11:00 AM" in uecm["time_raw"]
    assert uecm["course_title"] == "MATHEMATICAL TECHNIQUES FOR ENGINEERING"
    assert uecm["venue"] == "KA401, KA512"
    assert "KA401: 1-60" in uecm["seat"]
    assert "KA512: 62-96" in uecm["seat"]


def test_parse_real_exam_timetable_html_fixture() -> None:
    fixture = Path(__file__).resolve().parent.parent / "exam timetable.html"
    if not fixture.is_file():
        pytest.skip("Local exam timetable.html fixture not present")
    exams = parse_exam_timetable_html(fixture.read_text(encoding="utf-8", errors="replace"))
    assert len(exams) == 11
    for item in exams:
        assert item["date_iso"]
        assert item["start_time"]
        assert item["end_time"]
        assert item["time_raw"]
        assert item["course_title"]
        assert item["venue"]
        assert item["seat"]
    codes = {e["course_code"] for e in exams}
    assert {"MPU32193", "MPU32013", "UECM1723", "UEME4253"}.issubset(codes)
