"""UTAR Student Intranet class and final exam timetable fetcher and resilient HTML parsers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import unescape
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup
import httpx

from wble_organizer.models import SessionExpiredError
from wble_organizer.past_paper import (
    _decode_portal_html,
    _portal_fetch_guard,
    _validate_portal_url,
    extract_course_codes,
    is_portal_login_page_html,
)
from wble_organizer.paths import atomic_write_bytes, ensure_study_path_within_root

TIMETABLE_REL_PATH = ".wble-organizer/timetable.json"
CLASS_TIMETABLE_URL = "https://portal.utar.edu.my/stuIntranet/timetable/index.jsp"
EXAM_TIMETABLE_URL = "https://portal.utar.edu.my/stuIntranet/examination/examTimetable/examTimetableView.jsp?status=M"
EXAM_TIMETABLE_INDEX_URL = "https://portal.utar.edu.my/stuIntranet/examination/examTimetable/index.jsp?status=M"
AUTH_SLIP_URL = "https://portal.utar.edu.my/stuIntranet/examination/authorizationSlip/authSlip.jsp"
AUTH_SLIP_FOLDER = "UTAR Exams"

_LOCKED_MARKERS: tuple[str, ...] = (
    "not available",
    "locked",
    "not open",
    "not been released",
    "not released",
    "closed",
    "no record",
    "no timetable",
)
_STATEMENT_URL_RE = re.compile(r"getStatement\.jsp\?[^\s'\"<>)]+", re.IGNORECASE)
_ACTIVE_TAGS = ("script", "noscript", "iframe", "frame", "object", "embed")
_STATEMENT_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" '
    "content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none';\">"
)

_MAX_FRAME_HOPS = 2
_DAY_MAP: dict[str, tuple[str, str, int]] = {
    "mon": ("Monday", "MO", 0),
    "monday": ("Monday", "MO", 0),
    "tue": ("Tuesday", "TU", 1),
    "tues": ("Tuesday", "TU", 1),
    "tuesday": ("Tuesday", "TU", 1),
    "wed": ("Wednesday", "WE", 2),
    "wednesday": ("Wednesday", "WE", 2),
    "thu": ("Thursday", "TH", 3),
    "thur": ("Thursday", "TH", 3),
    "thurs": ("Thursday", "TH", 3),
    "thursday": ("Thursday", "TH", 3),
    "fri": ("Friday", "FR", 4),
    "friday": ("Friday", "FR", 4),
    "sat": ("Saturday", "SA", 5),
    "saturday": ("Saturday", "SA", 5),
    "sun": ("Sunday", "SU", 6),
    "sunday": ("Sunday", "SU", 6),
}
_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_AMPM_PATTERN = r"(?:a\.?\s*m\.?|p\.?\s*m\.?)"
_TIME_TOKEN_PATTERN = rf"(?:\d{{1,2}}[:.]\d{{2}}\s*{_AMPM_PATTERN}?|\d{{4}}|\d{{1,2}}\s*{_AMPM_PATTERN})"
_TIME_RANGE_RE = re.compile(
    rf"\b({_TIME_TOKEN_PATTERN})\s*(?:[-–—]|\bto\b)\s*({_TIME_TOKEN_PATTERN})\b",
    re.IGNORECASE,
)
_TIME_SINGLE_RE = re.compile(
    rf"\b(\d{{1,2}}(?:[:.]\d{{2}})?\s*{_AMPM_PATTERN})\b",
    re.IGNORECASE,
)
_DATE_DMY_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b")
_DATE_YMD_RE = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
_DATE_WORD_RE = re.compile(
    r"\b(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\s+(20\d{2})\b",
    re.IGNORECASE,
)
_TYPE_TOKEN_RE = re.compile(r"\b(L|T|P|O|Lecture|Tutorial|Practical|Lab)\b", re.IGNORECASE)
_VENUE_TOKEN_RE = re.compile(r"\b([A-Z]{2,4}\s?\d{3}[A-Z]?|ONLINE|ZOOM|TEAMS)\b", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _parse_time_24(raw: str, fallback_ampm: str = "") -> str:
    text = (raw or "").strip().lower().replace(".", "")
    text = re.sub(r"\s+", " ", text)
    # 4-digit 24-hour format (e.g. 0900, 1430)
    m4 = re.match(r"^(\d{2})(\d{2})$", text)
    if m4:
        hour, minute = int(m4.group(1)), int(m4.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
        return ""
    text = text.replace(" ", "")
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?(am|pm)?$", text)
    if not m:
        # Handle dot-separated time after stripping dots above by retrying from original
        orig = (raw or "").strip().lower()
        orig = re.sub(r"a\.?\s*m\.?", "am", orig)
        orig = re.sub(r"p\.?\s*m\.?", "pm", orig)
        orig = orig.replace(".", ":").replace(" ", "")
        m = re.match(r"^(\d{1,2})(?::(\d{2}))?(am|pm)?$", orig)
        if not m:
            return ""
    hour = int(m.group(1))
    minute = int(m.group(2) or "0")
    ampm = m.group(3) or re.sub(r"[^ap]", "", (fallback_ampm or "").lower())
    if ampm == "a":
        ampm = "am"
    elif ampm == "p":
        ampm = "pm"
    if not (0 <= minute <= 59):
        return ""
    if ampm == "pm" and 1 <= hour <= 11:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23):
        return ""
    return f"{hour:02d}:{minute:02d}"


def _parse_time_range(raw: str) -> tuple[str, str]:
    rng = _TIME_RANGE_RE.search(raw or "")
    if rng:
        s_raw, e_raw = rng.group(1).strip(), rng.group(2).strip()
        ampm_m = re.search(rf"({_AMPM_PATTERN})$", e_raw, re.IGNORECASE)
        fallback = ampm_m.group(1) if ampm_m else ""
        return _parse_time_24(s_raw, fallback), _parse_time_24(e_raw)
    single = _TIME_SINGLE_RE.search(raw or "")
    if single:
        return _parse_time_24(single.group(1)), ""
    return "", ""


def _parse_date_iso(raw: str) -> str:
    text = raw or ""
    m = _DATE_YMD_RE.search(text)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = _DATE_WORD_RE.search(text)
    if m:
        month = _MONTHS.get(m.group(2).lower(), 0)
        try:
            return datetime(int(m.group(3)), month, int(m.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = _DATE_DMY_RE.search(text)
    if m:
        try:
            return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def _norm_day(raw: str) -> str:
    cleaned = _norm(raw).lower().strip(".:,-")
    if cleaned in _DAY_MAP:
        return _DAY_MAP[cleaned][0]
    for token in cleaned.split():
        if token in _DAY_MAP:
            return _DAY_MAP[token][0]
    return ""


def _norm_session_type(raw: str) -> str:
    t = _norm(raw).upper()
    if t in ("L", "LEC", "LECTURE"):
        return "Lecture"
    if t in ("T", "TUT", "TUTORIAL"):
        return "Tutorial"
    if t in ("P", "PRAC", "PRACTICAL", "LAB"):
        return "Practical"
    if t in ("O", "OT", "OTHER"):
        return "Other"
    return _norm(raw)


def _fetch_portal_page_following_frames(client: httpx.Client, url: str) -> str:
    current_url = url
    for _ in range(_MAX_FRAME_HOPS + 1):
        resp = _portal_fetch_guard(client, "GET", current_url)
        resp.raise_for_status()
        html = _decode_portal_html(resp)
        if is_portal_login_page_html(html):
            raise SessionExpiredError("UTAR Student Intranet session expired while loading timetable.")
        soup = BeautifulSoup(html, "html.parser")
        if soup.select("table"):
            return html
        frame = None
        for candidate in soup.select("frame[src], iframe[src]"):
            src = str(candidate.get("src") or "").strip()
            name = str(candidate.get("name") or "").lower()
            src_low = src.lower()
            if not src or src_low.startswith("javascript:") or src_low.startswith("about:"):
                continue
            if any(skip in name or skip in src_low for skip in ("header", "menu", "nav", "footer", "banner")):
                continue
            frame = candidate
            break
        if frame is None:
            return html
        current_url = urljoin(str(resp.url), str(frame.get("src")))
    return html


def _direct_table_rows(table: Any) -> list[Any]:
    """Return only direct `<tr>` rows belonging to `table` without descending into nested tables."""
    rows: list[Any] = []
    for child in table.children:
        tag_name = getattr(child, "name", None)
        if not tag_name:
            continue
        low = tag_name.lower()
        if low == "tr":
            rows.append(child)
        elif low in ("thead", "tbody", "tfoot"):
            for sub in child.children:
                if (getattr(sub, "name", None) or "").lower() == "tr":
                    rows.append(sub)
    return rows


def _expand_table_matrix(rows: list[Any]) -> list[list[str]]:
    """Expand `rowspan` and `colspan` cells into a rectangular matrix of normalized cell strings."""
    matrix: list[list[str]] = []
    pending_spans: dict[tuple[int, int], str] = {}
    for r_idx, tr in enumerate(rows):
        row_vals: list[str] = []
        col = 0
        cells = [
            child
            for child in tr.children
            if (getattr(child, "name", None) or "").lower() in ("td", "th")
        ]
        for cell in cells:
            while (r_idx, col) in pending_spans:
                row_vals.append(pending_spans.pop((r_idx, col)))
                col += 1
            text = _norm(cell.get_text(" "))
            try:
                colspan = max(1, int(cell.get("colspan") or 1))
            except (TypeError, ValueError):
                colspan = 1
            try:
                rowspan = max(1, int(cell.get("rowspan") or 1))
            except (TypeError, ValueError):
                rowspan = 1
            for dc in range(colspan):
                row_vals.append(text)
                for dr in range(1, rowspan):
                    pending_spans[(r_idx + dr, col + dc)] = text
            col += colspan
        while (r_idx, col) in pending_spans:
            row_vals.append(pending_spans.pop((r_idx, col)))
            col += 1
        matrix.append(row_vals)
    return matrix


def _header_matches(header_text: str, kw: str) -> bool:
    return re.search(rf"\b{re.escape(kw)}\b", header_text) is not None


def _find_col(headers: list[str], *keywords: str) -> int:
    for idx, h in enumerate(headers):
        if any(_header_matches(h, kw) for kw in keywords):
            return idx
    return -1


def _parse_class_header_table(table: Any) -> list[dict[str, Any]]:
    rows = _direct_table_rows(table)
    if len(rows) < 2:
        return []
    matrix = _expand_table_matrix(rows)
    header_idx = -1
    day_col = time_col = code_col = -1
    header_cells: list[str] = []
    for ri, raw_row in enumerate(matrix[:5]):
        cand = [c.lower() for c in raw_row]
        if len({h for h in cand if h}) < 2:
            continue
        d_col = _find_col(cand, "day")
        c_col = _find_col(cand, "course", "unit", "subject", "code")
        if d_col >= 0 and c_col >= 0 and d_col != c_col:
            header_idx = ri
            header_cells = cand
            day_col = d_col
            code_col = c_col
            time_col = _find_col(cand, "time", "slot", "period")
            break
    if header_idx < 0:
        return []
    title_col = _find_col(header_cells, "description", "title", "name")
    type_col = _find_col(header_cells, "type", "class", "session")
    venue_col = _find_col(header_cells, "venue", "room", "location")
    weeks_col = _find_col(header_cells, "week")

    parsed: list[dict[str, Any]] = []
    for cells in matrix[header_idx + 1 :]:
        if len(cells) <= max(day_col, code_col):
            continue
        day = _norm_day(cells[day_col])
        codes = extract_course_codes(cells[code_col])
        if not day or not codes:
            continue
        code = codes[0]
        raw_time = cells[time_col] if 0 <= time_col < len(cells) else ""
        start_time, end_time = _parse_time_range(raw_time)
        raw_title = (
            cells[title_col]
            if 0 <= title_col < len(cells) and title_col != code_col
            else cells[code_col].replace(code, "").strip(" -:")
        )
        raw_type = cells[type_col] if 0 <= type_col < len(cells) and type_col != code_col else ""
        venue = cells[venue_col] if 0 <= venue_col < len(cells) else ""
        weeks = cells[weeks_col] if 0 <= weeks_col < len(cells) else ""
        parsed.append(
            {
                "course_code": code,
                "course_title": raw_title,
                "session_type": _norm_session_type(raw_type),
                "day": day,
                "start_time": start_time,
                "end_time": end_time,
                "venue": venue,
                "weeks": weeks,
            }
        )
    return parsed


def _parse_class_grid_table(table: Any) -> list[dict[str, Any]]:
    rows = _direct_table_rows(table)
    if len(rows) < 2:
        return []

    # Locate the header row with time labels
    slot_starts: list[str] = []
    slot_ends: list[str] = []
    header_idx = -1
    for ri, tr in enumerate(rows[:3]):
        cells = [
            child
            for child in tr.children
            if (getattr(child, "name", None) or "").lower() in ("th", "td")
        ]
        texts = [_norm(c.get_text(" ")) for c in cells]
        hits = 0
        starts: list[str] = []
        ends: list[str] = []
        for txt in texts:
            st, en = _parse_time_range(txt)
            if st:
                hits += 1
            starts.append(st)
            ends.append(en)
        if hits >= 2:
            header_idx = ri
            slot_starts = starts
            slot_ends = ends
            break

    if header_idx < 0:
        return []

    parsed: list[dict[str, Any]] = []
    for tr in rows[header_idx + 1 :]:
        cells = [
            child
            for child in tr.children
            if (getattr(child, "name", None) or "").lower() in ("th", "td")
        ]
        if not cells:
            continue
        day = _norm_day(cells[0].get_text(" "))
        if not day:
            continue
        col_cursor = 1
        for cell in cells[1:]:
            try:
                span = max(1, int(cell.get("colspan") or 1))
            except ValueError:
                span = 1
            text = _norm(cell.get_text(" "))
            codes = extract_course_codes(text)
            if codes:
                start_time = slot_starts[col_cursor] if col_cursor < len(slot_starts) else ""
                end_idx = col_cursor + span - 1
                end_time = ""
                if end_idx < len(slot_ends) and slot_ends[end_idx]:
                    end_time = slot_ends[end_idx]
                elif end_idx + 1 < len(slot_starts) and slot_starts[end_idx + 1]:
                    end_time = slot_starts[end_idx + 1]
                elif col_cursor < len(slot_ends):
                    end_time = slot_ends[col_cursor]
                type_m = _TYPE_TOKEN_RE.search(text)
                venue_m = _VENUE_TOKEN_RE.search(text.replace(codes[0], ""))
                parsed.append(
                    {
                        "course_code": codes[0],
                        "course_title": "",
                        "session_type": _norm_session_type(type_m.group(1)) if type_m else "",
                        "day": day,
                        "start_time": start_time,
                        "end_time": end_time,
                        "venue": venue_m.group(1).upper() if venue_m else "",
                        "weeks": "",
                    }
                )
            col_cursor += span
    return parsed


def parse_class_timetable_html(html: str) -> list[dict[str, Any]]:
    """Parse UTAR class timetable HTML (supporting both row tables and weekly grid matrices)."""
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str, str]] = set()

    tables = sorted(soup.find_all("table"), key=lambda t: len(t.find_all("table")))
    for table in tables:
        candidates = _parse_class_header_table(table)
        if not candidates:
            candidates = _parse_class_grid_table(table)
        for item in candidates:
            key = (item["course_code"], item["day"], item["start_time"], item["end_time"], item["venue"])
            if key not in seen:
                seen.add(key)
                results.append(item)

    results.sort(key=lambda r: (_DAY_MAP.get(r["day"].lower(), ("", "", 9))[2], r["start_time"], r["course_code"]))
    return results


def _exam_header_match_count(headers: list[str]) -> int:
    groups = (
        ("date",),
        ("time", "session", "start", "slot"),
        ("course", "unit", "subject", "code"),
        ("description", "title", "paper", "name"),
        ("venue", "hall", "room", "location"),
        ("seat", "table", "desk"),
    )
    if len({h for h in headers if h}) < 2:
        return 0
    matched_cols: set[int] = set()
    matched_texts: set[str] = set()
    matched_groups = 0
    for kw_group in groups:
        for idx, h in enumerate(headers):
            if not h or idx in matched_cols or h in matched_texts:
                continue
            if any(_header_matches(h, kw) for kw in kw_group):
                matched_cols.add(idx)
                matched_texts.add(h)
                matched_groups += 1
                break
    return matched_groups


def _merge_exam_record(existing: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for field in ("course_title", "date_raw", "start_time", "end_time", "time_raw", "venue", "seat"):
        if not merged.get(field) and candidate.get(field):
            merged[field] = candidate[field]
    return merged


def _parse_duration_minutes(text: str) -> int:
    raw = (text or "").strip().lower()
    if not raw:
        return 0
    total = 0
    m_dec_hr = re.match(r"^(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\b", raw)
    if m_dec_hr and "min" not in raw:
        return int(round(float(m_dec_hr.group(1)) * 60))
    m_hr = re.search(r"(\d+)\s*(?:hours?|hrs?|h)\b", raw)
    if m_hr:
        total += int(m_hr.group(1)) * 60
    m_min = re.search(r"(\d+)\s*(?:minutes?|mins?|m)\b", raw)
    if m_min:
        total += int(m_min.group(1))
    return total


def _add_minutes_to_hhmm(start_hhmm: str, minutes: int) -> str:
    if not start_hhmm or minutes <= 0:
        return ""
    m = re.match(r"^(\d{2}):(\d{2})$", start_hhmm)
    if not m:
        return ""
    dt = datetime(2000, 1, 1, int(m.group(1)), int(m.group(2))) + timedelta(minutes=minutes)
    return dt.strftime("%H:%M")


def _format_12h(hhmm: str) -> str:
    m = re.match(r"^(\d{2}):(\d{2})$", (hhmm or "").strip())
    if not m:
        return ""
    hour = int(m.group(1))
    minute = int(m.group(2))
    suffix = "AM" if hour < 12 else "PM"
    disp_hour = hour % 12 or 12
    return f"{disp_hour}:{minute:02d} {suffix}"


def _parse_tblexam_venue_cell(raw: str) -> tuple[str, str]:
    text = _norm(raw)
    if not text:
        return "", ""
    m = re.match(r"^([A-Z0-9][A-Z0-9\s\-/]+?)\s*\(([^)]+)\)", text)
    if m:
        return _norm(m.group(1)), _norm(m.group(2))
    cleaned = re.sub(r"\bU\d+[A-Z0-9\-]*\b", "", text).strip(" ,;-")
    return _norm(cleaned), ""


def _parse_utar_tblexam(table: Any) -> list[dict[str, Any]]:
    """Parse UTAR `table.tblexam` multi-row exam blocks (date/time/title/duration + venue/seat rows)."""
    rows = _direct_table_rows(table)
    if not rows:
        return []
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    room_seats: list[tuple[str, str]] = []

    def _flush() -> None:
        nonlocal current, room_seats
        if current is None:
            return
        rooms = [r for r, _ in room_seats if r]
        if len(rooms) == 1:
            current["venue"] = rooms[0]
            current["seat"] = room_seats[0][1]
        elif len(rooms) > 1:
            current["venue"] = ", ".join(rooms)
            current["seat"] = "; ".join(f"{r}: {s}" if s else r for r, s in room_seats if r)
        entries.append(current)
        current = None
        room_seats = []

    for tr in rows:
        cells = [
            _norm(child.get_text(" "))
            for child in tr.children
            if (getattr(child, "name", None) or "").lower() in ("td", "th")
        ]
        if not any(cells):
            _flush()
            continue

        # Main row: [date, 4-digit start time, "CODE TITLE", duration]
        if len(cells) >= 3:
            date_iso = _parse_date_iso(cells[0])
            codes = extract_course_codes(cells[2])
            if date_iso and codes:
                _flush()
                code = codes[0]
                start_time = _parse_time_24(cells[1])
                course_title = re.sub(
                    rf"^{re.escape(code)}\s*[-:]?\s*", "", cells[2], flags=re.IGNORECASE
                ).strip()
                dur_raw = cells[3] if len(cells) >= 4 else ""
                dur_mins = _parse_duration_minutes(dur_raw)
                end_time = _add_minutes_to_hhmm(start_time, dur_mins) if start_time and dur_mins else ""
                if start_time and end_time:
                    time_raw = f"{_format_12h(start_time)} - {_format_12h(end_time)}"
                    if dur_raw:
                        time_raw += f" ({dur_raw})"
                elif start_time:
                    time_raw = _format_12h(start_time)
                    if dur_raw:
                        time_raw += f" ({dur_raw})"
                else:
                    time_raw = cells[1]
                current = {
                    "course_code": code,
                    "course_title": course_title,
                    "date_iso": date_iso,
                    "date_raw": cells[0],
                    "start_time": start_time,
                    "end_time": end_time,
                    "time_raw": time_raw,
                    "venue": "",
                    "seat": "",
                }
                room_seats = []
                continue

        # Continuation row(s): venue & candidate/seat range in the last non-empty cell
        if current is not None:
            non_empty = [c for c in cells if c]
            if non_empty:
                venue_candidate = non_empty[-1]
                if not _norm_day(venue_candidate):
                    room, seat_rng = _parse_tblexam_venue_cell(venue_candidate)
                    if room:
                        room_seats.append((room, seat_rng))

    _flush()
    return entries


def parse_exam_timetable_html(html: str) -> list[dict[str, Any]]:
    """Parse UTAR final/main examination timetable HTML tables (tblexam multi-row first, then generic)."""
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    ordered_results: list[dict[str, Any]] = []
    exact_keys: set[tuple[str, str, str]] = set()

    def _record(candidate: dict[str, Any]) -> None:
        code = candidate["course_code"]
        date_iso = candidate["date_iso"]
        start_time = candidate["start_time"]
        pair_key = (code, date_iso)
        exact_key = (code, date_iso, start_time)
        if pair_key in by_key:
            existing = by_key[pair_key]
            if existing["start_time"] and start_time and existing["start_time"] != start_time:
                if exact_key not in exact_keys:
                    exact_keys.add(exact_key)
                    ordered_results.append(candidate)
                return
            merged = _merge_exam_record(existing, candidate)
            idx = ordered_results.index(existing)
            ordered_results[idx] = merged
            by_key[pair_key] = merged
            exact_keys.add((code, date_iso, merged["start_time"]))
        else:
            by_key[pair_key] = candidate
            exact_keys.add(exact_key)
            ordered_results.append(candidate)

    # First pass: dedicated UTAR `table.tblexam` multi-row exam layout
    all_tables = soup.find_all("table")
    tblexam_tables = [t for t in all_tables if "tblexam" in [c.lower() for c in (t.get("class") or [])]]
    for table in tblexam_tables:
        for item in _parse_utar_tblexam(table):
            _record(item)
    if ordered_results:
        ordered_results.sort(key=lambda r: (r["date_iso"], r["start_time"], r["course_code"]))
        return ordered_results

    tables = sorted(all_tables, key=lambda t: len(t.find_all("table")))
    for table in tables:
        rows = _direct_table_rows(table)
        if not rows:
            continue
        matrix = _expand_table_matrix(rows)

        header_idx = -1
        headers: list[str] = []
        for ri, raw_row in enumerate(matrix[:5]):
            cand = [c.lower() for c in raw_row]
            if len(cand) >= 2 and _exam_header_match_count(cand) >= 2:
                header_idx = ri
                headers = cand
                break

        has_header = header_idx >= 0
        date_col = _find_col(headers, "date") if has_header else -1
        time_col = _find_col(headers, "time", "session", "start", "slot") if has_header else -1
        code_col = _find_col(headers, "course", "unit", "subject", "code") if has_header else -1
        title_col = _find_col(headers, "description", "title", "paper", "name") if has_header else -1
        venue_col = _find_col(headers, "venue", "hall", "room", "location") if has_header else -1
        seat_col = _find_col(headers, "seat", "table", "desk") if has_header else -1

        data_rows = matrix[header_idx + 1 :] if has_header else matrix
        for cells in data_rows:
            if len(cells) < 2:
                continue
            row_text = " | ".join(cells)
            codes = extract_course_codes(cells[code_col] if 0 <= code_col < len(cells) else row_text)
            if not codes:
                continue
            date_raw = cells[date_col] if 0 <= date_col < len(cells) else ""
            date_iso = _parse_date_iso(date_raw) or _parse_date_iso(row_text)
            if not date_iso:
                continue
            if not date_raw:
                date_raw = date_iso

            time_raw = cells[time_col].strip() if 0 <= time_col < len(cells) else ""
            start_time, end_time = _parse_time_range(time_raw)
            if not start_time:
                m_rng = _TIME_RANGE_RE.search(row_text)
                if m_rng:
                    start_time, end_time = _parse_time_range(m_rng.group(0))
                    if not time_raw:
                        time_raw = m_rng.group(0).strip()
                else:
                    m_single = _TIME_SINGLE_RE.search(row_text)
                    if m_single:
                        start_time, end_time = _parse_time_range(m_single.group(0))
                        if not time_raw:
                            time_raw = m_single.group(0).strip()
            if not time_raw and start_time:
                time_raw = f"{start_time} - {end_time}" if end_time else start_time

            code = codes[0]
            course_title = ""
            if 0 <= title_col < len(cells) and title_col != code_col:
                course_title = cells[title_col]
            elif 0 <= code_col < len(cells):
                course_title = cells[code_col].replace(code, "").strip(" -:")
            venue = cells[venue_col] if 0 <= venue_col < len(cells) else ""
            seat = cells[seat_col] if 0 <= seat_col < len(cells) else ""

            candidate = {
                "course_code": code,
                "course_title": course_title,
                "date_iso": date_iso,
                "date_raw": date_raw,
                "start_time": start_time,
                "end_time": end_time,
                "time_raw": time_raw,
                "venue": venue,
                "seat": seat,
            }

            pair_key = (code, date_iso)
            exact_key = (code, date_iso, start_time)
            if pair_key in by_key:
                existing = by_key[pair_key]
                # Separate entries only if both have distinct non-empty start times
                if existing["start_time"] and start_time and existing["start_time"] != start_time:
                    if exact_key not in exact_keys:
                        exact_keys.add(exact_key)
                        ordered_results.append(candidate)
                    continue
                merged = _merge_exam_record(existing, candidate)
                idx = ordered_results.index(existing)
                ordered_results[idx] = merged
                by_key[pair_key] = merged
                exact_keys.add((code, date_iso, merged["start_time"]))
            else:
                by_key[pair_key] = candidate
                exact_keys.add(exact_key)
                ordered_results.append(candidate)

    ordered_results.sort(key=lambda r: (r["date_iso"], r["start_time"], r["course_code"]))
    return ordered_results


def _detect_locked_message(html: str) -> str | None:
    """Detect common UTAR Portal locked/unreleased notices in HTML page text."""
    if not html or not html.strip():
        return None
    soup = BeautifulSoup(html, "html.parser")
    text = _norm(soup.get_text(" ")).lower()
    if not text:
        return None
    for marker in _LOCKED_MARKERS:
        if marker in text:
            return f"Currently locked or not yet released ({marker})."
    return None


def extract_auth_slip_statement_url(html: str, base_url: str = AUTH_SLIP_URL) -> str | None:
    """Extract and validate the dynamic `getStatement.jsp?...` URL from `authSlip.jsp` HTML."""
    if not html or not html.strip():
        return None
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[str] = []

    for tag in soup.select("a[href], iframe[src], frame[src]"):
        raw_attr = str(tag.get("href") or tag.get("src") or "").strip()
        if "getstatement.jsp" in raw_attr.lower():
            candidates.append(unescape(raw_attr))

    for form in soup.find_all("form"):
        action = str(form.get("action") or "").strip()
        if "getstatement.jsp" not in action.lower():
            continue
        if "?" in action:
            candidates.append(unescape(action))
        else:
            params: dict[str, str] = {}
            for inp in form.find_all("input"):
                name = str(inp.get("name") or "").strip()
                if not name:
                    continue
                params[name] = str(inp.get("value") or "")
            candidates.append(f"{action}?{urlencode(params)}" if params else action)

    for tag in soup.find_all(attrs={"onclick": True}):
        onclick = str(tag.get("onclick") or "")
        for m in _STATEMENT_URL_RE.finditer(onclick):
            candidates.append(unescape(m.group(0)))

    for script in soup.find_all("script"):
        script_txt = script.string or script.get_text() or ""
        for m in _STATEMENT_URL_RE.finditer(script_txt):
            candidates.append(unescape(m.group(0)))

    for raw in candidates:
        resolved = urljoin(base_url, raw)
        try:
            return _validate_portal_url(resolved)
        except ValueError:
            continue
    return None


def _sanitize_statement_html(raw_html: str) -> bytes:
    """Strip active elements and event handlers, inject restrictive CSP, return UTF-8 bytes."""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag_name in _ACTIVE_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()
    for tag in soup.find_all(True):
        for attr in list(tag.attrs.keys()):
            if attr.lower().startswith("on"):
                del tag.attrs[attr]
    csp_tag = BeautifulSoup(_STATEMENT_CSP_META, "html.parser").meta
    head = soup.head
    if head is not None and csp_tag is not None:
        head.insert(0, csp_tag)
    elif csp_tag is not None:
        html_root = soup.html
        new_head = soup.new_tag("head")
        new_head.append(csp_tag)
        if html_root is not None:
            html_root.insert(0, new_head)
        else:
            return (f"<!DOCTYPE html><html><head>{_STATEMENT_CSP_META}</head><body>{soup}</body></html>\n").encode("utf-8")
    return str(soup).encode("utf-8")


def download_exam_auth_slip(client: httpx.Client, library_root: Path) -> dict[str, Any]:
    """Fetch `authSlip.jsp`, follow its dynamic `getStatement.jsp` URL, and save PDF or sanitized HTML."""
    root = Path(library_root).resolve()
    resp = _portal_fetch_guard(client, "GET", AUTH_SLIP_URL)
    resp.raise_for_status()
    page_html = _decode_portal_html(resp)
    if is_portal_login_page_html(page_html):
        raise SessionExpiredError("UTAR Student Intranet session expired while loading exam authorization slip.")

    stmt_url = extract_auth_slip_statement_url(page_html, str(resp.url))
    if not stmt_url:
        _detect_locked_message(page_html)
        return {
            "ok": False,
            "message": "Exam Authorization Slip is not available yet on UTAR Portal.",
        }

    # Never log or return stmt_url because it carries per-user fkey query parameters
    stmt_resp = _portal_fetch_guard(client, "GET", stmt_url)
    stmt_resp.raise_for_status()
    content_type = str(stmt_resp.headers.get("content-type") or "").lower()
    raw_bytes = stmt_resp.content

    if raw_bytes[:4] == b"%PDF" or "application/pdf" in content_type:
        rel_posix = f"{AUTH_SLIP_FOLDER}/Exam Authorization Slip.pdf"
        out_bytes = raw_bytes
        fmt = "pdf"
    else:
        stmt_html = _decode_portal_html(stmt_resp)
        if is_portal_login_page_html(stmt_html):
            raise SessionExpiredError("UTAR Student Intranet session expired while downloading exam authorization slip.")
        rel_posix = f"{AUTH_SLIP_FOLDER}/Exam Authorization Slip.html"
        out_bytes = _sanitize_statement_html(stmt_html)
        fmt = "html"

    target = ensure_study_path_within_root(root, rel_posix)
    atomic_write_bytes(target, out_bytes)
    return {
        "ok": True,
        "relative_path": rel_posix,
        "size_bytes": len(out_bytes),
        "format": fmt,
    }


def fetch_portal_timetables(client: httpx.Client) -> dict[str, Any]:
    """Fetch and parse class and final exam timetables using an authenticated portal httpx.Client."""
    warnings: list[str] = []
    classes: list[dict[str, Any]] = []
    exams: list[dict[str, Any]] = []

    try:
        class_html = _fetch_portal_page_following_frames(client, CLASS_TIMETABLE_URL)
        classes = parse_class_timetable_html(class_html)
        if not classes:
            if _detect_locked_message(class_html):
                warnings.append("Class timetable is currently locked or not yet released on UTAR Portal.")
            else:
                warnings.append(
                    "No class timetable rows were recognized from UTAR Portal. "
                    "If the portal uses a custom layout, save timetable.html so the parser can be tuned."
                )
    except SessionExpiredError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        warnings.append(f"Could not fetch class timetable: {exc}")

    try:
        exam_html = _fetch_portal_page_following_frames(client, EXAM_TIMETABLE_URL)
        exams = parse_exam_timetable_html(exam_html)
        if not exams:
            index_html = _fetch_portal_page_following_frames(client, EXAM_TIMETABLE_INDEX_URL)
            exams = parse_exam_timetable_html(index_html)
            if not exams:
                idx_soup = BeautifulSoup(index_html, "html.parser")
                view_link = idx_soup.select_one('a[href*="examTimetableView.jsp"]')
                if view_link is not None and view_link.get("href"):
                    linked_url = urljoin(EXAM_TIMETABLE_INDEX_URL, str(view_link.get("href")))
                    linked_html = _fetch_portal_page_following_frames(client, linked_url)
                    exams = parse_exam_timetable_html(linked_html)
        if not exams:
            auth_resp = _portal_fetch_guard(client, "GET", AUTH_SLIP_URL)
            auth_resp.raise_for_status()
            auth_html = _decode_portal_html(auth_resp)
            if is_portal_login_page_html(auth_html):
                raise SessionExpiredError("UTAR Student Intranet session expired while checking exam authorization slip.")
            exams = parse_exam_timetable_html(auth_html)
        if not exams:
            warnings.append(
                "No final exam timetable rows were found (exams may not be released yet, or layout differed)."
            )
    except SessionExpiredError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        warnings.append(f"Could not fetch exam timetable: {exc}")

    return {
        "fetched_at": _utc_now_iso(),
        "classes": classes,
        "exams": exams,
        "warnings": warnings,
    }


def load_timetable(library_root: Path) -> dict[str, Any]:
    path = Path(library_root) / TIMETABLE_REL_PATH
    if not path.is_file():
        return {"fetched_at": None, "classes": [], "exams": [], "warnings": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"fetched_at": None, "classes": [], "exams": [], "warnings": []}
    if not isinstance(raw, dict):
        return {"fetched_at": None, "classes": [], "exams": [], "warnings": []}
    return {
        "fetched_at": raw.get("fetched_at"),
        "classes": list(raw.get("classes") or []),
        "exams": list(raw.get("exams") or []),
        "warnings": list(raw.get("warnings") or []),
    }


def save_timetable(library_root: Path, data: dict[str, Any]) -> None:
    path = Path(library_root) / TIMETABLE_REL_PATH
    payload = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    atomic_write_bytes(path, payload.encode("utf-8"))


def build_timetable_ics_events(
    timetable_data: dict[str, Any],
    kind: str = "all",
    *,
    anchor_date: datetime | None = None,
) -> list[dict[str, Any]]:
    """Convert class and exam timetable entries into ICS event dicts."""
    mode = (kind or "all").strip().lower()
    events: list[dict[str, Any]] = []
    today = (anchor_date or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    if mode in ("all", "classes"):
        for item in timetable_data.get("classes") or []:
            day_key = str(item.get("day") or "").lower()
            day_info = _DAY_MAP.get(day_key)
            if not day_info:
                continue
            _, byday, weekday_idx = day_info
            days_ahead = (weekday_idx - today.weekday()) % 7
            first_date = (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
            code = str(item.get("course_code") or "").strip()
            s_type = str(item.get("session_type") or "").strip()
            summary = f"{code} ({s_type})" if s_type else code
            desc_parts = [str(item.get("course_title") or "").strip()]
            if item.get("weeks"):
                desc_parts.append(f"Weeks: {item['weeks']}")
            events.append(
                {
                    "date_iso": first_date,
                    "start_time": str(item.get("start_time") or ""),
                    "end_time": str(item.get("end_time") or ""),
                    "summary": summary or "Class",
                    "description": " · ".join(p for p in desc_parts if p),
                    "location": str(item.get("venue") or ""),
                    "rrule": f"FREQ=WEEKLY;BYDAY={byday};COUNT=14",
                }
            )

    if mode in ("all", "exams"):
        for item in timetable_data.get("exams") or []:
            date_iso = str(item.get("date_iso") or "").strip()
            if not date_iso:
                continue
            code = str(item.get("course_code") or "").strip()
            title = str(item.get("course_title") or "").strip()
            summary = f"EXAM: {code} — {title}" if title else f"EXAM: {code}"
            desc_parts = []
            if item.get("seat"):
                desc_parts.append(f"Seat: {item['seat']}")
            if item.get("time_raw"):
                desc_parts.append(f"Time: {item['time_raw']}")
            events.append(
                {
                    "date_iso": date_iso,
                    "start_time": str(item.get("start_time") or ""),
                    "end_time": str(item.get("end_time") or ""),
                    "summary": summary,
                    "description": " · ".join(desc_parts),
                    "location": str(item.get("venue") or ""),
                }
            )

    return events
