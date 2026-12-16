from __future__ import annotations

from wble_organizer.models import WbleResource
from wble_organizer.wble_parser import (
    is_logged_in_html,
    is_login_page_html,
    parse_course_page,
    parse_enrolled_courses,
)


def test_parse_enrolled_courses_and_login_state(sample_uecm_html: str) -> None:
    assert is_logged_in_html(sample_uecm_html) is True
    assert is_logged_in_html('<form action="login/index.php"></form>') is False

    courses_list = parse_enrolled_courses(sample_uecm_html)
    courses = dict(courses_list)
    assert "16240" in courses and "UECM1723" in courses["16240"]
    assert "16239" in courses and "UEME4253" in courses["16239"]
    assert "16241" in courses and "MPU3102" in courses["16241"]
    assert "5640" in courses  # LIBRARY USER EDUCATION PROGRAMME
    assert len(courses_list) == len(courses)  # deduplicated


def test_parse_course_page_extracts_resources_and_section_labels(sample_uecm_html: str) -> None:
    resources = parse_course_page(sample_uecm_html, course_id="16240")
    assert all(isinstance(r, WbleResource) for r in resources)
    assert len(resources) == 39

    by_id = {r.module_id: r for r in resources}
    assert "380124" in by_id
    assert by_id["380124"].course_id == "16240"
    assert by_id["380124"].title == "Topic 1 Complex Analysis"
    assert by_id["380124"].section_index == 1
    assert by_id["380124"].section_label == "Notes"
    assert by_id["380124"].icon_name == "pdf.gif"
    assert by_id["380124"].type_hint == "PDF document"

    # Tutorial label switches section_label for subsequent items
    tut1 = next(r for r in resources if r.title == "Tutorial 1 Complex Analysis")
    assert tut1.section_label == "Tutorial"

    # Forums and assignment submission dropboxes are excluded
    assert all("/mod/forum/" not in r.url and "/mod/assignment/" not in r.url for r in resources)

    # Long notice labels in section 2/6 do not become section_label
    test_res = by_id["381655"]
    assert test_res.section_index == 6
    assert test_res.section_label == ""


def test_parse_ueme_and_mpu_courses(sample_ueme_html: str, sample_mpu_html: str) -> None:
    ueme = parse_course_page(sample_ueme_html, course_id="16239")
    mpu = parse_course_page(sample_mpu_html, course_id="16241")

    assert len(ueme) == 28
    assert len(mpu) == 24
    assert any("Topic 5" in r.title and r.icon_name == "zip.gif" for r in ueme)
    assert any("L1_Overview" in r.title for r in mpu)
    assert any("Welcome Note" in r.title for r in mpu)
    assert all("/mod/assignment/" not in r.url for r in ueme)


def test_is_logged_in_html_edge_cases() -> None:
    assert is_logged_in_html("") is False
    assert is_logged_in_html("<html><body>Guest</body></html>") is False
    assert (
        is_logged_in_html(
            '<form id="login" action="https://ewble-sl.utar.edu.my/login/index.php">'
            '<input type="password" name="password"/></form>'
            '<a href="login/logout.php">Logout</a>'
        )
        is False
    )
    assert (
        is_logged_in_html(
            '<form action="https://ewble-sl.utar.edu.my/login/logout.php"></form>'
            '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=abc">Logout</a>'
        )
        is True
    )


def test_parse_enrolled_courses_fallback_and_deduplication() -> None:
    html = """
    <html><body>
      <nav>
        <a href="/course/view.php?id=101"></a>
        <a href="course/view.php?id=101">  Course   One </a>
        <a href="https://ewble-sl.utar.edu.my/course/view.php?id=101&section=1">Duplicate One</a>
        <a href="/course/view.php?id=202">Course Two</a>
        <a href="/course/view.php?id=">Missing ID</a>
      </nav>
    </body></html>
    """
    assert parse_enrolled_courses(html) == [
        ("101", "Course One"),
        ("202", "Course Two"),
    ]


def test_parse_course_page_synthetic_edge_cases() -> None:
    long_notice = "Notice: " + ("This is a very long announcement. " * 4)
    assert len(long_notice) > 40

    html = f"""
    <html><body><table>
      <tr id="section-0">
        <td><ul class="section">
          <li class="activity label"><span>Notes</span></li>
        </ul></td>
      </tr>
      <tr id="section-1">
        <td><ul class="section">
          <li class="activity label"><span>  Lecture   Slides  </span></li>
          <li class="activity label"><span>{long_notice}</span></li>
          <li class="activity resource" id="module-9001">
            <a href="/mod/resource/view.php?id=9001">
              <img class="activityicon" src="/pix/f/pptx.gif?v=2" alt="" />
              <span>Week 1 Slides<span class="accesshide"> PowerPoint presentation</span></span>
            </a>
          </li>
          <li class="activity label"><span>&nbsp;</span></li>
          <li class="activity resource">
            <a href="mod/resource/view.php?id=9002">Relative No Module ID Attr</a>
          </li>
          <li class="activity forum" id="module-9003">
            <a href="/mod/forum/view.php?id=9003">Announcements</a>
          </li>
          <li class="activity assignment" id="module-9004">
            <a href="/mod/assignment/view.php?id=9004">Submit Here</a>
          </li>
        </ul></td>
      </tr>
      <tr id="section-2">
        <td><ul class="section">
          <li class="activity resource" id="module-9005">
            <a href="mod/resource/view.php?id=9005">Fresh Section Resets Label</a>
          </li>
        </ul></td>
      </tr>
    </table></body></html>
    """

    resources = parse_course_page(
        html,
        course_id="999",
        base_url="https://ewble-sl.utar.edu.my/",
    )

    assert len(resources) == 3

    r1, r2, r3 = resources
    assert r1 == WbleResource(
        module_id="9001",
        course_id="999",
        title="Week 1 Slides",
        url="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=9001",
        icon_name="pptx.gif",
        type_hint="PowerPoint presentation",
        section_index=1,
        section_label="Lecture Slides",
    )
    # Blank spacer label does not overwrite current_label; missing img/accesshide default to ""
    assert r2 == WbleResource(
        module_id="9002",
        course_id="999",
        title="Relative No Module ID Attr",
        url="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=9002",
        icon_name="",
        type_hint="",
        section_index=1,
        section_label="Lecture Slides",
    )
    # New section resets current_label to ""
    assert r3 == WbleResource(
        module_id="9005",
        course_id="999",
        title="Fresh Section Resets Label",
        url="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=9005",
        icon_name="",
        type_hint="",
        section_index=2,
        section_label="",
    )


def test_is_login_page_html_distinguishes_frameset_and_uploaded_html_from_login() -> None:
    assert is_login_page_html("") is False
    assert (
        is_login_page_html(
            '<frameset rows="100,*">'
            '<frame src="view.php?id=501&frameset=top"/>'
            '<frame src="https://ewble-sl.utar.edu.my/file.php/16240/Notes.pdf"/>'
            "</frameset>"
        )
        is False
    )
    assert is_login_page_html("<html><body><h1>Uploaded Course HTML</h1></body></html>") is False
    assert (
        is_login_page_html(
            '<form id="login" action="https://ewble-sl.utar.edu.my/login/index.php">'
            '<input type="password" name="password"/></form>'
            '<a href="https://ewble-sl.utar.edu.my/login/logout.php">Logout</a>'
        )
        is False
    )
    assert (
        is_login_page_html(
            '<form action="https://ewble-sl.utar.edu.my/login/index.php">'
            '<input type="password" name="password"/></form>'
        )
        is True
    )
