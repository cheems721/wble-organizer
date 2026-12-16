from pathlib import Path
import httpx
import pytest

from wble_organizer.models import Course, ManifestEntry, SessionExpiredError
from wble_organizer.wble_extractor import WBLE_HOST, extract_course


def test_external_redirect_saves_url_shortcut_not_html(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-0"><td><ul>'
        '<li class="activity resource" id="module-500">'
        '<a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=500">'
        '<img class="activityicon" src="web.gif"><span>Teams Link<span class="accesshide"> file</span></span>'
        '</a></li></ul></td></tr></table>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "course/view.php" in str(req.url):
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "mod/resource/view.php?id=500" in str(req.url):
            return httpx.Response(302, headers={"location": "https://teams.microsoft.com/l/team/abc"})
        raise AssertionError(f"Must not fetch external host: {req.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    entries: dict[str, ManifestEntry] = {}
    summary = extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, entries)
    assert summary.downloaded == 1
    shortcut = tmp_path / entries["500::"].relative_path
    assert shortcut.suffix == ".url"
    assert "URL=https://teams.microsoft.com/l/team/abc" in shortcut.read_text(encoding="utf-8")


def test_moodle_wrapper_multifile_directory_and_local_edit_preservation(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-501"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=501"><img class="activityicon" src="pdf.gif"><span>Topic 1<span class="accesshide"> PDF document</span></span></a></li>'
        '<li class="activity resource" id="module-502"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=502"><img class="activityicon" src="folder.gif"><span>Lab Files<span class="accesshide"> Resource</span></span></a></li>'
        '</ul></td></tr></table>'
    )
    remote_pdf = {"bytes": b"%PDF-1.4 v1"}

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "course/view.php" in u:
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "view.php?id=501" in u:
            return httpx.Response(
                200,
                text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><iframe src="https://ewble-sl.utar.edu.my/file.php/16240/Topic1.pdf"></iframe>',
                headers={"content-type": "text/html"},
            )
        if "Topic1.pdf" in u:
            return httpx.Response(200, content=remote_pdf["bytes"], headers={"content-type": "application/pdf"})
        if "view.php?id=502" in u:
            return httpx.Response(
                200,
                text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><a href="https://ewble-sl.utar.edu.my/file.php/16240/a.pdf">a.pdf</a><a href="https://ewble-sl.utar.edu.my/file.php/16240/b.pdf">b.pdf</a>',
                headers={"content-type": "text/html"},
            )
        return httpx.Response(200, content=b"%PDF-1.4 dir", headers={"content-type": "application/pdf"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    course = Course("16240", "UECM1723 Math", "UECM1723 Math", True)
    entries: dict[str, ManifestEntry] = {}
    s1 = extract_course(client, course, tmp_path, entries)
    assert s1.downloaded == 3 and "502::a.pdf" in entries and "502::b.pdf" in entries
    # Simulate Edge annotation on Topic1.pdf, then lecturer uploads new bytes
    topic1 = tmp_path / entries["501::"].relative_path
    topic1.write_bytes(b"%PDF-1.4 v1 + my highlights")
    remote_pdf["bytes"] = b"%PDF-1.4 v2 from lecturer"
    s2 = extract_course(client, course, tmp_path, entries)
    assert s2.updated_conflicts == 1
    assert topic1.read_bytes() == b"%PDF-1.4 v1 + my highlights"
    assert any("WBLE Updated" in p.name for p in topic1.parent.glob("*.pdf"))


def test_deleted_entry_is_skipped_and_filename_collision_disambiguates(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-510"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=510"><img class="activityicon" src="pdf.gif"><span>Question<span class="accesshide"> PDF document</span></span></a></li>'
        '<li class="activity resource" id="module-511"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=511"><img class="activityicon" src="pdf.gif"><span>Question<span class="accesshide"> PDF document</span></span></a></li>'
        '</ul></td></tr></table>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "course/view.php" in str(req.url):
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        return httpx.Response(
            200,
            content=b"%PDF-1.4 " + str(req.url).encode(),
            headers={"content-type": "application/pdf", "content-disposition": 'attachment; filename="Question.pdf"'},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    course = Course("16240", "UECM1723 Math", "UECM1723 Math", True)
    entries: dict[str, ManifestEntry] = {}
    extract_course(client, course, tmp_path, entries)
    assert entries["510::"].relative_path.endswith("Question.pdf")
    assert entries["511::"].relative_path.endswith("Question (m511).pdf")
    entries["510::"].deleted = True
    (tmp_path / entries["510::"].relative_path).unlink()
    s2 = extract_course(client, course, tmp_path, entries)
    assert s2.downloaded == 0 and not (tmp_path / entries["510::"].relative_path).exists()


def test_mid_extraction_session_expiry_raises_and_writes_nothing(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-600"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=600"><img class="activityicon" src="pdf.gif"><span>Topic 1<span class="accesshide"> PDF document</span></span></a></li>'
        '</ul></td></tr></table>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "course/view.php" in str(req.url):
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        return httpx.Response(302, headers={"location": "https://ewble-sl.utar.edu.my/login/index.php"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SessionExpiredError):
        extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, {})
    assert list(tmp_path.rglob("*.pdf")) == [] and list(tmp_path.rglob("*.html")) == []


def test_200_login_html_raises_session_expired_without_writes(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-601"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=601"><img class="activityicon" src="pdf.gif"><span>Topic 1</span></a></li>'
        '</ul></td></tr></table>'
    )
    login_html = '<form id="login" action="https://ewble-sl.utar.edu.my/login/index.php"><input type="password" name="password"></form>'

    def handler(req: httpx.Request) -> httpx.Response:
        if "course/view.php" in str(req.url):
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        return httpx.Response(200, text=login_html, headers={"content-type": "text/html"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SessionExpiredError):
        extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, {})
    assert list(tmp_path.rglob("*")) == []


def test_inline_html_resource_saves_cleaned_html_under_others(tmp_path: Path):
    course_html = (
        f'<a href="https://{WBLE_HOST}/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-0"><td><ul>'
        '<li class="activity resource" id="module-700"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=700"><img class="activityicon" src="html.gif"><span>Lecture Schedule<span class="accesshide"> Web page</span></span></a></li>'
        '</ul></td></tr></table>'
    )
    page_html = (
        '<html><head><script>alert(1)</script></head><body>'
        f'<div id="header"><a href="https://{WBLE_HOST}/login/logout.php?sesskey=1">Logout</a></div>'
        '<div id="content"><div class="generalbox"><p>Classes start Week 1.</p></div></div>'
        '</body></html>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "course/view.php" in str(req.url):
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        return httpx.Response(200, text=page_html, headers={"content-type": "text/html"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    entries: dict[str, ManifestEntry] = {}
    summary = extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, entries)
    assert summary.downloaded == 1
    entry = entries["700::"]
    assert entry.category == "Others"
    assert entry.relative_path == "UECM1723 Math/Others/Lecture Schedule.html"
    saved = (tmp_path / entry.relative_path).read_text(encoding="utf-8")
    assert "Classes start Week 1." in saved
    assert "<script>" not in saved


def test_unmodified_local_replacement_etag_304_user_moved_and_updated_sibling(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-800"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=800"><img class="activityicon" src="pdf.gif"><span>Topic 1</span></a></li>'
        '<li class="activity resource" id="module-801"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=801"><img class="activityicon" src="pdf.gif"><span>Topic 1 (Updated)</span></a></li>'
        '</ul></td></tr></table>'
    )
    state = {"bytes_800": b"%PDF-1.4 r1", "etag_800": '"v1"'}
    seen_if_none_match: list[str | None] = []
    progress_msgs: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "course/view.php" in u:
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "id=800" in u:
            inm = req.headers.get("if-none-match")
            seen_if_none_match.append(inm)
            if inm == state["etag_800"]:
                return httpx.Response(304)
            return httpx.Response(
                200,
                content=state["bytes_800"],
                headers={"content-type": "application/pdf", "etag": state["etag_800"], "last-modified": "Mon, 01 Dec 2026 00:00:00 GMT"},
            )
        if "id=801" in u:
            return httpx.Response(200, content=b"%PDF-1.4 sibling", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Unexpected URL: {u}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    course = Course("16240", "UECM1723 Math", "UECM1723 Math", True)
    entries: dict[str, ManifestEntry] = {}

    s1 = extract_course(client, course, tmp_path, entries, on_progress=progress_msgs.append)
    assert s1.downloaded == 2
    assert len(progress_msgs) >= 2
    assert entries["800::"].relative_path == "UECM1723 Math/Lecture/Topic 1.pdf"
    assert entries["801::"].updated_badge is True

    # Simulate user moving Topic 1.pdf to a custom folder
    moved_path = tmp_path / "UECM1723 Math" / "Custom Notes" / "Topic 1.pdf"
    moved_path.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / entries["800::"].relative_path).rename(moved_path)
    entries["800::"].relative_path = "UECM1723 Math/Custom Notes/Topic 1.pdf"
    entries["800::"].user_moved = True

    # Run 2: ETag matches -> 304 Not Modified -> skipped
    s2 = extract_course(client, course, tmp_path, entries)
    assert s2.skipped == 2
    assert '"v1"' in seen_if_none_match

    # Run 3: Lecturer updates 800 on WBLE while local copy is unmodified -> replaces cleanly at moved path
    state["bytes_800"] = b"%PDF-1.4 r2"
    state["etag_800"] = '"v2"'
    s3 = extract_course(client, course, tmp_path, entries)
    assert s3.updated_replaced == 1
    assert moved_path.read_bytes() == b"%PDF-1.4 r2"
    assert entries["800::"].updated_badge is True
    assert entries["800::"].user_moved is True
    assert not (tmp_path / "UECM1723 Math" / "Lecture" / "Topic 1.pdf").exists()


def test_external_iframe_url_and_filename_resolution_edge_cases(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-900"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=900"><img class="activityicon" src="web.gif"><span>Demo Video</span></a></li>'
        '<li class="activity resource" id="module-901"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=901"><img class="activityicon" src="pdf.gif"><span>Week 1 Notes</span></a></li>'
        '<li class="activity resource" id="module-902"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=902"><img class="activityicon" src="pdf.gif"><span>Traversal Check</span></a></li>'
        '<li class="activity resource" id="module-903"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=903"><img class="activityicon" src="pdf.gif"><span>Looping Link</span></a></li>'
        '</ul></td></tr></table>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "course/view.php" in u:
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "id=900" in u:
            return httpx.Response(
                200,
                text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><iframe src="https://www.youtube.com/embed/abc123"></iframe>',
                headers={"content-type": "text/html"},
            )
        if "id=901" in u:
            # Direct view.php binary without Content-Disposition must fall back to title + MIME ext (not view.php)
            return httpx.Response(200, content=b"%PDF-1.4 direct", headers={"content-type": "application/pdf"})
        if "id=902" in u:
            return httpx.Response(
                200,
                content=b"%PDF-1.4 cd",
                headers={"content-type": "application/pdf", "content-disposition": "attachment; filename*=UTF-8''..%2F..%2FSafe%20Doc.pdf"},
            )
        if "id=903" in u:
            return httpx.Response(302, headers={"location": "https://ewble-sl.utar.edu.my/mod/resource/view.php?id=903"})
        raise AssertionError(f"Must not fetch external or unexpected URL: {u}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    entries: dict[str, ManifestEntry] = {}
    summary = extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, entries)

    assert summary.downloaded == 3
    assert len(summary.warnings) == 1
    assert "Exceeded 5 redirect hops" in summary.warnings[0]

    yt_shortcut = tmp_path / entries["900::"].relative_path
    assert yt_shortcut.suffix == ".url"
    assert "URL=https://www.youtube.com/embed/abc123" in yt_shortcut.read_text(encoding="utf-8")

    assert entries["901::"].relative_path == "UECM1723 Math/Lecture/Week 1 Notes.pdf"
    assert entries["902::"].relative_path == "UECM1723 Math/Lecture/Safe Doc.pdf"


def test_dotted_title_and_dotted_url_segment_append_mime_extension(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-910"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=910"><img class="activityicon" src="pdf.gif"><span>1.1 Introduction</span></a></li>'
        '<li class="activity resource" id="module-911"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=911"><img class="activityicon" src="word.gif"><span>Chapter 2.3 Notes</span></a></li>'
        '<li class="activity resource" id="module-912"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=912"><img class="activityicon" src="pdf.gif"><span>Summary Link</span></a></li>'
        '<li class="activity resource" id="module-913"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=913"><img class="activityicon" src="pdf.gif"><span>AlreadyNamed.pdf</span></a></li>'
        '</ul></td></tr></table>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "course/view.php" in u:
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "id=910" in u:
            return httpx.Response(200, content=b"%PDF-1.4 intro", headers={"content-type": "application/pdf"})
        if "id=911" in u:
            return httpx.Response(
                200,
                content=b"PK\x03\x04docx",
                headers={"content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            )
        if "id=912" in u:
            return httpx.Response(
                200,
                text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><iframe src="https://ewble-sl.utar.edu.my/file.php/16240/2.4_Summary"></iframe>',
                headers={"content-type": "text/html"},
            )
        if "2.4_Summary" in u:
            return httpx.Response(200, content=b"%PDF-1.4 summary", headers={"content-type": "application/pdf"})
        if "id=913" in u:
            return httpx.Response(200, content=b"%PDF-1.4 named", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Unexpected URL: {u}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    entries: dict[str, ManifestEntry] = {}
    summary = extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, entries)

    assert summary.downloaded == 4
    assert entries["910::"].relative_path == "UECM1723 Math/Lecture/1.1 Introduction.pdf"
    assert entries["911::"].relative_path == "UECM1723 Math/Lecture/Chapter 2.3 Notes.docx"
    assert entries["912::"].relative_path == "UECM1723 Math/Lecture/2.4_Summary.pdf"
    assert entries["913::"].relative_path == "UECM1723 Math/Lecture/AlreadyNamed.pdf"


def test_http_error_html_pages_warn_and_continue_without_session_expired(tmp_path: Path):
    course_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-920"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=920"><img class="activityicon" src="pdf.gif"><span>Apache 404</span></a></li>'
        '<li class="activity resource" id="module-921"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=921"><img class="activityicon" src="pdf.gif"><span>Moodle 500</span></a></li>'
        '<li class="activity resource" id="module-922"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=922"><img class="activityicon" src="pdf.gif"><span>Valid Lecture</span></a></li>'
        '</ul></td></tr></table>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "course/view.php" in u:
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        if "id=920" in u:
            # Server 404 HTML page without Moodle logout link must warn, not raise SessionExpiredError
            return httpx.Response(404, text="<html><body><h1>404 Not Found</h1></body></html>", headers={"content-type": "text/html"})
        if "id=921" in u:
            # Moodle 500 HTML page with logout link and an embedded file.php link must warn and not download
            return httpx.Response(
                500,
                text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><a href="https://ewble-sl.utar.edu.my/file.php/16240/broken.pdf">broken</a>',
                headers={"content-type": "text/html"},
            )
        if "id=922" in u:
            return httpx.Response(200, content=b"%PDF-1.4 valid", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Must not fetch broken link: {u}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    entries: dict[str, ManifestEntry] = {}
    summary = extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, entries)

    assert summary.downloaded == 1
    assert len(summary.warnings) == 2
    assert any("HTTP 404" in w for w in summary.warnings)
    assert any("HTTP 500" in w for w in summary.warnings)
    assert "920::" not in entries and "921::" not in entries
    assert entries["922::"].relative_path == "UECM1723 Math/Lecture/Valid Lecture.pdf"


