from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from wble_organizer.models import PAST_YEAR_CATEGORY, Course, ManifestEntry, SessionExpiredError
from wble_organizer.past_paper import (
    PAST_PAPER_BASE_URL,
    PAST_PAPER_SEARCH_URL,
    PORTAL_HOST,
    build_paper_filename,
    download_past_papers,
    extract_course_codes,
    is_portal_logged_in_html,
    is_portal_login_page_html,
    normalize_course_code,
    parse_pagination_form,
    parse_past_paper_results,
    parse_subject_links,
    resolve_past_paper_course_folder,
    search_past_papers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_ref_html(filename: str) -> str:
    path = REPO_ROOT / filename
    if not path.is_file():
        pytest.skip(f"Local portal reference fixture missing: {filename}")
    return path.read_text(encoding="windows-1252", errors="replace")


def test_normalize_and_extract_course_codes() -> None:
    assert normalize_course_code(" uecm1723 ") == "UECM1723"
    assert normalize_course_code("MPU32043") == "MPU32043"
    for bad in ("", "ab", "UECM 1723", "UECM;drop", "../etc", "A" * 20):
        with pytest.raises(ValueError):
            normalize_course_code(bad)
    assert extract_course_codes("UECM1723 / UECM1733 Mathematical Techniques") == ["UECM1723", "UECM1733"]
    assert extract_course_codes("LIBRARY USER EDUCATION PROGRAMME") == []


def test_parse_real_uecm1723_quick_search_fixture() -> None:
    html = _load_ref_html("uecm1723.html")
    assert is_portal_logged_in_html(html) is True
    assert is_portal_login_page_html(html) is False

    papers = parse_past_paper_results(html)
    assert len(papers) == 15
    first = papers[0]
    assert first.file_id == "129464"
    assert first.course_code == "UECM1723"
    assert first.exam_session == "DECEMBER 2025"
    assert first.mode == "FULL TIME"
    assert first.size_label == "310KB"
    assert first.download_url == (
        f"https://{PORTAL_HOST}/stuIntranet/examination/pastPaper/"
        "downloadFile.jsp?text=129464.pdf&fname=UECM1723_DECEMBER2025"
    )
    assert build_paper_filename(first) == "UECM1723_DECEMBER2025_FULL_TIME.pdf"


def test_parse_real_financial_accounting_duplicate_fname_modes() -> None:
    html = _load_ref_html("financial accounting.html")
    assert is_portal_logged_in_html(html) is True

    papers = parse_past_paper_results(html)
    assert len(papers) == 54
    apr2017 = [p for p in papers if p.fname == "UBAF1163_APRIL2017"]
    assert len(apr2017) == 2
    names = {build_paper_filename(p) for p in apr2017}
    assert names == {
        "UBAF1163_APRIL2017_FULL_TIME.pdf",
        "UBAF1163_APRIL2017_PART_TIME.pdf",
    }
    assert all(p.course_code == "UBAF1163" for p in papers)
    assert all("FINANCIAL ACCOUNTING FRAMEWORK II" in p.course_title for p in papers)


def test_parse_real_degree_subject_and_different_level_fixtures() -> None:
    deg_html = _load_ref_html("degree subject.html")
    subjects = parse_subject_links(deg_html)
    assert len(subjects) >= 50
    codes = {s[0] for s in subjects}
    assert "MPU3173" in codes
    hidden, pages = parse_pagination_form(deg_html)
    assert hidden["reqLevel"] == "B"
    assert 2 in pages and 31 in pages

    lvl_html = _load_ref_html("different level.html")
    assert is_portal_logged_in_html(lvl_html) is True


def test_portal_login_page_detection() -> None:
    login_html = '<form action="/login" method="post"><input type="password" name="password"></form>'
    assert is_portal_logged_in_html(login_html) is False
    assert is_portal_login_page_html(login_html) is True
    tfa_html = "<html><body>UTAR 2 Factor Authentication Confirmation <input name='otp'></body></html>"
    assert is_portal_logged_in_html(tfa_html) is False
    assert is_portal_login_page_html(tfa_html) is True


def test_resolve_past_paper_course_folder_matches_wble_course_and_fallback() -> None:
    courses = [
        Course("16240", "UECM1723 / UECM1733 Mathematical Techniques", "UECM1723 Math", True),
        Course("16239", "UEME4253 Project Management", "UEME4253 Project", True),
    ]
    assert resolve_past_paper_course_folder("UECM1723", "MATHEMATICAL TECHNIQUES", courses) == ("16240", "UECM1723 Math")
    assert resolve_past_paper_course_folder("UECM1733", "MATHEMATICAL TECHNIQUES FOR PHYSICS I", courses) == (
        "16240",
        "UECM1723 Math",
    )
    cid, folder = resolve_past_paper_course_folder("UBAF1163", "FINANCIAL ACCOUNTING FRAMEWORK II", courses)
    assert cid == "pyp:UBAF1163"
    assert folder.startswith("UBAF1163")


def test_search_and_download_past_papers_with_subject_followup_pagination_and_sticky_delete(
    tmp_path: Path,
) -> None:
    logout_bar = '<span onClick="logout(\'https://portal.utar.edu.my/intranetLogout.jsp\')">Logout</span>'
    page1_subjects = (
        f"<html><body>{logout_bar}<table class='tblblue'>"
        "<tr><td><a href='pastPaperSearch.jsp?reqQuery=3&reqLevel=B&reqLevelDesc=Bachelor%20Degree"
        "&reqUnit=UECM1723&reqUnitDesc=MATH%20TECH'>UECM1723 MATH TECH</a></td></tr>"
        "<tr><td><a href='pastPaperSearch.jsp?reqQuery=3&reqLevel=B&reqLevelDesc=Bachelor%20Degree"
        "&reqUnit=UECM9999&reqUnitDesc=OTHER'>UECM9999 OTHER</a></td></tr>"
        "</table></body></html>"
    )
    papers_p1 = (
        f"<html><body>{logout_bar}"
        "<input type='hidden' name='reqCPage' value='1'>"
        "<input type='hidden' name='reqLevel' value='B'>"
        "<input type='hidden' name='reqLevelDesc' value='Bachelor Degree'>"
        "<input type='hidden' name='reqUnit' value='UECM1723'>"
        "<input type='hidden' name='reqUnitDesc' value='MATH TECH'>"
        "<input type='hidden' name='reqQuery' value='3'>"
        "<table class='tblblue'>"
        "<tr><th><a href=\"javascript:changePage('2')\">2</a></th></tr>"
        "<tr><td><a href='#' onclick=\"mypopup('downloadFile.jsp?text=1001.pdf&fname=UECM1723_DECEMBER2025','yes')\">"
        "DECEMBER 2025 EXAM - FULL TIME BACHELOR PAPER (300KB)</a></td></tr>"
        "</table></body></html>"
    )
    papers_p2 = (
        f"<html><body>{logout_bar}<table class='tblblue'>"
        "<tr><td><a href='#' onclick=\"mypopup('downloadFile.jsp?text=1002.pdf&fname=UECM1723_DECEMBER2024','yes')\">"
        "DECEMBER 2024 EXAM - FULL TIME BACHELOR PAPER (280KB)</a></td></tr>"
        "</table></body></html>"
    )
    seen_requests: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        seen_requests.append((req.method, u))
        if req.method == "POST" and u == PAST_PAPER_SEARCH_URL:
            body = req.content.decode("utf-8")
            if "reqCPage=2" in body:
                return httpx.Response(200, text=papers_p2, headers={"content-type": "text/html"})
            return httpx.Response(200, text=page1_subjects, headers={"content-type": "text/html"})
        if "reqUnit=UECM1723" in u:
            return httpx.Response(200, text=papers_p1, headers={"content-type": "text/html"})
        if "text=1001.pdf" in u:
            return httpx.Response(200, content=b"%PDF-1.4 dec2025", headers={"content-type": "application/pdf"})
        if "text=1002.pdf" in u:
            return httpx.Response(200, content=b"%PDF-1.4 dec2024", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Unexpected request: {req.method} {u}")

    courses = [Course("16240", "UECM1723 Math Tech", "UECM1723 Math Tech", True)]
    entries: dict[str, ManifestEntry] = {}

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        found = search_past_papers(client, "uecm1723")
        assert [p.file_id for p in found] == ["1001", "1002"]

        s1 = download_past_papers(client, "UECM1723", tmp_path, entries, courses)
        assert s1.downloaded == 2
        assert s1.skipped == 0
        p1 = tmp_path / "UECM1723 Math Tech" / PAST_YEAR_CATEGORY / "UECM1723_DECEMBER2025_FULL_TIME.pdf"
        p2 = tmp_path / "UECM1723 Math Tech" / PAST_YEAR_CATEGORY / "UECM1723_DECEMBER2024_FULL_TIME.pdf"
        assert p1.read_bytes() == b"%PDF-1.4 dec2025"
        assert p2.read_bytes() == b"%PDF-1.4 dec2024"
        assert entries["pyp:1001::"].category == PAST_YEAR_CATEGORY

        # Annotate paper 1 and delete/ignore paper 2 -> second run must preserve both decisions
        p1.write_bytes(b"%PDF-1.4 dec2025 + my highlights")
        p2.unlink()
        entries["pyp:1002::"].deleted = True

        s2 = download_past_papers(client, "UECM1723", tmp_path, entries, courses)
        assert s2.downloaded == 0
        assert s2.skipped == 2
        assert p1.read_bytes() == b"%PDF-1.4 dec2025 + my highlights"
        assert not p2.exists()


def test_download_past_papers_session_expiry_and_security_guards(tmp_path: Path) -> None:
    def expired_handler(req: httpx.Request) -> httpx.Response:
        if "downloadFile.jsp" in str(req.url):
            return httpx.Response(302, headers={"location": f"https://{PORTAL_HOST}/login.jsp"})
        return httpx.Response(
            200,
            text=(
                '<span onClick="logout(\'https://portal.utar.edu.my/intranetLogout.jsp\')">Out</span>'
                "<table class='tblblue'><tr><td>"
                "<a href='#' onclick=\"mypopup('downloadFile.jsp?text=999.pdf&fname=UECM1723_MAY2025','yes')\">"
                "UECM1723-MATH MAY 2025 EXAM - FULL TIME (100KB)</a></td></tr></table>"
            ),
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(expired_handler)) as client:
        with pytest.raises(SessionExpiredError):
            download_past_papers(client, "UECM1723", tmp_path, {}, [])
    assert list(tmp_path.rglob("*.pdf")) == []

    # Reject non-portal external download URLs inside onclick
    malicious = (
        '<table class="tblblue"><tr><td>'
        "<a href='#' onclick=\"mypopup('https://evil.example/downloadFile.jsp?text=1.pdf&fname=X','yes')\">"
        "UECM1723 MAY 2025</a></td></tr></table>"
    )
    assert parse_past_paper_results(malicious) == []
    assert PAST_PAPER_BASE_URL.startswith(f"https://{PORTAL_HOST}/")
