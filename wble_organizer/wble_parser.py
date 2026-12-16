"""HTML parser for UTAR Moodle 1.9 WBLE course pages."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from wble_organizer.models import WbleResource

DEFAULT_BASE_URL = "https://ewble-sl.utar.edu.my"
MAX_SECTION_LABEL_LEN = 40

_SECTION_ID_RE = re.compile(r"^section-(\d+)$")
_MODULE_ID_RE = re.compile(r"^module-(\d+)$")


def _normalize_ws(text: str) -> str:
    return " ".join(text.split())


def _extract_visible_text(tag: Tag) -> str:
    """Return tag text with whitespace normalized, excluding ``.accesshide`` spans."""
    parts: list[str] = []
    for child in tag.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            parts.append(str(child))
        elif isinstance(child, Tag):
            classes = child.get("class") or []
            if "accesshide" in classes:
                continue
            parts.append(_extract_visible_text(child))
    return _normalize_ws("".join(parts))


def _extract_query_id(url: str) -> str:
    values = parse_qs(urlparse(url).query).get("id")
    if not values:
        return ""
    return values[0].strip()


def _is_login_form(form: Tag) -> bool:
    if form.get("id") == "login":
        return True
    action = str(form.get("action") or "").lower()
    if "login/index.php" in action or "login.php" in action:
        return True
    if form.select_one('input[type="password"], input[name="password"]') is not None:
        return True
    return False


def is_logged_in_html(html: str) -> bool:
    """Return True when HTML shows a logout link and is not a Moodle login form."""
    if not html or not html.strip():
        return False
    soup = BeautifulSoup(html, "html.parser")
    if any(_is_login_form(form) for form in soup.select("form")):
        return False
    return soup.select_one('a[href*="logout.php"]') is not None


def is_login_page_html(html: str) -> bool:
    """Return True when HTML contains a Moodle login form (`login/index.php`) without a `logout.php` link."""
    if not html or not html.strip():
        return False
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one('a[href*="logout.php"]') is not None:
        return False
    for form in soup.select("form"):
        action = str(form.get("action") or "").lower()
        if "login/index.php" in action or form.get("id") == "login":
            return True
    return False


def _collect_course_links(links: list[Tag], base_url: str) -> list[tuple[str, str]]:
    courses: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for link in links:
        href = str(link.get("href") or "").strip()
        if not href:
            continue
        course_id = _extract_query_id(urljoin(base_url, href))
        title = _normalize_ws(link.get_text())
        if not course_id or not title or course_id in seen_ids:
            continue
        seen_ids.add(course_id)
        courses.append((course_id, title))
    return courses


def parse_enrolled_courses(
    html: str,
    base_url: str = DEFAULT_BASE_URL,
) -> list[tuple[str, str]]:
    """Extract deduplicated ``(course_id, raw_title)`` pairs in page order."""
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    block_links = soup.select('div.block_course_list a[href*="course/view.php?id="]')
    courses = _collect_course_links(block_links, base_url)
    if courses:
        return courses
    all_links = soup.select('a[href*="course/view.php?id="]')
    return _collect_course_links(all_links, base_url)


def parse_course_page(
    html: str,
    course_id: str,
    base_url: str = DEFAULT_BASE_URL,
) -> list[WbleResource]:
    """Extract downloadable/viewable ``WbleResource`` entries from a Moodle 1.9 course page."""
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    resources: list[WbleResource] = []

    for section in soup.select('tr[id^="section-"]'):
        sec_match = _SECTION_ID_RE.match(str(section.get("id") or ""))
        if not sec_match:
            continue
        section_index = int(sec_match.group(1))
        current_label = ""

        for activity in section.select("li.activity"):
            classes = set(activity.get("class") or [])
            if "label" in classes:
                label_text = _normalize_ws(activity.get_text())
                if label_text and len(label_text) <= MAX_SECTION_LABEL_LEN:
                    current_label = label_text
                continue

            if "resource" not in classes:
                continue

            link = activity.select_one("a[href]")
            if link is None:
                continue
            href = str(link.get("href") or "").strip()
            if not href:
                continue
            resolved_url = urljoin(base_url, href)

            mod_match = _MODULE_ID_RE.match(str(activity.get("id") or ""))
            module_id = mod_match.group(1) if mod_match else _extract_query_id(resolved_url)
            if not module_id:
                continue

            icon = activity.select_one("img.activityicon")
            icon_src = str(icon.get("src") or "").strip() if icon else ""
            icon_name = PurePosixPath(urlparse(icon_src).path).name if icon_src else ""

            accesshide = link.select_one("span.accesshide") or activity.select_one("span.accesshide")
            type_hint = _normalize_ws(accesshide.get_text()) if accesshide else ""

            title = _extract_visible_text(link)

            resources.append(
                WbleResource(
                    module_id=module_id,
                    course_id=course_id,
                    title=title,
                    url=resolved_url,
                    icon_name=icon_name,
                    type_hint=type_hint,
                    section_index=section_index,
                    section_label=current_label,
                )
            )

    return resources
