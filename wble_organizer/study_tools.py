"""Study power tools: WBLE notices/deadlines/MS Teams parser, ICS export, PDF full-text/note search, and revision summary generator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from html import escape
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.generic import DictionaryObject

from wble_organizer.manifest import list_library_files
from wble_organizer.paths import (
    atomic_write_bytes,
    ensure_study_path_within_root,
    sanitize_filename,
    validate_windows_segment,
)

COURSE_INTEL_REL_PATH = ".wble-organizer/course_intel.json"
SEARCH_DB_REL_PATH = ".wble-organizer/local/search_index.sqlite"
EXPORTS_REL_DIR = ".wble-organizer/local/exports"

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_TEAMS_CODE_RE = re.compile(
    r"(?i)(?:ms\s*teams|microsoft\s*teams|teams)\s*(?:class\s*)?code\s*[:\-–]?\s*([a-z0-9]{6,12})"
)
_DATE_TEXT_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\s+(\d{4})\b",
    re.IGNORECASE,
)
_DATE_NUM_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b")
_TIME_RANGE_RE = re.compile(
    r"\b(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?)\s*[-–to]+\s*(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm))\b",
    re.IGNORECASE,
)
_TIME_SINGLE_RE = re.compile(r"\b(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm))\b", re.IGNORECASE)
_VENUE_RE = re.compile(
    r"(?i)\bvenue(?:\s*\([^)]{0,40}\))?\s*:\s*([^\n;|]{2,100})"
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_NON_USER_ANNOT_SUBTYPES = frozenset({"/Link", "/Widget", "/Popup"})

_NOTICE_KEYWORDS = (
    "notice",
    "reminder",
    "test",
    "exam",
    "final exam",
    "due",
    "deadline",
    "submit",
    "submission",
    "replacement",
    "cancelled",
    "cancel",
    "postpone",
    "postponement",
    "no class",
    "online class",
    "teams",
    "venue",
    "inquiry",
    "inquiries",
    "bar list",
    "coursework",
)

_RESOURCE_NOTICE_KEYWORDS = (
    "due date",
    "no class",
    "postponement",
    "postpone",
    "online class",
    "notice for",
    "teams class code",
    "teams code",
    "replacement class",
    "replacement lecture",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_ws(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _resolve_pdf_obj(obj: Any) -> Any:
    return obj.get_object() if hasattr(obj, "get_object") else obj


def _pdf_str(obj: Any) -> str:
    resolved = _resolve_pdf_obj(obj)
    if resolved is None:
        return ""
    return str(resolved)


def _parse_single_time(raw: str, fallback_ampm: str = "") -> str | None:
    text = (raw or "").strip().lower().replace(".", ":")
    if not text:
        return None
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", text)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or "0")
    ampm = m.group(3) or fallback_ampm.lower()
    if minute < 0 or minute > 59:
        return None
    if ampm == "pm":
        if 1 <= hour <= 11:
            hour += 12
    elif ampm == "am":
        if hour == 12:
            hour = 0
    if hour < 0 or hour > 23:
        return None
    return f"{hour:02d}:{minute:02d}"


def _extract_dates(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for m in _DATE_TEXT_RE.finditer(text):
        day = int(m.group(1))
        month = _MONTHS.get(m.group(2).lower(), 0)
        year = int(m.group(3))
        try:
            iso = datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            continue
        if iso not in seen:
            seen.add(iso)
            found.append(iso)
    for m in _DATE_NUM_RE.finditer(text):
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            iso = datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            continue
        if iso not in seen:
            seen.add(iso)
            found.append(iso)
    return found


def _extract_time_info(text: str) -> tuple[str | None, str | None, str]:
    rng = _TIME_RANGE_RE.search(text)
    if rng:
        raw_start, raw_end = rng.group(1).strip(), rng.group(2).strip()
        end_ampm_m = re.search(r"(am|pm)$", raw_end, re.IGNORECASE)
        end_ampm = end_ampm_m.group(1) if end_ampm_m else ""
        start_iso = _parse_single_time(raw_start, fallback_ampm=end_ampm)
        end_iso = _parse_single_time(raw_end)
        if start_iso and end_iso:
            return start_iso, end_iso, f"{raw_start} - {raw_end}"
    single = _TIME_SINGLE_RE.search(text)
    if single:
        raw_t = single.group(1).strip()
        start_iso = _parse_single_time(raw_t)
        if start_iso:
            return start_iso, None, raw_t
    return None, None, ""


def _extract_venue(text: str) -> str:
    m = _VENUE_RE.search(text)
    if not m:
        return ""
    venue = _normalize_ws(m.group(1)).strip(" .,-–")
    for stop in (" Dear ", " Please ", " If ", " Note:", " Thank "):
        idx = venue.find(stop)
        if idx > 3:
            venue = venue[:idx].strip(" .,-–")
    return venue[:100]


def _classify_notice_kind(text: str, activity_classes: set[str]) -> str:
    low = text.lower()
    if "assignment" in activity_classes:
        return "assignment"
    if "quiz" in activity_classes:
        return "test"
    if any(k in low for k in ("replacement lecture", "replacement class", "replacement")):
        return "replacement"
    if any(k in low for k in ("no class", "cancelled", "cancellation", "postpone", "postponement")):
        return "cancellation"
    if any(k in low for k in ("test (", "notice for test", "final exam", "examination", "midterm")):
        return "test"
    if any(k in low for k in ("assignment", "submission", "due date", "due at", "deadline")):
        return "assignment"
    if _TEAMS_CODE_RE.search(text) or "teams class code" in low:
        return "teams"
    return "notice"


def _notice_title_from_text(text: str, raw_title: str = "") -> str:
    candidate = _normalize_ws(raw_title) if raw_title else ""
    if not candidate:
        head = text.split("Dear students", 1)[0].strip()
        if not head:
            head = text
        head = _normalize_ws(head)
        if len(head) > 120:
            head = head[:117].rstrip() + "..."
        candidate = head
    return candidate[:140]


def _extract_notice_record(
    text: str,
    activity_classes: set[str],
    section_index: int,
    *,
    explicit_title: str = "",
) -> dict[str, Any]:
    dates = _extract_dates(text)
    primary_date = dates[0] if dates else ""
    low = text.lower()
    if "replacement lecture will be conducted" in low:
        after = text[low.index("replacement lecture will be conducted") :]
        repl_dates = _extract_dates(after)
        if repl_dates:
            primary_date = repl_dates[0]
            time_source = after
        else:
            time_source = text
    elif "will be conducted as follows" in low:
        after = text[low.index("will be conducted as follows") :]
        cond_dates = _extract_dates(after)
        if cond_dates:
            primary_date = cond_dates[0]
        time_source = after
    else:
        time_source = text

    start_time, end_time, time_raw = _extract_time_info(time_source)
    if not start_time and time_source != text:
        start_time, end_time, time_raw = _extract_time_info(text)

    venue = _extract_venue(time_source) or _extract_venue(text)
    kind = _classify_notice_kind(text, activity_classes)
    title = _notice_title_from_text(text, explicit_title)
    summary = _normalize_ws(text)
    if len(summary) > 360:
        summary = summary[:357].rstrip() + "..."

    return {
        "kind": kind,
        "title": title,
        "summary": summary,
        "date_iso": primary_date,
        "all_dates": dates[:6],
        "start_time": start_time or "",
        "end_time": end_time or "",
        "time_raw": time_raw,
        "venue": venue,
        "section_index": section_index,
    }


def parse_course_intel(
    html: str,
    course_id: str,
    course_folder: str,
    raw_title: str,
) -> dict[str, Any]:
    """Extract MS Teams codes, deadlines, test/replacement notices, and assignments from a WBLE course page."""
    teams_codes: list[str] = []
    seen_codes: set[str] = set()
    notices: list[dict[str, Any]] = []
    seen_notices: set[tuple[str, str]] = set()

    if html and html.strip():
        soup = BeautifulSoup(html, "html.parser")
        for section in soup.select('tr[id^="section-"]'):
            sec_id = str(section.get("id") or "")
            m_sec = re.match(r"^section-(\d+)$", sec_id)
            section_index = int(m_sec.group(1)) if m_sec else 0

            for activity in section.select("li.activity"):
                classes = set(activity.get("class") or [])
                clone_text = _normalize_ws(activity.get_text(" "))
                if not clone_text:
                    continue

                for m_code in _TEAMS_CODE_RE.finditer(clone_text):
                    code = m_code.group(1).strip()
                    if code.lower() not in seen_codes:
                        seen_codes.add(code.lower())
                        teams_codes.append(code)

                low = clone_text.lower()
                if "assignment" in classes or "quiz" in classes:
                    link = activity.select_one("a[href]")
                    explicit_title = ""
                    if link is not None:
                        for hidden in link.select(".accesshide"):
                            hidden.decompose()
                        explicit_title = _normalize_ws(link.get_text(" "))
                    rec = _extract_notice_record(
                        clone_text, classes, section_index, explicit_title=explicit_title
                    )
                    key = (rec["title"].lower(), rec["date_iso"])
                    if key not in seen_notices:
                        seen_notices.add(key)
                        notices.append(rec)
                elif "label" in classes:
                    if len(clone_text) > 40 or any(kw in low for kw in _NOTICE_KEYWORDS):
                        rec = _extract_notice_record(clone_text, classes, section_index)
                        key = (rec["title"].lower(), rec["date_iso"])
                        if key not in seen_notices:
                            seen_notices.add(key)
                            notices.append(rec)
                elif "resource" in classes:
                    if any(kw in low for kw in _RESOURCE_NOTICE_KEYWORDS):
                        link = activity.select_one("a[href]")
                        explicit_title = ""
                        if link is not None:
                            for hidden in link.select(".accesshide"):
                                hidden.decompose()
                            explicit_title = _normalize_ws(link.get_text(" "))
                        rec = _extract_notice_record(
                            clone_text, classes, section_index, explicit_title=explicit_title
                        )
                        key = (rec["title"].lower(), rec["date_iso"])
                        if key not in seen_notices:
                            seen_notices.add(key)
                            notices.append(rec)

    notices.sort(
        key=lambda n: (
            0 if n.get("date_iso") else 1,
            n.get("date_iso") or "9999-99-99",
            n.get("section_index", 0),
        )
    )
    return {
        "course_id": str(course_id),
        "course_folder": str(course_folder),
        "raw_title": str(raw_title),
        "updated_at": _utc_now_iso(),
        "teams_codes": teams_codes,
        "notices": notices,
    }


def load_course_intel(library_root: Path) -> dict[str, dict[str, Any]]:
    path = Path(library_root) / COURSE_INTEL_REL_PATH
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def save_course_intel(library_root: Path, data: dict[str, dict[str, Any]]) -> None:
    path = Path(library_root) / COURSE_INTEL_REL_PATH
    payload = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    atomic_write_bytes(path, payload.encode("utf-8"))


def _ics_escape(value: str) -> str:
    cleaned = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    m = re.match(r"^(\d{1,2}):(\d{2})$", (value or "").strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def generate_ics_content(
    events: list[dict[str, Any]],
    cal_name: str = "UTAR WBLE Organizer",
) -> str:
    """Build a valid RFC 5545 `.ics` calendar string with CRLF line endings."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//WBLE Organizer//UTAR Study Library//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ics_escape(cal_name)}",
    ]

    for idx, ev in enumerate(events):
        date_iso = str(ev.get("date_iso") or "").strip()
        if not date_iso:
            continue
        try:
            base_date = datetime.strptime(date_iso, "%Y-%m-%d")
        except ValueError:
            continue

        title = str(ev.get("summary") or ev.get("title") or "UTAR Event").strip()
        description = str(ev.get("description") or "").strip()
        location = str(ev.get("location") or ev.get("venue") or "").strip()
        rrule = str(ev.get("rrule") or "").strip()
        uid_src = f"{idx}|{date_iso}|{ev.get('start_time','')}|{title}"
        uid_hash = hashlib.sha256(uid_src.encode("utf-8")).hexdigest()[:20]

        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{uid_hash}@wble-organizer.local")
        lines.append(f"DTSTAMP:{stamp}")

        start_hm = _parse_hhmm(str(ev.get("start_time") or ""))
        if start_hm is not None:
            dt_start = base_date.replace(hour=start_hm[0], minute=start_hm[1])
            end_hm = _parse_hhmm(str(ev.get("end_time") or ""))
            if end_hm is not None:
                dt_end = base_date.replace(hour=end_hm[0], minute=end_hm[1])
                if dt_end <= dt_start:
                    dt_end = dt_start + timedelta(hours=1)
            else:
                dt_end = dt_start + timedelta(hours=1)
            lines.append(f"DTSTART:{dt_start.strftime('%Y%m%dT%H%M%S')}")
            lines.append(f"DTEND:{dt_end.strftime('%Y%m%dT%H%M%S')}")
        else:
            lines.append(f"DTSTART;VALUE=DATE:{base_date.strftime('%Y%m%d')}")
            lines.append(f"DTEND;VALUE=DATE:{(base_date + timedelta(days=1)).strftime('%Y%m%d')}")

        if rrule:
            lines.append(f"RRULE:{rrule}")
        lines.append(f"SUMMARY:{_ics_escape(title)}")
        if description:
            lines.append(f"DESCRIPTION:{_ics_escape(description)}")
        if location:
            lines.append(f"LOCATION:{_ics_escape(location)}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def build_deadlines_ics_events(
    intel_map: dict[str, dict[str, Any]],
    course_id: str = "",
) -> list[dict[str, Any]]:
    """Convert stored course intel notices with dates into ICS event dicts."""
    events: list[dict[str, Any]] = []
    for cid, info in sorted(intel_map.items()):
        if course_id and cid != course_id:
            continue
        folder = str(info.get("course_folder") or cid)
        for notice in info.get("notices") or []:
            date_iso = str(notice.get("date_iso") or "").strip()
            if not date_iso:
                continue
            kind = str(notice.get("kind") or "notice").capitalize()
            title = str(notice.get("title") or "Notice").strip()
            events.append(
                {
                    "date_iso": date_iso,
                    "start_time": str(notice.get("start_time") or ""),
                    "end_time": str(notice.get("end_time") or ""),
                    "summary": f"[{folder}] {title}",
                    "description": f"{kind}: {notice.get('summary') or ''}".strip(),
                    "location": str(notice.get("venue") or ""),
                }
            )
    return events


def _extract_page_note_texts(page: Any) -> list[str]:
    notes: list[str] = []
    annots_raw = _resolve_pdf_obj(page.get("/Annots"))
    if not annots_raw:
        return notes
    seen_popups: set[int] = set()
    for ref in annots_raw:
        obj = _resolve_pdf_obj(ref)
        if not isinstance(obj, DictionaryObject):
            continue
        subtype = _pdf_str(obj.get("/Subtype"))
        if subtype in _NON_USER_ANNOT_SUBTYPES:
            continue
        contents = _normalize_ws(_pdf_str(obj.get("/Contents")))
        if contents:
            notes.append(contents)
        if "/Popup" in obj:
            popup_obj = _resolve_pdf_obj(obj.raw_get("/Popup"))
            if isinstance(popup_obj, DictionaryObject) and id(popup_obj) not in seen_popups:
                seen_popups.add(id(popup_obj))
                pop_contents = _normalize_ws(_pdf_str(popup_obj.get("/Contents")))
                if pop_contents and pop_contents != contents:
                    notes.append(pop_contents)
    return notes


def _open_search_db(db_path: Path) -> tuple[sqlite3.Connection, bool]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS indexed_files (
            rel_path TEXT PRIMARY KEY,
            course_folder TEXT NOT NULL,
            category TEXT NOT NULL,
            filename TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size_bytes INTEGER NOT NULL,
            page_count INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS page_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT NOT NULL,
            page_num INTEGER NOT NULL,
            source_kind TEXT NOT NULL,
            content TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_page_entries_rel ON page_entries(rel_path)")
    use_fts5 = True
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5(
                rel_path UNINDEXED,
                page_num UNINDEXED,
                source_kind UNINDEXED,
                content
            )
            """
        )
    except sqlite3.OperationalError:
        use_fts5 = False
    return conn, use_fts5


def _delete_indexed_file(conn: sqlite3.Connection, rel_path: str, use_fts5: bool) -> None:
    conn.execute("DELETE FROM indexed_files WHERE rel_path = ?", (rel_path,))
    conn.execute("DELETE FROM page_entries WHERE rel_path = ?", (rel_path,))
    if use_fts5:
        conn.execute("DELETE FROM page_fts WHERE rel_path = ?", (rel_path,))


def refresh_search_index(library_root: Path) -> dict[str, int]:
    """Incrementally update `.wble-organizer/local/search_index.sqlite` for all study PDFs."""
    root = Path(library_root).resolve()
    db_path = root / SEARCH_DB_REL_PATH
    lib_files = [lf for lf in list_library_files(root, {}) if lf.filename.lower().endswith(".pdf")]
    disk_by_rel = {lf.relative_path: lf for lf in lib_files}

    conn, use_fts5 = _open_search_db(db_path)
    updated_count = 0
    removed_count = 0
    try:
        existing_rows = {
            row[0]: (int(row[1]), int(row[2]))
            for row in conn.execute("SELECT rel_path, mtime_ns, size_bytes FROM indexed_files").fetchall()
        }

        for stale_rel in set(existing_rows.keys()) - set(disk_by_rel.keys()):
            _delete_indexed_file(conn, stale_rel, use_fts5)
            removed_count += 1

        for rel_path, lf in disk_by_rel.items():
            try:
                abs_path = ensure_study_path_within_root(root, rel_path)
                st = abs_path.stat()
            except (OSError, ValueError):
                continue

            prev = existing_rows.get(rel_path)
            if prev is not None and prev == (st.st_mtime_ns, st.st_size):
                continue

            _delete_indexed_file(conn, rel_path, use_fts5)
            page_count = 0
            entries_to_insert: list[tuple[str, int, str, str]] = []
            try:
                reader = PdfReader(str(abs_path))
                page_count = len(reader.pages)
                for idx, page in enumerate(reader.pages, start=1):
                    try:
                        text = _normalize_ws(page.extract_text() or "")
                    except Exception:
                        text = ""
                    if text:
                        entries_to_insert.append((rel_path, idx, "text", text))
                    note_texts = _extract_page_note_texts(page)
                    if note_texts:
                        entries_to_insert.append((rel_path, idx, "note", " | ".join(note_texts)))
            except Exception:
                pass

            conn.execute(
                """
                INSERT INTO indexed_files (rel_path, course_folder, category, filename, mtime_ns, size_bytes, page_count)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (rel_path, lf.course_folder, lf.category, lf.filename, st.st_mtime_ns, st.st_size, page_count),
            )
            if entries_to_insert:
                conn.executemany(
                    "INSERT INTO page_entries (rel_path, page_num, source_kind, content) VALUES (?, ?, ?, ?)",
                    entries_to_insert,
                )
                if use_fts5:
                    conn.executemany(
                        "INSERT INTO page_fts (rel_path, page_num, source_kind, content) VALUES (?, ?, ?, ?)",
                        entries_to_insert,
                    )
            updated_count += 1

        conn.commit()
        total_indexed = int(conn.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0])
    finally:
        conn.close()

    return {
        "indexed_files": total_indexed,
        "updated_files": updated_count,
        "removed_files": removed_count,
    }


def _build_snippet(content: str, tokens: list[str], max_len: int = 180) -> str:
    text = _normalize_ws(content)
    if len(text) <= max_len:
        return text
    low = text.lower()
    pos = -1
    for tok in tokens:
        idx = low.find(tok.lower())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return text[: max_len - 3].rstrip() + "..."
    half = max_len // 2
    start = max(0, pos - half)
    end = min(len(text), start + max_len)
    if end - start < max_len:
        start = max(0, end - max_len)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."
    return snippet


def search_pdf_library(
    library_root: Path,
    query: str,
    *,
    course_folder: str = "",
    notes_only: bool = False,
    limit: int = 40,
) -> dict[str, Any]:
    """Search PDF body text and Edge annotation notes across the study library."""
    root = Path(library_root).resolve()
    raw_query = (query or "").strip()
    stats = refresh_search_index(root)
    tokens = _TOKEN_RE.findall(raw_query)
    if not tokens:
        return {"ok": True, "query": raw_query, "stats": stats, "results": []}

    db_path = root / SEARCH_DB_REL_PATH
    conn, use_fts5 = _open_search_db(db_path)
    results: list[dict[str, Any]] = []
    safe_limit = max(1, min(int(limit or 40), 200))
    course_filter = (course_folder or "").strip()

    try:
        if use_fts5:
            fts_expr = " AND ".join(f'"{tok}"*' for tok in tokens)
            sql = [
                "SELECT f.rel_path, f.course_folder, f.category, f.filename, p.page_num, p.source_kind, p.content",
                "FROM page_fts p",
                "JOIN indexed_files f ON f.rel_path = p.rel_path",
                "WHERE page_fts MATCH ?",
            ]
            params: list[Any] = [fts_expr]
            if course_filter:
                sql.append("AND f.course_folder = ?")
                params.append(course_filter)
            if notes_only:
                sql.append("AND p.source_kind = 'note'")
            sql.append("ORDER BY CASE WHEN p.source_kind = 'note' THEN 0 ELSE 1 END, rank, f.filename, p.page_num")
            sql.append("LIMIT ?")
            params.append(safe_limit)
            rows = conn.execute(" ".join(sql), params).fetchall()
        else:
            sql = [
                "SELECT f.rel_path, f.course_folder, f.category, f.filename, p.page_num, p.source_kind, p.content",
                "FROM page_entries p",
                "JOIN indexed_files f ON f.rel_path = p.rel_path",
                "WHERE 1 = 1",
            ]
            params = []
            for tok in tokens:
                sql.append("AND LOWER(p.content) LIKE ?")
                params.append(f"%{tok.lower()}%")
            if course_filter:
                sql.append("AND f.course_folder = ?")
                params.append(course_filter)
            if notes_only:
                sql.append("AND p.source_kind = 'note'")
            sql.append("ORDER BY CASE WHEN p.source_kind = 'note' THEN 0 ELSE 1 END, f.filename, p.page_num")
            sql.append("LIMIT ?")
            params.append(safe_limit)
            rows = conn.execute(" ".join(sql), params).fetchall()

        for rel_path, c_folder, category, filename, page_num, source_kind, content in rows:
            results.append(
                {
                    "relative_path": str(rel_path),
                    "course_folder": str(c_folder),
                    "category": str(category),
                    "filename": str(filename),
                    "page_num": int(page_num),
                    "source_kind": str(source_kind),
                    "snippet": _build_snippet(str(content), tokens),
                }
            )
    finally:
        conn.close()

    return {"ok": True, "query": raw_query, "stats": stats, "results": results}


def _annot_bbox(obj: DictionaryObject) -> tuple[float, float, float, float] | None:
    quads = _resolve_pdf_obj(obj.get("/QuadPoints"))
    if quads and len(quads) >= 8:
        try:
            xs = [float(quads[i]) for i in range(0, len(quads) - 1, 2)]
            ys = [float(quads[i + 1]) for i in range(0, len(quads) - 1, 2)]
            return min(xs), min(ys), max(xs), max(ys)
        except (TypeError, ValueError):
            pass
    rect = _resolve_pdf_obj(obj.get("/Rect"))
    if rect and len(rect) >= 4:
        try:
            x0, y0, x1, y1 = float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])
            return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
        except (TypeError, ValueError):
            pass
    return None


def _extract_quoted_text_in_bbox(page: Any, bbox: tuple[float, float, float, float], pad: float = 6.0) -> str:
    min_x, min_y, max_x, max_y = bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad
    chunks: list[str] = []

    def _visitor(text: str, cm: Any, tm: Any, font_dict: Any, font_size: Any) -> None:
        if not text or not text.strip():
            return
        try:
            tx, ty = float(tm[4]), float(tm[5])
        except Exception:
            return
        if min_x <= tx <= max_x and min_y <= ty <= max_y:
            chunks.append(text)

    try:
        page.extract_text(visitor_text=_visitor)
    except Exception:
        return ""
    return _normalize_ws(" ".join(chunks))


def extract_pdf_annotations_detail(pdf_path: Path) -> list[dict[str, Any]]:
    """Extract detailed user annotations (notes, highlights, best-effort quoted text) from a PDF."""
    details: list[dict[str, Any]] = []
    reader = PdfReader(str(pdf_path))
    for page_num, page in enumerate(reader.pages, start=1):
        annots_raw = _resolve_pdf_obj(page.get("/Annots"))
        if not annots_raw:
            continue
        for ref in annots_raw:
            obj = _resolve_pdf_obj(ref)
            if not isinstance(obj, DictionaryObject):
                continue
            subtype_raw = _pdf_str(obj.get("/Subtype"))
            if not subtype_raw or subtype_raw in _NON_USER_ANNOT_SUBTYPES:
                continue
            subtype = subtype_raw.lstrip("/")
            note = _normalize_ws(_pdf_str(obj.get("/Contents")))
            if not note and "/Popup" in obj:
                popup_obj = _resolve_pdf_obj(obj.raw_get("/Popup"))
                if isinstance(popup_obj, DictionaryObject):
                    note = _normalize_ws(_pdf_str(popup_obj.get("/Contents")))
            quoted_text = ""
            if subtype in ("Highlight", "Underline", "Squiggly", "StrikeOut"):
                bbox = _annot_bbox(obj)
                if bbox is not None:
                    quoted_text = _extract_quoted_text_in_bbox(page, bbox)
            author = _normalize_ws(_pdf_str(obj.get("/T")))
            modified = _normalize_ws(_pdf_str(obj.get("/M")))
            details.append(
                {
                    "page_num": page_num,
                    "subtype": subtype,
                    "note": note,
                    "quoted_text": quoted_text,
                    "author": author,
                    "modified": modified,
                }
            )
    return details


def _render_revision_markdown(course_folder: str, grouped: list[dict[str, Any]], total_annots: int) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# {course_folder} — Revision Summary",
        "",
        f"Generated by WBLE Organizer on {now_str} · {len(grouped)} annotated PDF(s) · {total_annots} highlight(s)/note(s).",
        "",
    ]
    if not grouped:
        lines.append("_No highlights or sticky notes were found in this course folder yet._")
        lines.append("")
        return "\n".join(lines)

    current_cat: str | None = None
    for item in grouped:
        if item["category"] != current_cat:
            current_cat = item["category"]
            lines.append(f"## {current_cat}")
            lines.append("")
        lines.append(f"### {item['filename']}")
        lines.append("")
        for ann in item["annotations"]:
            label = f"**Page {ann['page_num']} · {ann['subtype']}**"
            parts = [label]
            if ann["quoted_text"]:
                parts.append(f"> {ann['quoted_text']}")
            if ann["note"]:
                parts.append(f"Note: {ann['note']}")
            elif not ann["quoted_text"]:
                parts.append("_(Annotation marker without text content)_")
            lines.append("- " + "\n  ".join(parts))
        lines.append("")
    return "\n".join(lines)


def _render_revision_html(course_folder: str, grouped: list[dict[str, Any]], total_annots: int) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    title = escape(f"{course_folder} — Revision Summary")
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\';">',
        f"<title>{title}</title>",
        "<style>",
        "body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;max-width:860px;margin:32px auto;padding:0 20px;color:#111827;line-height:1.55;background:#f8fafc;}",
        "h1{margin:0 0 6px;font-size:1.75rem;} .meta{color:#4b5563;font-size:.9rem;margin-bottom:28px;}",
        "h2{margin:28px 0 10px;padding-bottom:6px;border-bottom:1px solid #d1d5db;font-size:1.25rem;color:#1d4ed8;}",
        "section{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:16px 20px;margin-bottom:16px;}",
        "h3{margin:0 0 12px;font-size:1.05rem;} ul{margin:0;padding-left:18px;} li{margin-bottom:10px;}",
        ".tag{display:inline-block;background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;border-radius:999px;padding:1px 8px;font-size:.75rem;font-weight:600;margin-right:6px;}",
        "blockquote{margin:6px 0 4px;padding:6px 10px;border-left:3px solid #f59e0b;background:#fffbeb;border-radius:4px;font-style:italic;}",
        ".note{margin:4px 0 0;color:#111827;} .empty{color:#6b7280;font-style:italic;}",
        "@media print{body{background:#fff;margin:0;} section{break-inside:avoid;border-color:#ccc;}}",
        "</style></head><body>",
        f"<h1>{title}</h1>",
        f'<p class="meta">Generated by WBLE Organizer on {escape(now_str)} &middot; {len(grouped)} annotated PDF(s) &middot; {total_annots} highlight(s)/note(s).</p>',
    ]
    if not grouped:
        parts.append('<p class="empty">No highlights or sticky notes were found in this course folder yet.</p>')
    else:
        current_cat: str | None = None
        for item in grouped:
            if item["category"] != current_cat:
                current_cat = item["category"]
                parts.append(f"<h2>{escape(current_cat)}</h2>")
            parts.append(f"<section><h3>{escape(item['filename'])}</h3><ul>")
            for ann in item["annotations"]:
                parts.append(
                    f'<li><span class="tag">Page {int(ann["page_num"])} &middot; {escape(ann["subtype"])}</span>'
                )
                if ann["quoted_text"]:
                    parts.append(f"<blockquote>{escape(ann['quoted_text'])}</blockquote>")
                if ann["note"]:
                    parts.append(f'<p class="note">{escape(ann["note"])}</p>')
                elif not ann["quoted_text"]:
                    parts.append('<p class="empty">Annotation marker without text content</p>')
                parts.append("</li>")
            parts.append("</ul></section>")
    parts.append("</body></html>\n")
    return "\n".join(parts)


def export_course_revision_summary(
    library_root: Path,
    course_folder: str,
    output_format: str = "md",
) -> dict[str, Any]:
    """Compile all Edge PDF highlights and notes in `course_folder` into a Markdown or HTML revision sheet."""
    root = Path(library_root).resolve()
    clean_course = validate_windows_segment(course_folder)
    course_dir = ensure_study_path_within_root(root, clean_course)
    if not course_dir.is_dir():
        raise FileNotFoundError(f"Course folder not found: {clean_course}")

    fmt = (output_format or "md").strip().lower()
    if fmt not in ("md", "html"):
        raise ValueError(f"Unsupported revision summary format: {output_format!r}")

    pdfs = [
        lf
        for lf in list_library_files(root, {})
        if lf.course_folder == clean_course and lf.filename.lower().endswith(".pdf")
    ]
    pdfs.sort(key=lambda f: (f.category.lower(), f.filename.lower()))

    grouped: list[dict[str, Any]] = []
    total_annots = 0
    for lf in pdfs:
        abs_pdf = ensure_study_path_within_root(root, lf.relative_path)
        try:
            annots = extract_pdf_annotations_detail(abs_pdf)
        except Exception:
            continue
        if not annots:
            continue
        total_annots += len(annots)
        grouped.append(
            {
                "category": lf.category,
                "filename": lf.filename,
                "relative_path": lf.relative_path,
                "annotations": annots,
            }
        )

    if fmt == "html":
        content = _render_revision_html(clean_course, grouped, total_annots)
    else:
        content = _render_revision_markdown(clean_course, grouped, total_annots)

    out_name = sanitize_filename(f"{clean_course} - Revision Summary.{fmt}", max_len=120)
    rel_posix = f"{clean_course}/Others/{out_name}"
    out_path = ensure_study_path_within_root(root, rel_posix)
    atomic_write_bytes(out_path, content.encode("utf-8"))

    return {
        "ok": True,
        "relative_path": rel_posix,
        "course_folder": clean_course,
        "format": fmt,
        "pdf_count": len(grouped),
        "annotation_count": total_annots,
    }
