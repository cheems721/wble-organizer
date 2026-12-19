"""UTAR Student Intranet past year examination paper parser and downloader."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Callable
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

from wble_organizer.classifier import MAX_COURSE_FOLDER_LEN
from wble_organizer.models import (
    PAST_YEAR_CATEGORY,
    Course,
    ExtractSummary,
    ManifestEntry,
    PastYearPaper,
    SessionExpiredError,
)
from wble_organizer.paths import (
    atomic_write_bytes,
    clamp_filename_for_root,
    ensure_study_path_within_root,
    sanitize_filename,
    sha256_file,
)

PORTAL_HOST = "portal.utar.edu.my"
PORTAL_HOME_URL = f"https://{PORTAL_HOST}/stuIntranet/default.jsp"
PAST_PAPER_BASE_URL = f"https://{PORTAL_HOST}/stuIntranet/examination/pastPaper/"
PAST_PAPER_INDEX_URL = f"{PAST_PAPER_BASE_URL}index.jsp"
PAST_PAPER_SEARCH_URL = f"{PAST_PAPER_BASE_URL}pastPaperSearch.jsp"
PAST_PAPER_DOWNLOAD_PATH = "/stuIntranet/examination/pastPaper/downloadFile.jsp"

PAST_PAPER_LEVELS: dict[str, str] = {
    "": "All Levels",
    "F": "Foundation Studies",
    "B": "Bachelor Degree",
    "M": "Master Degree",
}

_COURSE_CODE_RE = re.compile(r"^[A-Z0-9]{4,12}$")
_FIND_COURSE_CODES_RE = re.compile(r"\b[A-Z]{3,4}\d{4,5}\b")
_MYPOPUP_RE = re.compile(r"""mypopup\(\s*['"]([^'"]+)['"]""", re.IGNORECASE)
_CHANGE_PAGE_RE = re.compile(r"""changePage\(\s*['"]?(\d+)['"]?\s*\)""", re.IGNORECASE)
_SIZE_RE = re.compile(r"\(\s*(\d+(?:\.\d+)?\s*(?:KB|MB|GB|B))\s*\)\s*$", re.IGNORECASE)
_LEADING_CODE_TITLE_RE = re.compile(r"^([A-Z]{2,5}\d{3,5})\s*[-:]\s*(.+)$")
_SESSION_RE = re.compile(
    r"\b((?:JANUARY|FEBRUARY|MARCH|APRIL|MAY|JUNE|JULY|AUGUST|SEPTEMBER|OCTOBER|NOVEMBER|DECEMBER"
    r"|JAN|FEB|MAR|APR|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC)\s+\d{4})\b",
    re.IGNORECASE,
)
_MODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SUPPLEMENTARY", re.compile(r"\bSUPPLEMENTARY\b", re.IGNORECASE)),
    ("REPLACEMENT", re.compile(r"\bREPLACEMENT\b", re.IGNORECASE)),
    ("PART TIME", re.compile(r"\bPART[\s-]+TIME\b", re.IGNORECASE)),
    ("FULL TIME", re.compile(r"\bFULL[\s-]+TIME\b", re.IGNORECASE)),
    ("SPECIAL", re.compile(r"\bSPECIAL\b", re.IGNORECASE)),
)
_LOGIN_PATH_MARKERS = ("login", "intranetlogin", "2fa", "twofactor", "sso", "idp")
_MAX_REDIRECT_HOPS = 5
_MAX_PAGINATION_PAGES = 10


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_ws(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _decode_portal_html(response: httpx.Response) -> str:
    if response.encoding:
        try:
            return response.content.decode(response.encoding, errors="replace")
        except LookupError:
            pass
    return response.content.decode("windows-1252", errors="replace")


def normalize_course_code(course_code: str) -> str:
    """Validate and uppercase a UTAR course code (4–12 alphanumeric characters)."""
    cleaned = str(course_code or "").strip().upper()
    if not _COURSE_CODE_RE.match(cleaned):
        raise ValueError(f"Enter a valid course code (4–12 letters/digits, e.g. UECM1723): {course_code!r}")
    return cleaned


def extract_course_codes(raw_title: str) -> list[str]:
    """Extract unique UTAR course codes (e.g. `UECM1723`) from a WBLE course title."""
    seen: dict[str, None] = {}
    for match in _FIND_COURSE_CODES_RE.finditer(str(raw_title or "").upper()):
        seen[match.group(0)] = None
    return list(seen.keys())


def is_portal_logged_in_html(html: str) -> bool:
    """Return True when HTML belongs to an authenticated UTAR Student Intranet page."""
    if not html:
        return False
    low = html.lower()
    if "intranetlogout.jsp" not in low:
        return False
    soup = BeautifulSoup(html, "html.parser")
    return soup.select_one('input[type="password"]') is None


def is_portal_login_page_html(html: str) -> bool:
    """Return True when HTML looks like a UTAR Student Intranet login or 2FA prompt."""
    if not html:
        return False
    if is_portal_logged_in_html(html):
        return False
    low = html.lower()
    if "2 factor authentication" in low or "google authenticator" in low or "one-time password" in low:
        return True
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one('input[type="password"]') is not None:
        return True
    if soup.select_one('input[name="otp"], input[name="reqPassword"]') is not None:
        return True
    return False


def _validate_portal_url(url: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Refusing portal URL containing control characters.")
    parsed = urlparse(url)
    path_low = parsed.path.lower()
    if any(marker in path_low for marker in _LOGIN_PATH_MARKERS) and "intranetlogout" not in path_low:
        raise SessionExpiredError("UTAR Student Intranet session expired (redirected to login/2FA).")
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != PORTAL_HOST:
        raise ValueError(f"Refusing request outside https://{PORTAL_HOST}: {url}")
    return url


def _portal_fetch_guard(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    data: dict[str, str] | None = None,
) -> httpx.Response:
    """Execute an HTTPS request restricted to portal.utar.edu.my with manual redirect stepping."""
    current_method = method.upper()
    current_url = _validate_portal_url(url)
    current_data = data
    for _ in range(_MAX_REDIRECT_HOPS + 1):
        if current_method == "POST":
            response = client.post(current_url, data=current_data, follow_redirects=False)
        else:
            response = client.get(current_url, follow_redirects=False)
        if response.is_redirect:
            location = response.headers.get("location")
            if not location:
                raise httpx.HTTPError(f"Redirect without Location header from {current_url}")
            next_url = urljoin(str(response.url), location)
            current_url = _validate_portal_url(next_url)
            if response.status_code in {301, 302, 303}:
                current_method = "GET"
                current_data = None
            continue
        return response
    raise httpx.TooManyRedirects(f"Too many redirects while fetching {url}")


def _extract_hidden_defaults(soup: BeautifulSoup) -> dict[str, str]:
    defaults: dict[str, str] = {}
    for inp in soup.find_all("input", attrs={"type": re.compile(r"^hidden$", re.IGNORECASE)}):
        name = str(inp.get("name") or "").strip()
        if name and name not in defaults:
            defaults[name] = str(inp.get("value") or "")
    return defaults


def _parse_download_href(raw_target: str) -> tuple[str, str, str] | None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_target):
        return None
    resolved = urljoin(PAST_PAPER_BASE_URL, raw_target.strip())
    parsed = urlparse(resolved)
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower() != PORTAL_HOST
        or parsed.path.lower() != PAST_PAPER_DOWNLOAD_PATH.lower()
    ):
        return None
    params = parse_qs(parsed.query)
    raw_text = (params.get("text") or [""])[0].strip()
    raw_fname = (params.get("fname") or [""])[0].strip()
    if not raw_text:
        return None
    file_id = Path(raw_text).stem
    if not re.match(r"^[A-Za-z0-9_-]+$", file_id):
        return None
    return file_id, raw_fname, resolved


def _parse_paper_metadata(
    raw_label: str,
    fname: str,
    default_code: str,
    default_title: str,
) -> tuple[str, str, str, str, str]:
    label = _normalize_ws(raw_label)
    size_label = ""
    size_match = _SIZE_RE.search(label)
    if size_match:
        size_label = size_match.group(1).upper().replace(" ", "")
        label_body = label[: size_match.start()].strip()
    else:
        label_body = label

    mode = ""
    for mode_name, rx in _MODE_PATTERNS:
        if rx.search(label_body):
            mode = mode_name
            break

    session = ""
    session_match = _SESSION_RE.search(label_body)
    if session_match:
        session = _normalize_ws(session_match.group(1)).upper()
    elif "_" in fname:
        session = fname.split("_", 1)[1].strip().upper()

    course_code = default_code.upper()
    course_title = _normalize_ws(default_title)
    if session_match:
        prefix = label_body[: session_match.start()].strip(" -:")
        lead = _LEADING_CODE_TITLE_RE.match(prefix)
        if lead:
            course_code = lead.group(1).upper()
            course_title = _normalize_ws(lead.group(2))
    if not course_code and "_" in fname:
        course_code = fname.split("_", 1)[0].strip().upper()

    return course_code, course_title, session, mode, size_label


def parse_past_paper_results(
    html: str,
    default_course_code: str = "",
    default_course_title: str = "",
) -> list[PastYearPaper]:
    """Parse past year paper download links from a UTAR `pastPaperSearch.jsp` page."""
    soup = BeautifulSoup(html, "html.parser")
    hidden = _extract_hidden_defaults(soup)
    fallback_code = default_course_code or hidden.get("reqUnit", "").strip().upper()
    fallback_title = default_course_title or hidden.get("reqUnitDesc", "").strip()

    scope = soup.find("table", class_="tblblue") or soup
    papers: list[PastYearPaper] = []
    seen_ids: set[str] = set()

    for anchor in scope.find_all("a", onclick=True):
        onclick = str(anchor.get("onclick") or "")
        match = _MYPOPUP_RE.search(onclick)
        if not match:
            continue
        parsed = _parse_download_href(match.group(1))
        if parsed is None:
            continue
        file_id, fname, download_url = parsed
        if file_id in seen_ids:
            continue
        seen_ids.add(file_id)

        raw_label = _normalize_ws(anchor.get_text(" ", strip=True))
        code, title, session, mode, size_label = _parse_paper_metadata(
            raw_label,
            fname,
            fallback_code,
            fallback_title,
        )
        papers.append(
            PastYearPaper(
                file_id=file_id,
                course_code=code,
                course_title=title,
                exam_session=session,
                mode=mode,
                size_label=size_label,
                fname=fname,
                download_url=download_url,
                raw_label=raw_label,
            )
        )
    return papers


def parse_subject_links(html: str) -> list[tuple[str, str, str]]:
    """Extract `(course_code, course_title, url)` links from a `pastPaperSearch.jsp` subject listing."""
    soup = BeautifulSoup(html, "html.parser")
    scope = soup.find("table", class_="tblblue") or soup
    results: list[tuple[str, str, str]] = []
    seen_urls: set[str] = set()

    for anchor in scope.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if "pastpapersearch.jsp" not in href.lower():
            continue
        resolved = urljoin(PAST_PAPER_BASE_URL, href)
        parsed = urlparse(resolved)
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != PORTAL_HOST:
            continue
        params = parse_qs(parsed.query)
        if (params.get("reqQuery") or [""])[0] != "3":
            continue
        code = (params.get("reqUnit") or [""])[0].strip().upper()
        title = _normalize_ws((params.get("reqUnitDesc") or [""])[0])
        if not code or resolved in seen_urls:
            continue
        seen_urls.add(resolved)
        results.append((code, title, resolved))
    return results


def parse_pagination_form(html: str) -> tuple[dict[str, str], list[int]]:
    """Return `(frmSummary_hidden_fields, sorted_other_page_numbers)` from a results page."""
    soup = BeautifulSoup(html, "html.parser")
    hidden = _extract_hidden_defaults(soup)
    current_page = int(hidden.get("reqCPage") or 1) if str(hidden.get("reqCPage") or "").isdigit() else 1
    pages: set[int] = set()
    for anchor in soup.find_all("a", href=True):
        match = _CHANGE_PAGE_RE.search(str(anchor["href"]))
        if match:
            page_no = int(match.group(1))
            if page_no != current_page and page_no >= 1:
                pages.add(page_no)
    return hidden, sorted(pages)


def build_paper_filename(paper: PastYearPaper, include_file_id: bool = False) -> str:
    """Build a readable, collision-resistant Windows-safe PDF filename for a past year paper."""
    base = paper.fname.strip()
    if not base:
        session_slug = re.sub(r"\s+", "", paper.exam_session.upper()) or "EXAM"
        base = f"{paper.course_code or 'PAPER'}_{session_slug}"
    if paper.mode:
        mode_slug = re.sub(r"[^A-Z0-9]+", "_", paper.mode.upper()).strip("_")
        if mode_slug and mode_slug not in base.upper():
            base = f"{base}_{mode_slug}"
    if include_file_id and paper.file_id:
        base = f"{base}_{paper.file_id}"
    return sanitize_filename(f"{base}.pdf", max_len=110)


def resolve_past_paper_course_folder(
    course_code: str,
    course_title: str,
    courses: list[Course],
) -> tuple[str, str]:
    """Return `(course_id, folder_name)` matching an enrolled WBLE course if found, else standalone folder."""
    code = normalize_course_code(course_code)
    code_re = re.compile(rf"\b{re.escape(code)}\b", re.IGNORECASE)
    for course in courses:
        if course.folder_name and (code_re.search(course.raw_title) or code_re.search(course.folder_name)):
            return course.course_id, course.folder_name
    clean_title = _normalize_ws(course_title)
    raw_folder = f"{code} {clean_title.title()}" if clean_title else code
    return f"pyp:{code}", sanitize_filename(raw_folder, max_len=MAX_COURSE_FOLDER_LEN)


def _fetch_paginated_papers(
    client: httpx.Client,
    first_html: str,
    default_code: str = "",
    default_title: str = "",
) -> list[PastYearPaper]:
    papers = parse_past_paper_results(first_html, default_course_code=default_code, default_course_title=default_title)
    seen_ids = {p.file_id for p in papers}
    hidden, other_pages = parse_pagination_form(first_html)
    for page_no in other_pages[:_MAX_PAGINATION_PAGES]:
        form_data = dict(hidden)
        form_data["reqCPage"] = str(page_no)
        resp = _portal_fetch_guard(client, "POST", PAST_PAPER_SEARCH_URL, data=form_data)
        if resp.status_code >= 400:
            break
        page_html = _decode_portal_html(resp)
        if is_portal_login_page_html(page_html):
            raise SessionExpiredError("UTAR Student Intranet session expired during pagination.")
        for paper in parse_past_paper_results(
            page_html,
            default_course_code=default_code,
            default_course_title=default_title,
        ):
            if paper.file_id not in seen_ids:
                seen_ids.add(paper.file_id)
                papers.append(paper)
    return papers


def search_past_papers(
    client: httpx.Client,
    course_code: str,
    level: str = "",
) -> list[PastYearPaper]:
    """Search UTAR Student Intranet for past year examination papers matching `course_code`."""
    code = normalize_course_code(course_code)
    level_code = str(level or "").strip().upper()
    if level_code not in PAST_PAPER_LEVELS:
        raise ValueError(f"Unsupported level code: {level!r}")

    payload = {
        "reqKey": code,
        "reqLevel": level_code,
        "reqLevelDesc": PAST_PAPER_LEVELS[level_code] if level_code else "",
        "reqQuery": "",
        "reqCPage": "1",
        "reqUnit": "",
        "reqUnitDesc": "",
        "reqACCA": "0",
    }
    resp = _portal_fetch_guard(client, "POST", PAST_PAPER_SEARCH_URL, data=payload)
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"Portal returned HTTP {resp.status_code} searching for {code}",
            request=resp.request,
            response=resp,
        )
    html = _decode_portal_html(resp)
    if is_portal_login_page_html(html):
        raise SessionExpiredError("UTAR Student Intranet session expired.")

    papers = _fetch_paginated_papers(client, html, default_code=code)
    if not papers:
        subjects = parse_subject_links(html)
        matching_subjects = [s for s in subjects if s[0] == code]
        seen_ids: set[str] = set()
        for subj_code, subj_title, subj_url in matching_subjects:
            s_resp = _portal_fetch_guard(client, "GET", subj_url)
            if s_resp.status_code >= 400:
                continue
            s_html = _decode_portal_html(s_resp)
            if is_portal_login_page_html(s_html):
                raise SessionExpiredError("UTAR Student Intranet session expired.")
            for paper in _fetch_paginated_papers(
                client,
                s_html,
                default_code=subj_code,
                default_title=subj_title,
            ):
                if paper.file_id not in seen_ids:
                    seen_ids.add(paper.file_id)
                    papers.append(paper)

    # Filter strictly to the requested course code when a paper carries one
    exact = [p for p in papers if not p.course_code or p.course_code.upper() == code]
    return exact


def _allocate_paper_path(
    library_root: Path,
    parent_dir: Path,
    paper: PastYearPaper,
    entries: dict[str, ManifestEntry],
    key: str,
) -> Path:
    resolved_root = Path(library_root).resolve()
    active_claimed = {
        e.relative_path.replace("\\", "/").lower()
        for other_key, e in entries.items()
        if other_key != key and not e.deleted
    }

    def _check(raw_name: str) -> Path | None:
        clamped = clamp_filename_for_root(resolved_root, parent_dir, raw_name)
        candidate = ensure_study_path_within_root(resolved_root, parent_dir / clamped)
        rel_low = candidate.relative_to(resolved_root).as_posix().lower()
        if not candidate.exists() and rel_low not in active_claimed:
            return candidate
        return None

    for candidate_name in (
        build_paper_filename(paper, include_file_id=False),
        build_paper_filename(paper, include_file_id=True),
    ):
        ok = _check(candidate_name)
        if ok is not None:
            return ok

    base = Path(build_paper_filename(paper, include_file_id=True))
    for counter in range(2, 1000):
        ok = _check(f"{base.stem}_{counter}{base.suffix}")
        if ok is not None:
            return ok
    raise RuntimeError(f"Could not allocate unique filename for past paper {paper.file_id}")


def download_past_papers(
    client: httpx.Client,
    course_code: str,
    library_root: Path,
    entries: dict[str, ManifestEntry],
    courses: list[Course],
    level: str = "",
    selected_file_ids: set[str] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> ExtractSummary:
    """Download matching past year papers into `<Course>/Past Year Papers/` incrementally."""
    code = normalize_course_code(course_code)
    emit = on_progress or (lambda _msg: None)
    emit(f"Searching UTAR portal for {code} past year papers...")

    papers = search_past_papers(client, code, level=level)
    if selected_file_ids is not None:
        papers = [p for p in papers if p.file_id in selected_file_ids]

    if not papers:
        emit(f"No past year papers found for {code}.")
        return ExtractSummary(course_id=f"pyp:{code}", downloaded=0, skipped=0, updated_replaced=0, updated_conflicts=0)

    first_title = next((p.course_title for p in papers if p.course_title), "")
    course_id, course_folder = resolve_past_paper_course_folder(code, first_title, courses)
    resolved_root = Path(library_root).resolve()
    parent_dir = ensure_study_path_within_root(resolved_root, Path(course_folder) / PAST_YEAR_CATEGORY)

    downloaded = 0
    skipped = 0
    new_files: list[str] = []
    warnings: list[str] = []

    total = len(papers)
    for idx, paper in enumerate(papers, start=1):
        module_id = f"pyp:{paper.file_id}"
        key = ManifestEntry.make_key(module_id)
        existing = entries.get(key)
        if existing is not None:
            if existing.deleted:
                skipped += 1
                continue
            existing_path = ensure_study_path_within_root(resolved_root, existing.relative_path)
            if existing_path.exists():
                skipped += 1
                continue

        label = paper.exam_session or paper.fname or paper.file_id
        emit(f"Downloading ({idx}/{total}): {code} {label}...")
        try:
            resp = _portal_fetch_guard(client, "GET", paper.download_url)
        except (httpx.HTTPError, ValueError) as exc:
            warnings.append(f"Skipped {code} {label}: {exc}")
            continue

        if resp.status_code >= 400:
            warnings.append(f"HTTP {resp.status_code} downloading {code} {label}")
            continue

        content_type = resp.headers.get("content-type", "").lower()
        body = resp.content
        if "text/html" in content_type or not body.startswith(b"%PDF"):
            html_check = body.decode("windows-1252", errors="replace")
            if is_portal_login_page_html(html_check):
                raise SessionExpiredError("UTAR Student Intranet session expired during download.")
            warnings.append(f"Skipped {code} {label}: response was not a valid PDF.")
            continue

        target_path = _allocate_paper_path(resolved_root, parent_dir, paper, entries, key)
        atomic_write_bytes(target_path, body)
        rel_posix = target_path.relative_to(resolved_root).as_posix()
        sha = sha256_file(target_path)
        entries[key] = ManifestEntry(
            key=key,
            module_id=module_id,
            sub_path="",
            course_id=course_id,
            title=f"{code} {paper.exam_session} {paper.mode}".strip(),
            source_url=paper.download_url,
            remote_etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"),
            original_sha256=sha,
            category=PAST_YEAR_CATEGORY,
            relative_path=rel_posix,
            confidence="high",
            user_moved=False,
            deleted=False,
            deleted_at=None,
            updated_at=_utc_now_iso(),
            updated_badge=False,
        )
        downloaded += 1
        new_files.append(rel_posix)

    emit(f"Finished {code}: {downloaded} downloaded, {skipped} skipped.")
    return ExtractSummary(
        course_id=course_id,
        downloaded=downloaded,
        skipped=skipped,
        updated_replaced=0,
        updated_conflicts=0,
        new_files=new_files,
        warnings=warnings,
    )
