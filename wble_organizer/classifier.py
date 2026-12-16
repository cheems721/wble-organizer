"""Deterministic course-name cleaning, resource classification, and updated-sibling detection."""

from __future__ import annotations

import re
from pathlib import PurePath

from wble_organizer.models import CATEGORIES, WbleResource
from wble_organizer.paths import sanitize_filename

MAX_COURSE_FOLDER_LEN = 80

_ACADEMIC_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{3,4}\d{4}(?!\d)")
_COURSE_PREFIX_RE = re.compile(r"^\s*course\s*:\s*", re.IGNORECASE)
_LEADING_CODE_RE = re.compile(r"^\s*([A-Z]{3,4}\d{4})(?:\s*[:\-–—]\s*|\s+|$)(.*)$")

_LECTURE_PREFIX_RE = re.compile(r"^L\d+(?:[_\s-]|$)", re.IGNORECASE)
_UPDATED_SUFFIX_RE = re.compile(
    r"(?:\s*[-–—_]\s*|\s+|\s*\(\s*)(?:updated|revised|v\d+)\b.*$",
    re.IGNORECASE,
)

_ADMIN_OTHERS_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\battendance\b",
        r"\bpostpon(?:e|ed|ement)\b",
        r"\bhaze\b",
        r"\bteams\s+(?:class\s+)?code\b",
        r"\bmicrosoft\s+teams\b",
        r"\bai\s+policy\b",
        r"\bwelcome\s+note\b",
        r"\bsyllabus\b",
        r"\bbriefing\b",
        r"\bobe\b",
        r"\bformula\s+(?:list|sheet)\b",
        r"\bno\s+class\b",
        r"\bonline\s+class\b",
        r"\bmedical\s+reasons?\b",
    )
)

_CATEGORY_KEYWORD_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "Test",
        tuple(
            re.compile(p, re.IGNORECASE)
            for p in (
                r"\btests?\b",
                r"\bmid-?terms?\b",
                r"\bfinal\s+exams?\b",
                r"\bquiz(?:zes)?\b",
                r"\bexams?\b",
                r"\bpast\s+years?\b",
            )
        ),
    ),
    (
        "Assignment",
        tuple(
            re.compile(p, re.IGNORECASE)
            for p in (
                r"\bassignments?\b",
                r"\bassessments?\b",
                r"\brubrics?\b",
                r"\bcover\s+pages?\b",
                r"\bcase\s+stud(?:y|ies)\b",
                r"\bprojects?\b",
                r"\bcourseworks?\b",
                r"\bpresentations?\b",
            )
        ),
    ),
    (
        "Practical",
        tuple(
            re.compile(p, re.IGNORECASE)
            for p in (
                r"\bpracticals?\b",
                r"\blab(?:s|oratory|oratories)?\b",
                r"\bexperiments?\b",
                r"\bworkshops?\b",
            )
        ),
    ),
    (
        "Tutorial",
        tuple(
            re.compile(p, re.IGNORECASE)
            for p in (
                r"\btutorials?\b",
                r"\btut\d*\b",
                r"\bexercises?\b",
            )
        ),
    ),
    (
        "Lecture",
        tuple(
            re.compile(p, re.IGNORECASE)
            for p in (
                r"\blectures?\b",
                r"\btopics?\s*\d+\b",
                r"\bchapters?\s*\d+\b",
                r"\bweek\s*\d+\s*notes?\b",
                r"\bslides?\b",
                r"\bnotes\b",
                r"\bsupplementary\b",
            )
        ),
    ),
)

_SECTION_LABEL_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    ("Others", tuple(re.compile(p, re.IGNORECASE) for p in (r"\bothers?\b", r"\bsyllabus\b"))),
    ("Test", tuple(re.compile(p, re.IGNORECASE) for p in (r"\btests?\b", r"\bexams?\b", r"\bquiz(?:zes)?\b", r"\bmid-?terms?\b"))),
    ("Assignment", tuple(re.compile(p, re.IGNORECASE) for p in (r"\bassignments?\b", r"\bassessments?\b"))),
    ("Practical", tuple(re.compile(p, re.IGNORECASE) for p in (r"\bpracticals?\b", r"\blab(?:s|oratory|oratories)?\b"))),
    ("Tutorial", tuple(re.compile(p, re.IGNORECASE) for p in (r"\btutorials?\b", r"\btut\d*\b"))),
    ("Lecture", tuple(re.compile(p, re.IGNORECASE) for p in (r"\bnotes?\b", r"\blectures?\b", r"\bslides?\b"))),
)


def _normalize_for_keywords(text: str) -> str:
    return re.sub(r"[_\s]+", " ", text).strip()


def _matches_any(texts: tuple[str, ...], patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(pattern.search(text) for text in texts for pattern in patterns)


def is_academic_course(raw_title: str) -> bool:
    """Return True when ``raw_title`` contains a UTAR course code like ``[A-Z]{3,4}\\d{4}``."""
    return bool(_ACADEMIC_CODE_RE.search(raw_title or ""))


def clean_course_folder_name(raw_title: str) -> str:
    """Normalize a raw WBLE course title into a concise, Windows-safe folder name."""
    cleaned = _COURSE_PREFIX_RE.sub("", (raw_title or "").strip())
    if not cleaned:
        return sanitize_filename("", max_len=MAX_COURSE_FOLDER_LEN)

    code_match = _ACADEMIC_CODE_RE.search(cleaned)
    if code_match:
        first_code = code_match.group(0)
        first_title = ""
        for segment in cleaned.split("/"):
            seg = segment.strip()
            while True:
                lead = _LEADING_CODE_RE.match(seg)
                if not lead:
                    break
                seg = lead.group(2).strip()
            if seg:
                first_title = seg
                break
        candidate = f"{first_code} {first_title}".strip() if first_title else first_code
    else:
        candidate = cleaned

    return sanitize_filename(candidate, max_len=MAX_COURSE_FOLDER_LEN)


def classify_resource(
    resource: WbleResource,
    filename: str = "",
    neighbor_categories: list[str] | None = None,
) -> tuple[str, str]:
    """Classify a ``WbleResource`` into ``(category, confidence)`` deterministically."""
    raw_candidates = [resource.title.strip()]
    if filename and filename.strip():
        raw_candidates.append(PurePath(filename.strip()).stem)
    norm_candidates = tuple(_normalize_for_keywords(item) for item in raw_candidates if item)

    # 1. Explicit administrative / Others rules override content keywords (e.g. "Briefing slides")
    if _matches_any(norm_candidates, _ADMIN_OTHERS_PATTERNS):
        return ("Others", "high")

    # 2. Lecture prefix override (e.g. "L5_White Collar Crime (Assignment Reference)")
    if any(_LECTURE_PREFIX_RE.match(item) for item in raw_candidates if item):
        return ("Lecture", "high")

    # 3. Strong category keywords in strict priority order
    for category, patterns in _CATEGORY_KEYWORD_RULES:
        if _matches_any(norm_candidates, patterns):
            return (category, "high")

    # 4. Preceding section label mapping, then unanimous neighbor_categories fallback
    norm_label = _normalize_for_keywords(resource.section_label or "")
    if norm_label:
        for category, patterns in _SECTION_LABEL_RULES:
            if any(pattern.search(norm_label) for pattern in patterns):
                return (category, "high")

    if neighbor_categories:
        unique_neighbors = set(neighbor_categories)
        if len(unique_neighbors) == 1:
            neighbor_cat = next(iter(unique_neighbors))
            if neighbor_cat in CATEGORIES and neighbor_cat != "Others":
                return (neighbor_cat, "high")

    # 5. Low-confidence fallback
    return ("Others", "low")


def _normalize_sibling_text(text: str) -> str:
    return " ".join(text.split()).lower()


def is_updated_sibling(title: str, existing_titles: list[str]) -> bool:
    """Return True if ``title`` looks like an updated/revised/versioned sibling of an existing title."""
    norm_title = _normalize_sibling_text(title)
    base_title = _normalize_sibling_text(_UPDATED_SUFFIX_RE.sub("", title.strip()))
    if not base_title or base_title == norm_title:
        return False

    for existing in existing_titles:
        norm_existing = _normalize_sibling_text(existing)
        if not norm_existing or norm_existing == norm_title:
            continue
        base_existing = _normalize_sibling_text(_UPDATED_SUFFIX_RE.sub("", existing.strip()))
        if base_title == norm_existing or base_title == base_existing:
            return True
    return False
