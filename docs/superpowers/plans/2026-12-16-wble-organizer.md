# WBLE Organizer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a lightweight, local-first Windows desktop app that authenticates with UTAR WBLE via Edge WebView2, incrementally extracts and auto-sorts course materials into local folders, syncs the study library across laptop and home PC via Git, and performs 3-way PDF annotation merging on conflicts.

**Architecture:** Single Python package using `pywebview` (Windows native Edge WebView2 via `js_api`, zero open TCP ports, zero bundled Chromium) for both the 4-view HTML/CSS/JS dashboard and the interactive UTAR reCAPTCHA login window. Core services (`wble_parser`, `classifier`, `manifest`, `wble_extractor`, `pdf_merger`, `git_sync`) are pure Python modules tested with `pytest`, backed by `httpx`, `beautifulsoup4`, `pypdf`, and system `git` CLI.

**Tech Stack:** Python 3.14, `pywebview`, `httpx`, `beautifulsoup4`, `pypdf`, `pytest`, system `git`, vanilla HTML/CSS/JS.

**Spec:** [docs/superpowers/specs/2026-12-16-wble-organizer-design.md](../specs/2026-12-16-wble-organizer-design.md)

## Global Constraints

- Target OS: Windows 10/11 with Edge WebView2, Python 3.14, system `git` CLI; all shell/subprocess calls use argument lists (no `shell=True`) and UTF-8 encoding.
- Zero credential storage and zero CAPTCHA automation: UTAR login occurs exclusively in an interactive `pywebview` Edge WebView2 window.
- Zero open local network listeners: dashboard UI communicates with Python strictly via `pywebview`'s `js_api` bridge.
- Fixed default categories: `Lecture`, `Tutorial`, `Practical`, `Assignment`, `Test`, `Others`; empty category folders are not created until a file lands in them.
- Full-folder Git tracking under `<LibraryRoot>` (WBLE files, personal notes/drafts, custom subfolders, `.wble-organizer/manifest.json`, `.wble-organizer/courses.json`); `.gitignore` excludes `.wble-organizer/local/`, `~$*`, `*.tmp`, `Thumbs.db`, `desktop.ini`, `.DS_Store`.
- Pre-commit size guard: never stage files exceeding 95 MB (`95 * 1024 * 1024` bytes); warn user with exact path and continue syncing remaining files.
- Composite manifest key: `<module_id>::<sub_path>` (`sub_path == ""` for single-file/shortcut/HTML resources) with sticky `user_moved` and sticky `deleted` / `deleted_at` tombstones.
- Never silently overwrite a locally modified file or lose PDF annotations; always save backups under `.wble-organizer/local/backups/<timestamp>/` before writing merged PDFs.

## Review Focus

1. **Filename collision inside the same category folder** (two different `module_id`s resolving to the same sanitized filename in the same folder) → disambiguate deterministically as `<stem> (m<module_id>)<ext>` instead of overwriting the earlier file (tested in Task 5).
2. **Windows file lock when a PDF is open in Edge** (`PermissionError` during move/sync/merge) → fail cleanly with a structured `FileLockedError(path)` without corrupting the file or leaving partial writes (tested in Task 7).
3. **Edge-saved PDFs missing `/NM` or holding linked `/Popup` annotations** → 3-way merge falls back to geometric/content fingerprinting without duplicating unchanged annotations and preserves `/Popup` comment links (tested in Task 6).
4. **Mid-extraction WBLE session expiry** (Moodle redirects `/mod/resource/view.php` to `/login/index.php`) → raise `SessionExpiredError` and never write login HTML as a downloaded file (tested in Task 5).
5. **Offline commits & second-PC initial sync** → local commits succeed cleanly when remote is unreachable, and syncing against a fresh or pre-populated remote works without losing local edits (tested in Task 7).

---

## File Structure

- `pyproject.toml` — package metadata, runtime dependencies (`pywebview`, `httpx`, `beautifulsoup4`, `pypdf`), dev dependency (`pytest`).
- `wble_organizer/__init__.py` — package version and public exports.
- `wble_organizer/models.py` — dataclasses (`Course`, `WbleResource`, `ManifestEntry`, `LibraryFile`, `ExtractSummary`, `AnnotationConflict`, `PdfMergeResult`, `SyncConflict`, `SyncResult`, `HistoryCommit`) and custom exceptions (`SessionExpiredError`, `FileLockedError`).
- `wble_organizer/paths.py` — Windows filename/folder sanitization, path containment assertion, SHA-256 hashing, atomic file write, collision disambiguation.
- `wble_organizer/wble_parser.py` — Moodle 1.9 HTML parser for enrolled course list and course page sections/labels/resources.
- `wble_organizer/classifier.py` — deterministic category classifier, academic-course detector, clean course folder naming, `Updated`-sibling detector.
- `wble_organizer/manifest.py` — manifest & course config persistence, Explorer reconciliation (moves + sticky deletions), live filesystem + manifest listing, deterministic 3-way manifest merge.
- `wble_organizer/wble_extractor.py` — authenticated `httpx` resource resolver (external `.url` shortcuts, direct downloads, Moodle wrapper/directory extraction, inline HTML) and incremental local-edit-safe updater.
- `wble_organizer/pdf_merger.py` — `pypdf` 3-way PDF annotation extractor, fingerprinter, reconciler, and conflict-resolution writer with backups.
- `wble_organizer/git_sync.py` — system `git` wrapper for repo init, `.gitignore`, 95 MB guard, auto-commit, merge/conflict resolution orchestration, history, and restore.
- `wble_organizer/wble_login.py` — `pywebview` Edge WebView2 interactive login window, persistent profile storage, session check, cookie extraction + JS-fetch fallback helper.
- `scripts/spike_wble_login.py` — Milestone 0 throwaway verification script for live UTAR WBLE reCAPTCHA + cookie download check.
- `wble_organizer/api.py` — `OrganizerApi` class exposed via `pywebview`'s `js_api`.
- `wble_organizer/ui/index.html`, `styles.css`, `app.js` — 4-view desktop dashboard UI.
- `wble_organizer/__main__.py` — app launcher opening the `pywebview` window.

---

### Task 1: Project Scaffolding, Core Models & Safe Path Utilities

**Files:**
- Create: `pyproject.toml`
- Create: `wble_organizer/__init__.py`
- Create: `wble_organizer/models.py`
- Create: `wble_organizer/paths.py`
- Create: `tests/conftest.py`
- Create: `tests/test_paths.py`

**Interfaces:**
- Produces in `wble_organizer/models.py`:
  - `CATEGORIES = ("Lecture", "Tutorial", "Practical", "Assignment", "Test", "Others")`
  - `SessionExpiredError(Exception)`, `FileLockedError(Exception)` (with `.path: Path`)
  - Dataclasses:
    - `Course(course_id: str, raw_title: str, folder_name: str, enabled: bool)`
    - `WbleResource(module_id: str, course_id: str, title: str, url: str, icon_name: str, type_hint: str, section_index: int, section_label: str)`
    - `ManifestEntry(key: str, module_id: str, sub_path: str, course_id: str, title: str, source_url: str, remote_etag: str | None, last_modified: str | None, original_sha256: str, category: str, relative_path: str, confidence: str, user_moved: bool, deleted: bool, deleted_at: str | None, updated_at: str, updated_badge: bool = False)`
    - `LibraryFile(relative_path: str, course_folder: str, category: str, filename: str, is_wble: bool, manifest_key: str | None, confidence: str | None, updated_badge: bool, size_bytes: int)`
    - `ExtractSummary(course_id: str, downloaded: int, skipped: int, updated_replaced: int, updated_conflicts: int, new_files: list[str], warnings: list[str])`
    - `AnnotationConflict(conflict_id: str, page_index: int, kind: str, subtype: str, local_summary: str, remote_summary: str, default_choice: str)` (`kind`: `"overlap" | "edit" | "delete_edit"`)
    - `PdfMergeResult(base_diverged: bool, auto_merged_count: int, conflicts: list[AnnotationConflict], merged_page_annots: dict[int, list[dict]])`
    - `SyncConflict(path: str, kind: str, message: str, pdf_result: PdfMergeResult | None = None)` (`kind`: `"pdf_annotation" | "pdf_base_diverged" | "delete_edit" | "binary"`)
    - `SyncResult(committed: bool, pushed: bool, offline: bool, auto_merged_pdfs: list[str], conflicts: list[SyncConflict], oversized_warnings: list[str], message: str)`
    - `HistoryCommit(sha: str, timestamp: str, message: str, files: list[str])`
  - `ManifestEntry.make_key(module_id: str, sub_path: str = "") -> str` returning `f"{module_id}::{sub_path}"`
- Produces in `wble_organizer/paths.py`:
  - `sanitize_filename(name: str, max_len: int = 120) -> str`
  - `ensure_within_root(root: Path, target: Path) -> Path` (raises `ValueError` on traversal)
  - `disambiguate_path(path: Path, module_id: str) -> Path`
  - `sha256_file(path: Path) -> str`
  - `atomic_write_bytes(path: Path, data: bytes) -> None` (raises `FileLockedError` on `PermissionError`)

- [ ] **Step 1: Initialize repo & virtual environment with pinned dependencies**

Create `pyproject.toml` declaring `wble_organizer` with runtime dependencies `pywebview>=5.0`, `httpx>=0.27`, `beautifulsoup4>=4.12`, `pypdf>=5.0` and optional `[dev]` dependency `pytest>=8.0`. Create `.venv` using `python -m venv .venv` and install `-e ".[dev]"`. Initialize Git in the workspace (`git init`) with a repo-level `.gitignore` excluding `.venv/`, `__pycache__/`, `*.pyc`, `.pytest_cache/`, `dist/`, `build/`, and `Course_*.html` / `Course_*_files/` (or keep the 3 sample HTMLs untracked/ignored while referencing them in `tests/conftest.py` if present).

- [ ] **Step 2: Write failing tests in `tests/test_paths.py`**

```python
from pathlib import Path
import pytest
from wble_organizer.models import CATEGORIES, FileLockedError, ManifestEntry
from wble_organizer.paths import (
    atomic_write_bytes,
    disambiguate_path,
    ensure_within_root,
    sanitize_filename,
    sha256_file,
)

def test_sanitize_filename_strips_windows_illegal_and_reserved():
    assert sanitize_filename('Topic 1: Intro? <a/b>*|"c"') == "Topic 1 Intro ab c"
    assert sanitize_filename("CON.pdf").startswith("_CON")
    assert sanitize_filename("  trailing.  ") == "trailing"
    assert len(sanitize_filename("a" * 200 + ".pdf", max_len=120)) <= 120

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

def test_manifest_key_and_categories():
    assert CATEGORIES == ("Lecture", "Tutorial", "Practical", "Assignment", "Test", "Others")
    assert ManifestEntry.make_key("380122") == "380122::"
    assert ManifestEntry.make_key("380122", "sub/a.pdf") == "380122::sub/a.pdf"
```

- [ ] **Step 3: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_paths.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'wble_organizer'`

- [ ] **Step 4: Implement `wble_organizer/__init__.py`, `models.py`, `paths.py`, and `tests/conftest.py`**

Implement all dataclasses with `to_dict()` / `from_dict()` helpers in `models.py`. In `paths.py`, strip Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, case-insensitive on stem), remove `<>:"/\|?*` and control characters, collapse whitespace, trim trailing dots/spaces, and preserve file extension when truncating to `max_len`. Write temp file in the same directory and `os.replace()` for `atomic_write_bytes`, catching `PermissionError` and raising `FileLockedError(path)`.

- [ ] **Step 5: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_paths.py -v`
Expected: PASS (5 passed)

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml .gitignore wble_organizer/__init__.py wble_organizer/models.py wble_organizer/paths.py tests/conftest.py tests/test_paths.py
git commit -m "feat: scaffold package, core models, and safe Windows path helpers"
```

---

### Task 2: Moodle 1.9 WBLE HTML Parser

**Files:**
- Create: `wble_organizer/wble_parser.py`
- Test: `tests/test_wble_parser.py`

**Interfaces:**
- Consumes: `Course`, `WbleResource` from `wble_organizer.models`
- Produces in `wble_organizer/wble_parser.py`:
  - `is_logged_in_html(html: str) -> bool` (returns `True` when `logout.php` link is present and not on login form)
  - `parse_enrolled_courses(html: str, base_url: str = "https://ewble-sl.utar.edu.my") -> list[tuple[str, str]]` returning `(course_id, raw_title)` deduplicated in page order
  - `parse_course_page(html: str, course_id: str, base_url: str = "https://ewble-sl.utar.edu.my") -> list[WbleResource]`

- [ ] **Step 1: Write failing tests in `tests/test_wble_parser.py`**

Test both minimal synthetic Moodle 1.9 HTML fixtures AND (when present in workspace root) the 3 real saved UTAR course HTML files (`UECM1723`, `UEME4253`, `MPU3102`):

```python
from pathlib import Path
from wble_organizer.wble_parser import (
    is_logged_in_html,
    parse_course_page,
    parse_enrolled_courses,
)

def test_parse_enrolled_courses_and_login_state(sample_uecm_html: str):
    assert is_logged_in_html(sample_uecm_html) is True
    assert is_logged_in_html('<form action="login/index.php">') is False
    courses = dict(parse_enrolled_courses(sample_uecm_html))
    assert "16240" in courses and "UECM1723" in courses["16240"]
    assert "16239" in courses and "UEME4253" in courses["16239"]
    assert "16241" in courses and "MPU3102" in courses["16241"]
    assert "5640" in courses  # LIBRARY USER EDUCATION PROGRAMME

def test_parse_course_page_extracts_resources_and_section_labels(sample_uecm_html: str):
    resources = parse_course_page(sample_uecm_html, course_id="16240")
    by_id = {r.module_id: r for r in resources}
    assert "380124" in by_id
    assert by_id["380124"].title == "Topic 1 Complex Analysis"
    assert by_id["380124"].section_label == "Notes"
    assert by_id["380124"].icon_name == "pdf.gif"
    assert by_id["380124"].type_hint == "PDF document"
    # Tutorial label switches section_label for subsequent items
    tut1 = next(r for r in resources if r.title == "Tutorial 1 Complex Analysis")
    assert tut1.section_label == "Tutorial"
    # Forums and assignment submission dropboxes are excluded
    assert all("/mod/forum/" not in r.url and "/mod/assignment/" not in r.url for r in resources)

def test_parse_ueme_and_mpu_courses(sample_ueme_html: str, sample_mpu_html: str):
    ueme = parse_course_page(sample_ueme_html, course_id="16239")
    mpu = parse_course_page(sample_mpu_html, course_id="16241")
    assert any("Topic 5" in r.title and r.icon_name == "zip.gif" for r in ueme)
    assert any("L1_Overview" in r.title for r in mpu)
    assert any("Welcome Note" in r.title for r in mpu)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_wble_parser.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/wble_parser.py`**

Use `BeautifulSoup(html, "html.parser")`. For `parse_enrolled_courses`, target `div.block_course_list a[href*="course/view.php?id="]` (fallback: any `a[href*="course/view.php?id="]` with non-empty text). For `parse_course_page`, walk `<tr id="section-N">` in document order; inside each section reset `current_label = ""`; when encountering `<li class="activity label">`, if its stripped text is short (`<= 40` chars, e.g., `Syllabus`, `Notes`, `Tutorial`, `Others`), update `current_label`; when encountering `<li class="activity resource" id="module-<id>">`, extract `href`, icon basename from `img.activityicon[src]`, `<span class="accesshide">` as `type_hint`, and clean link text without `accesshide` as `title`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_wble_parser.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/wble_parser.py tests/test_wble_parser.py tests/conftest.py
git commit -m "feat: add Moodle 1.9 WBLE HTML parser verified on real course pages"
```

---

### Task 3: Deterministic Auto-Sorter & Updated-Sibling Classifier

**Files:**
- Create: `wble_organizer/classifier.py`
- Test: `tests/test_classifier.py`

**Interfaces:**
- Consumes: `CATEGORIES`, `WbleResource` from `wble_organizer.models`, `sanitize_filename` from `wble_organizer.paths`
- Produces in `wble_organizer/classifier.py`:
  - `is_academic_course(raw_title: str) -> bool` (matches `[A-Z]{3,4}\d{4}`)
  - `clean_course_folder_name(raw_title: str) -> str` (strips `Course:` prefix, shortens multi-code titles sensibly, sanitized for Windows)
  - `classify_resource(resource: WbleResource, filename: str = "", neighbor_categories: list[str] | None = None) -> tuple[str, str]` returning `(category, confidence)` where `confidence` is `"high"` or `"low"`
  - `is_updated_sibling(title: str, existing_titles: list[str]) -> bool`

- [ ] **Step 1: Write failing tests in `tests/test_classifier.py`**

```python
from wble_organizer.classifier import (
    classify_resource,
    clean_course_folder_name,
    is_academic_course,
    is_updated_sibling,
)
from wble_organizer.models import WbleResource
from wble_organizer.wble_parser import parse_course_page

def _res(title: str, label: str = "", icon: str = "pdf.gif", hint: str = "PDF document"):
    return WbleResource("1", "16240", title, "https://ewble-sl.utar.edu.my/mod/resource/view.php?id=1", icon, hint, 1, label)

def test_academic_course_detection_and_folder_naming():
    assert is_academic_course("UECM1723 / UECM1733 Mathematical Techniques for Engineering") is True
    assert is_academic_course("LIBRARY USER EDUCATION PROGRAMME") is False
    name = clean_course_folder_name("UECM1723 / UECM1733 Mathematical Techniques for Engineering / Mathematical Techniques for Physics I")
    assert name.startswith("UECM1723") and "/" not in name and len(name) <= 80

def test_classification_rules_on_key_patterns():
    assert classify_resource(_res("L1_Overview")) == ("Lecture", "high")
    assert classify_resource(_res("L5_White Collar Crime (Assignment Reference)")) == ("Lecture", "high")
    assert classify_resource(_res("Topic 2 (Part B) Matrices (1) Updated", label="Notes")) == ("Lecture", "high")
    assert classify_resource(_res("Tutorial 1 Complex Analysis", label="Tutorial")) == ("Tutorial", "high")
    assert classify_resource(_res("Lab 3 Oscilloscope")) == ("Practical", "high")
    assert classify_resource(_res("Assignment Rubrics")) == ("Assignment", "high")
    assert classify_resource(_res("Part A Assessment", icon="image.gif")) == ("Assignment", "high")
    assert classify_resource(_res("Test - solutions")) == ("Test", "high")
    assert classify_resource(_res("Notice for Final Exam")) == ("Test", "high")
    assert classify_resource(_res("UECM1723 Attendance rate (weeks 1-3)")) == ("Others", "high")
    assert classify_resource(_res("Haze & Your Health", icon="image.gif")) == ("Others", "high")
    assert classify_resource(_res("Welcome Note_Compulsory to Read", hint="Resource")) == ("Others", "high")
    assert classify_resource(_res("Question")) == ("Others", "low")

def test_updated_sibling_detection():
    existing = ["Topic 2 (Part B) Matrices and Vector Spaces (1)"]
    assert is_updated_sibling("Topic 2 (Part B) Matrices and Vector Spaces (1) Updated", existing) is True
    assert is_updated_sibling("Topic 3 Z-Transform", existing) is False

def test_real_courses_classification_sanity(sample_uecm_html: str, sample_ueme_html: str, sample_mpu_html: str):
    for cid, html in [("16240", sample_uecm_html), ("16239", sample_ueme_html), ("16241", sample_mpu_html)]:
        for r in parse_course_page(html, cid):
            cat, conf = classify_resource(r)
            assert cat in ("Lecture", "Tutorial", "Practical", "Assignment", "Test", "Others")
            assert conf in ("high", "low")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_classifier.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/classifier.py`**

Implement the exact priority pipeline from Spec Section 5.3:
1. Admin/Others explicit rules (`attendance`, `postponement`, `haze`, `teams code`, `ai policy`, `welcome note`, `syllabus`, `briefing`, `obe`, `formula list`, `no class`, `online class`, `medical reasons`).
2. Lecture prefix override (`^L\d+[_\s-]` stays `Lecture` even if title mentions `(Assignment Reference)`).
3. Strong category keywords in order: `Test` → `Assignment` → `Practical` → `Tutorial` → `Lecture`.
4. Preceding `section_label` mapping (`notes` → `Lecture`, `tutorial` → `Tutorial`, `practical`/`lab` → `Practical`, `assignment` → `Assignment`, `test`/`exam` → `Test`, `others`/`syllabus` → `Others`) and optional unanimous `neighbor_categories` fallback.
5. Default `("Others", "low")`.
For `is_updated_sibling`, strip trailing `(?:\s*[-–]\s*|\s+)updated\b.*$` / `revised` / `v\d+` case-insensitively and check normalized match against `existing_titles`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_classifier.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/classifier.py tests/test_classifier.py
git commit -m "feat: add deterministic WBLE resource classifier and updated-sibling detector"
```

---

### Task 4: Manifest Store, Explorer Reconciliation & 3-Way Manifest Merge

**Files:**
- Create: `wble_organizer/manifest.py`
- Test: `tests/test_manifest.py`

**Interfaces:**
- Consumes: `Course`, `LibraryFile`, `ManifestEntry` from `wble_organizer.models`, `atomic_write_bytes`, `ensure_within_root`, `sha256_file` from `wble_organizer.paths`
- Produces in `wble_organizer/manifest.py`:
  - `MANIFEST_REL_PATH = ".wble-organizer/manifest.json"`
  - `COURSES_REL_PATH = ".wble-organizer/courses.json"`
  - `load_manifest(library_root: Path) -> dict[str, ManifestEntry]`
  - `save_manifest(library_root: Path, entries: dict[str, ManifestEntry]) -> None`
  - `load_courses(library_root: Path) -> list[Course]`
  - `save_courses(library_root: Path, courses: list[Course]) -> None`
  - `reconcile_workspace(library_root: Path, entries: dict[str, ManifestEntry], now_iso: str | None = None) -> tuple[dict[str, ManifestEntry], list[str], list[str]]` returning `(updated_entries, moved_keys, deleted_keys)`
  - `move_library_file(library_root: Path, relative_path: str, new_category: str, entries: dict[str, ManifestEntry], subfolder: str = "") -> str` (returns new `relative_path`, sets `user_moved=True` if WBLE-tracked)
  - `restore_deleted_entry(entries: dict[str, ManifestEntry], key: str) -> ManifestEntry` (sets `deleted=False, deleted_at=None`)
  - `list_library_files(library_root: Path, entries: dict[str, ManifestEntry]) -> list[LibraryFile]`
  - `merge_manifests(base: dict[str, ManifestEntry], local: dict[str, ManifestEntry], remote: dict[str, ManifestEntry], local_modified_paths: set[str], remote_modified_paths: set[str]) -> tuple[dict[str, ManifestEntry], list[dict]]` returning `(merged_entries, delete_edit_conflicts)`

- [ ] **Step 1: Write failing tests in `tests/test_manifest.py`**

```python
from pathlib import Path
from wble_organizer.manifest import (
    list_library_files,
    load_manifest,
    merge_manifests,
    move_library_file,
    reconcile_workspace,
    save_manifest,
)
from wble_organizer.models import ManifestEntry
from wble_organizer.paths import sha256_file

def _entry(mid: str, rel: str, sha: str, **kw) -> ManifestEntry:
    defaults = dict(
        key=ManifestEntry.make_key(mid),
        module_id=mid, sub_path="", course_id="16240", title=Path(rel).stem,
        source_url=f"https://ewble-sl.utar.edu.my/mod/resource/view.php?id={mid}",
        remote_etag=None, last_modified=None, original_sha256=sha,
        category="Others", relative_path=rel, confidence="high",
        user_moved=False, deleted=False, deleted_at=None,
        updated_at="2026-12-16T01:00:00Z",
    )
    defaults.update(kw)
    return ManifestEntry(**defaults)

def test_reconcile_detects_explorer_move_to_custom_subfolder_and_sticky_delete(tmp_path: Path):
    orig = tmp_path / "UECM1723" / "Others" / "Question.pdf"
    orig.parent.mkdir(parents=True)
    orig.write_bytes(b"pdf-a")
    doomed = tmp_path / "UECM1723" / "Others" / "Haze.png"
    doomed.write_bytes(b"img-b")
    entries = {
        "1::": _entry("1", "UECM1723/Others/Question.pdf", sha256_file(orig)),
        "2::": _entry("2", "UECM1723/Others/Haze.png", sha256_file(doomed)),
    }
    # User moves Question.pdf to custom subfolder and deletes Haze.png in Explorer
    new_loc = tmp_path / "UECM1723" / "Assignment" / "Drafts" / "Question.pdf"
    new_loc.parent.mkdir(parents=True)
    orig.rename(new_loc)
    doomed.unlink()

    updated, moved, deleted = reconcile_workspace(tmp_path, entries, now_iso="2026-12-16T02:00:00Z")
    assert moved == ["1::"]
    assert updated["1::"].user_moved is True
    assert updated["1::"].relative_path == "UECM1723/Assignment/Drafts/Question.pdf"
    assert deleted == ["2::"]
    assert updated["2::"].deleted is True
    assert updated["2::"].deleted_at == "2026-12-16T02:00:00Z"

def test_list_library_files_includes_personal_files_and_subfolders(tmp_path: Path):
    p1 = tmp_path / "UECM1723" / "Lecture" / "Topic 1.pdf"
    p2 = tmp_path / "UECM1723" / "Assignment" / "Drafts" / "MyDraft.docx"
    p3 = tmp_path / "UECM1723" / "Assignment" / "~$MyDraft.docx"
    for p in (p1, p2, p3):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    entries = {"1::": _entry("1", "UECM1723/Lecture/Topic 1.pdf", sha256_file(p1), category="Lecture")}
    files = list_library_files(tmp_path, entries)
    rels = {f.relative_path: f for f in files}
    assert "UECM1723/Lecture/Topic 1.pdf" in rels and rels["UECM1723/Lecture/Topic 1.pdf"].is_wble is True
    assert "UECM1723/Assignment/Drafts/MyDraft.docx" in rels and rels["UECM1723/Assignment/Drafts/MyDraft.docx"].is_wble is False
    assert "UECM1723/Assignment/~$MyDraft.docx" not in rels

def test_merge_manifests_lww_and_delete_vs_edit_safety():
    base = {"1::": _entry("1", "C/Lecture/T1.pdf", "aaa", updated_at="2026-12-16T01:00:00Z")}
    local = {"1::": _entry("1", "C/Lecture/T1.pdf", "aaa", deleted=True, deleted_at="2026-12-16T02:00:00Z", updated_at="2026-12-16T02:00:00Z")}
    remote = {"1::": _entry("1", "C/Lecture/T1.pdf", "aaa", updated_at="2026-12-16T01:00:00Z")}
    merged, conflicts = merge_manifests(base, local, remote, set(), {"C/Lecture/T1.pdf"})
    assert len(conflicts) == 1
    assert merged["1::"].deleted is False  # Preserve edited file until user resolves
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_manifest.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/manifest.py`**

Store normalized POSIX-style forward-slash `relative_path` strings in JSON so paths compare identically across commits. Ignore `.git`, `.wble-organizer`, and transient Office/Windows files (`~$*`, `*.tmp`, `Thumbs.db`, `desktop.ini`, `.DS_Store`) in `list_library_files` and `reconcile_workspace`. In `reconcile_workspace`, match missing tracked files first by SHA-256 within the same course folder, then by exact filename within the same course folder before marking `deleted=True`. In `merge_manifests`, merge keys as union of `base | local | remote`; for differing entries use `updated_at` LWW, except when one side sets `deleted=True` while the other side modified the file path (present in `local_modified_paths` or `remote_modified_paths`), in which case keep `deleted=False` and append to `delete_edit_conflicts`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_manifest.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/manifest.py tests/test_manifest.py
git commit -m "feat: add manifest store, Explorer move/delete reconciliation, and 3-way manifest merge"
```

---

### Task 5: Authenticated WBLE Resource Extractor

**Files:**
- Create: `wble_organizer/wble_extractor.py`
- Test: `tests/test_wble_extractor.py`

**Interfaces:**
- Consumes: `Course`, `ExtractSummary`, `ManifestEntry`, `SessionExpiredError`, `WbleResource` from `wble_organizer.models`; `parse_course_page`, `is_logged_in_html` from `wble_organizer.wble_parser`; `classify_resource`, `is_updated_sibling` from `wble_organizer.classifier`; `atomic_write_bytes`, `disambiguate_path`, `ensure_within_root`, `sanitize_filename`, `sha256_file` from `wble_organizer.paths`
- Produces in `wble_organizer/wble_extractor.py`:
  - `WBLE_HOST = "ewble-sl.utar.edu.my"`
  - `extract_course(client: httpx.Client, course: Course, library_root: Path, entries: dict[str, ManifestEntry], on_progress: Callable[[str], None] | None = None) -> ExtractSummary`

- [ ] **Step 1: Write failing tests in `tests/test_wble_extractor.py`**

Use `httpx.MockTransport` to test all Moodle 1.9 resource modes + Review Focus #1 (filename collision) and #4 (mid-extraction session expiry):

```python
from pathlib import Path
import httpx
import pytest
from wble_organizer.models import Course, ManifestEntry, SessionExpiredError
from wble_organizer.wble_extractor import extract_course

def test_external_redirect_saves_url_shortcut_not_html(tmp_path: Path):
    course_html = '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a><table><tr id="section-0"><td><ul><li class="activity resource" id="module-500"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=500"><img class="activityicon" src="web.gif"><span>Teams Link<span class="accesshide"> file</span></span></a></li></ul></td></tr></table>'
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
    assert "URL=https://teams.microsoft.com/l/team/abc" in shortcut.read_text()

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
            return httpx.Response(200, text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><iframe src="https://ewble-sl.utar.edu.my/file.php/16240/Topic1.pdf"></iframe>', headers={"content-type": "text/html"})
        if "Topic1.pdf" in u:
            return httpx.Response(200, content=remote_pdf["bytes"], headers={"content-type": "application/pdf"})
        if "view.php?id=502" in u:
            return httpx.Response(200, text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">o</a><a href="https://ewble-sl.utar.edu.my/file.php/16240/a.pdf">a.pdf</a><a href="https://ewble-sl.utar.edu.my/file.php/16240/b.pdf">b.pdf</a>', headers={"content-type": "text/html"})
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
        return httpx.Response(200, content=b"%PDF-1.4 " + str(req.url).encode(), headers={"content-type": "application/pdf", "content-disposition": 'attachment; filename="Question.pdf"'})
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
    course_html = '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=1">Out</a><table><tr id="section-1"><td><ul><li class="activity resource" id="module-600"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=600"><img class="activityicon" src="pdf.gif"><span>Topic 1<span class="accesshide"> PDF document</span></span></a></li></ul></td></tr></table>'
    def handler(req: httpx.Request) -> httpx.Response:
        if "course/view.php" in str(req.url):
            return httpx.Response(200, text=course_html, headers={"content-type": "text/html"})
        return httpx.Response(302, headers={"location": "https://ewble-sl.utar.edu.my/login/index.php"})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(SessionExpiredError):
        extract_course(client, Course("16240", "UECM1723 Math", "UECM1723 Math", True), tmp_path, {})
    assert list(tmp_path.rglob("*.pdf")) == [] and list(tmp_path.rglob("*.html")) == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_wble_extractor.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/wble_extractor.py`**

Use manual redirect stepping (`follow_redirects=False`, max 5 hops) so every `3xx` hop is checked against `WBLE_HOST`:
- Redirect to `/login/index.php` (or 200 HTML where `not is_logged_in_html(text)`) raises `SessionExpiredError`.
- Redirect to any host other than `WBLE_HOST` stops immediately and writes `[InternetShortcut]\nURL=<target>\n` as `<sanitized_title>.url`.
- Non-HTML response writes binary file using `Content-Disposition` filename → URL basename → sanitized title + MIME extension.
- HTML response on `WBLE_HOST` extracts embedded `<frame src>`, `<iframe src>`, `<object data>`, or `<a href*="file.php">` links; if 1+ found, downloads each under `sub_path` (empty for single embedded wrapper, relative filename for multi-file directory); if 0 found, saves cleaned HTML body as `<title>.html` under `Others`.
- Before writing any new file, check existing files on disk; if occupied by a different manifest key, call `disambiguate_path(target, module_id)`.
- On existing entry with changed bytes: compare local file SHA-256 against `entry.original_sha256`; if equal, replace cleanly; if modified locally, write `<stem> (WBLE Updated YYYY-MM-DD)<ext>` alongside and increment `summary.updated_conflicts`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_wble_extractor.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/wble_extractor.py tests/test_wble_extractor.py
git commit -m "feat: add incremental WBLE extractor with domain guard, multi-file support, and local-edit safety"
```

---

### Task 6: 3-Way PDF Annotation Diff & Merger

**Files:**
- Create: `wble_organizer/pdf_merger.py`
- Test: `tests/test_pdf_merger.py`

**Interfaces:**
- Consumes: `AnnotationConflict`, `PdfMergeResult` from `wble_organizer.models`, `atomic_write_bytes` from `wble_organizer.paths`
- Produces in `wble_organizer/pdf_merger.py`:
  - `analyze_pdf_merge(base_bytes: bytes | None, local_bytes: bytes, remote_bytes: bytes) -> PdfMergeResult`
  - `apply_pdf_merge(local_bytes: bytes, remote_bytes: bytes, result: PdfMergeResult, resolutions: dict[str, str], output_path: Path, backup_dir: Path) -> Path` where `resolutions` maps `conflict_id -> "local" | "remote" | "both"`

- [ ] **Step 1: Write failing tests in `tests/test_pdf_merger.py`**

Build real in-memory multi-page PDFs with `pypdf.PdfWriter` + `DictionaryObject`/`ArrayObject` annotations (Highlight, FreeText, Text+Popup, Ink) covering:
1. Auto-merge non-overlapping additions (laptop highlights page 1, PC highlights page 2 → 0 conflicts, both highlights in output PDF).
2. Respect single-side deletion (BASE has highlight A; laptop deletes A, PC adds highlight B → A stays deleted, B is present).
3. Same-annotation edit conflict & overlapping `/Rect` spatial conflict → surfaced in `result.conflicts` and resolved via `apply_pdf_merge(..., resolutions={...})`.
4. **Review Focus #3:** Annotations without `/NM` (fingerprint fallback) and linked `/Popup` annotations preserved cleanly without duplicating unchanged annotations.
5. Base PDF content divergence (different page count or modified page text stream) → `result.base_diverged is True`, no blind annotation merge.
6. Backup files written into `backup_dir` before atomic output write, and merged PDF re-parses cleanly with `pypdf.PdfReader`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_pdf_merger.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/pdf_merger.py`**

1. Compute per-page base content hash from `page.get_contents().get_data()` (normalizing whitespace) and page count; if `LOCAL` and `REMOTE` differ, return `PdfMergeResult(base_diverged=True, ...)`.
2. For each page, read `/Annots` excluding `/Subtype == /Popup` (attach `/Popup` to its parent annotation when cloning so popups are never double-counted or orphaned).
3. Canonical identity key per annotation: `str(annot["/NM"]).strip()` if `/NM` present and non-empty; else SHA-256 of `(subtype, tuple(round(float(x)/2)*2 for x in rect), contents_norm, geometry_hash)` where `geometry_hash` hashes `/QuadPoints` or `/InkList` rounded to 2pt.
4. Payload hash covers subtype, rect, contents, color (`/C`), border/opacity, quadpoints/inklist, and linked popup contents.
5. Run 3-way set diff per page (`BASE`, `LOCAL`, `REMOTE`), flagging overlapping `/Rect` boxes (IoU or intersection area > 0 with 2pt padding) between newly added `LOCAL` and `REMOTE` annotations as `kind="overlap"` (default suggestion `"both"`), and dual edits or edit-vs-delete as `kind="edit"` / `kind="delete_edit"`.
6. In `apply_pdf_merge`: back up `local_bytes` and `remote_bytes` to `backup_dir`, clone `local_bytes` into a fresh `PdfWriter`, rebuild each page's `/Annots` from reconciled + resolved annotations (cloning remote annotation objects + their `/AP` and `/Popup` streams into `writer`), serialize to bytes, verify with `PdfReader(io.BytesIO(out_bytes))`, and write via `atomic_write_bytes`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_pdf_merger.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/pdf_merger.py tests/test_pdf_merger.py
git commit -m "feat: add 3-way PDF annotation diff and merger with backup safety"
```

---

### Task 7: Git-Backed Sync, Size Guard, Conflict Orchestrator & Version History

**Files:**
- Create: `wble_organizer/git_sync.py`
- Test: `tests/test_git_sync.py`

**Interfaces:**
- Consumes: `FileLockedError`, `HistoryCommit`, `SyncConflict`, `SyncResult` from `wble_organizer.models`; `load_manifest`, `save_manifest`, `reconcile_workspace`, `merge_manifests` from `wble_organizer.manifest`; `analyze_pdf_merge`, `apply_pdf_merge` from `wble_organizer.pdf_merger`
- Produces in `wble_organizer/git_sync.py`:
  - `MAX_FILE_SIZE_BYTES = 95 * 1024 * 1024`
  - `init_library_repo(library_root: Path, remote_url: str | None = None, branch: str = "main") -> None`
  - `sync_library(library_root: Path, device_name: str, branch: str = "main") -> SyncResult`
  - `resolve_sync_conflict(library_root: Path, conflict_path: str, choice: str, pdf_resolutions: dict[str, str] | None = None) -> None`
  - `complete_merge_and_push(library_root: Path, device_name: str, branch: str = "main") -> SyncResult`
  - `get_history(library_root: Path, limit: int = 30) -> list[HistoryCommit]`
  - `extract_version_to_temp(library_root: Path, commit_sha: str, relative_path: str) -> Path`
  - `restore_file_version(library_root: Path, commit_sha: str, relative_path: str, device_name: str) -> str` (returns new commit SHA)

- [ ] **Step 1: Write failing tests in `tests/test_git_sync.py`**

Spin up a real temporary bare Git repo (`git init --bare`) plus two clones (`laptop/` and `pc/`) to test end-to-end sync without mocks:
1. Clean sync round-trip: laptop adds PDF + manifest → `sync_library` → pc runs `sync_library` → pc has file & manifest.
2. Auto-merged PDF conflict: laptop highlights page 1, pc highlights page 2 on same PDF → pc runs `sync_library` → automatically resolved via `pdf_merger`, pushed cleanly, `result.auto_merged_pdfs == [...]`, both highlights present!
3. Manual PDF conflict & resolution: laptop and pc edit same highlight text → `sync_library` pauses with `SyncConflict(kind="pdf_annotation")`, calling `resolve_sync_conflict` + `complete_merge_and_push` finishes cleanly and pushes.
4. Pre-commit 95 MB size guard (parametrize threshold via optional arg or monkeypatch `MAX_FILE_SIZE_BYTES` to 1 KB in test): oversized file excluded from staging and listed in `result.oversized_warnings`, remaining files still sync.
5. **Review Focus #2:** File locked during restore/merge (`PermissionError` simulated) raises `FileLockedError(path)` cleanly without corrupting the file or committing partial state.
6. **Review Focus #5:** Offline commit when remote URL is unreachable keeps local commit intact (`result.offline is True`, `result.committed is True`), and history + `restore_file_version` creates a clean new commit restoring prior bytes.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_git_sync.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/git_sync.py`**

Run all git commands via `subprocess.run(["git", ...], cwd=library_root, capture_output=True, text=True, encoding="utf-8")` (binary mode for `git show :1:<path>`). Write `.gitignore` idempotently during `init_library_repo`. During `sync_library`:
1. Reconcile workspace + save updated `manifest.json`.
2. Check untracked/modified files against `MAX_FILE_SIZE_BYTES`; stage only allowed files (`git add -- <paths>`).
3. Commit with readable summary (`f"{device_name}: updated {n} file(s)"`) if staged changes exist.
4. `git fetch origin`; if offline/network error, return `SyncResult(offline=True, ...)`.
5. If remote branch exists, `git merge --no-edit origin/<branch>`.
6. On merge conflict, inspect `git diff --name-only --diff-filter=U`:
   - Auto-resolve `.wble-organizer/manifest.json` via `merge_manifests`.
   - For each conflicted `.pdf`, read `:1:`, `:2:`, `:3:` via `git show` and run `analyze_pdf_merge`; if `not base_diverged and not conflicts`, apply merge immediately and `git add`; otherwise add to `result.conflicts`.
   - Other conflicted files add to `result.conflicts` as `kind="binary"`.
   - If all conflicts auto-resolved, commit merge and `git push origin <branch>`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_git_sync.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/git_sync.py tests/test_git_sync.py
git commit -m "feat: add Git-backed sync engine, 95MB guard, PDF conflict orchestration, and history restore"
```

---

### Task 8: Milestone 0 Live WBLE Login Spike & WebView2 Auth Module

**Files:**
- Create: `wble_organizer/wble_login.py`
- Create: `scripts/spike_wble_login.py`
- Test: `tests/test_wble_login.py`

**Interfaces:**
- Consumes: `is_logged_in_html`, `parse_enrolled_courses` from `wble_organizer.wble_parser`; `WBLE_HOST` from `wble_organizer.wble_extractor`
- Produces in `wble_organizer/wble_login.py`:
  - `WBLE_LOGIN_URL = "https://ewble-sl.utar.edu.my/login/index.php"`
  - `WBLE_HOME_URL = "https://ewble-sl.utar.edu.my/"`
  - `cookies_from_webview(raw_cookies: list) -> dict[str, str]` (normalizes `pywebview` `SimpleCookie` list filtered to `utar.edu.my`)
  - `build_authenticated_client(cookies: dict[str, str], user_agent: str) -> httpx.Client`
  - `check_session_alive(client: httpx.Client) -> bool`
  - `open_wble_login_window(profile_dir: Path, on_authenticated: Callable[[dict[str, str], str], None]) -> None` (uses `pywebview` Edge WebView2 with `storage_path=str(profile_dir)`, polls URL/DOM after page loads until off `/login/index.php` and `logout.php` detected, extracts cookies via `window.get_cookies()` + UA via `navigator.userAgent`, closes login window; includes `js_fetch_resource_bytes(window, url)` fallback helper in case WebView2 restricts any cookie)

- [ ] **Step 1: Write failing tests in `tests/test_wble_login.py`**

Test `cookies_from_webview` (converting `http.cookies.SimpleCookie` objects for `ewble-sl.utar.edu.my` while filtering out third-party Google reCAPTCHA cookies), `build_authenticated_client`, and `check_session_alive` against `httpx.MockTransport` (logged-in HTML vs redirected login page).

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_wble_login.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/wble_login.py` and `scripts/spike_wble_login.py`**

Keep `scripts/spike_wble_login.py` tiny (~40 lines): opens `pywebview` Edge WebView2 to `WBLE_LOGIN_URL`, lets user log in + complete reCAPTCHA, prints extracted cookie names (never cookie values!), lists discovered courses via `httpx`, and verifies fetching 1 resource header.

- [ ] **Step 4: Run unit tests to verify pass**

Run: `.venv\Scripts\pytest tests/test_wble_login.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/wble_login.py scripts/spike_wble_login.py tests/test_wble_login.py
git commit -m "feat: add WebView2 WBLE login session manager and Milestone 0 spike script"
```

---

### Task 9: Desktop Dashboard UI, `js_api` Bridge & App Entry Point

**Files:**
- Create: `wble_organizer/api.py`
- Create: `wble_organizer/ui/index.html`
- Create: `wble_organizer/ui/styles.css`
- Create: `wble_organizer/ui/app.js`
- Create: `wble_organizer/__main__.py`
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: all services from Tasks 1–8 (`models`, `manifest`, `classifier`, `wble_parser`, `wble_extractor`, `pdf_merger`, `git_sync`, `wble_login`)
- Produces in `wble_organizer/api.py`:
  - `LocalConfig(library_root: str, device_name: str, remote_url: str, branch: str = "main")` persisted in `.wble-organizer/local/config.json` (and app-level pointer in `%LOCALAPPDATA%/WBLEOrganizer/settings.json`)
  - `OrganizerApi` methods exposed via `pywebview` `js_api`:
    - `get_state() -> dict` (config, courses, sync status, active conflicts count)
    - `configure_library(library_root: str, device_name: str, remote_url: str) -> dict`
    - `set_course_enabled(course_id: str, enabled: bool) -> list[dict]`
    - `rename_course_folder(course_id: str, folder_name: str) -> list[dict]`
    - `start_wble_sync() -> dict` (checks session → opens WebView2 login if needed → refreshes courses + extracts enabled courses → returns summary)
    - `list_files(course_folder: str | None = None, category: str | None = None) -> dict` (returns active files + ignored WBLE items)
    - `move_file(relative_path: str, new_category: str, subfolder: str = "") -> dict`
    - `delete_file(relative_path: str) -> dict` (deletes on disk + marks sticky `deleted=True` if WBLE-tracked)
    - `restore_ignored_item(manifest_key: str) -> dict`
    - `open_in_edge(relative_path: str) -> dict` / `open_folder(relative_path: str) -> dict` (`os.startfile` / `msedge` launch)
    - `sync_now() -> dict`
    - `get_history() -> list[dict]`
    - `preview_history_file(commit_sha: str, relative_path: str) -> dict`
    - `restore_history_file(commit_sha: str, relative_path: str) -> dict`
    - `preview_merged_pdf(conflict_path: str, resolutions: dict[str, str]) -> dict`
    - `resolve_conflict(conflict_path: str, choice: str, resolutions: dict[str, str] | None = None) -> dict`
    - `complete_merge() -> dict`

- [ ] **Step 1: Write failing end-to-end API tests in `tests/test_api.py`**

Exercise `OrganizerApi` end-to-end without GUI (injecting a mocked `httpx.Client` for WBLE and a temp bare Git repo for remote):
1. Configure library → extract courses → verify files auto-sorted into `<Course>/<Category>/`.
2. Move a low-confidence file (`Question.pdf`) to `Tutorial` → re-extract → verify file stays in `Tutorial`.
3. Delete an unwanted WBLE file (`Haze.png`) → re-extract → verify it stays deleted and appears in `ignored_items`; call `restore_ignored_item` → verify `deleted=False`.
4. Two `OrganizerApi` instances (`Laptop` and `Home PC`) sharing a bare remote: both annotate the same PDF on different pages → `sync_now()` auto-merges cleanly; both edit the same highlight → `sync_now()` returns conflict → `resolve_conflict()` + `complete_merge()` resolves and pushes cleanly.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\pytest tests/test_api.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `wble_organizer/api.py`, `wble_organizer/__main__.py`, and `wble_organizer/ui/{index.html,styles.css,app.js}`**

Build the 4 focused views from Spec Section 5.6 in vanilla HTML/CSS/JS calling `window.pywebview.api.*`:
1. **Courses & Extract:** onboarding banner if library/remote unconfigured, course checkboxes, **Sync from WBLE** button, progress & newly downloaded / updated summary.
2. **Files & Organize:** course + category filter bar, file table with badges (`WBLE`, `Personal`, `Low Confidence`, `Updated`), **Open in Edge**, **Open Folder**, **Move** dropdown, **Delete**, and collapsible **Ignored WBLE Items** drawer with **Restore**.
3. **Sync & History:** device badge, **Sync Now** button, oversized-file / locked-file banners, expandable commit history with **Preview** & **Restore** per file.
4. **Conflicts:** shown automatically when conflicts exist; per-page PDF annotation comparison cards (`Keep Laptop` / `Keep PC` / `Keep Both`), **Preview Merged PDF in Edge**, and **Complete Merge**.

- [ ] **Step 4: Run full test suite**

Run: `.venv\Scripts\pytest -v`
Expected: ALL tests PASS with 0 failures.

- [ ] **Step 5: Commit**

```bash
git add wble_organizer/api.py wble_organizer/__main__.py wble_organizer/ui tests/test_api.py
git commit -m "feat: add OrganizerApi js_api bridge and 4-view pywebview desktop dashboard"
```

---

## Post-Implementation Verification & Review (Playbook 1)

After Task 9 passes all unit/integration tests:
1. Run `python scripts/spike_wble_login.py` interactively with the user against live `ewble-sl.utar.edu.my` to confirm real UTAR reCAPTCHA + cookie extraction + resource download.
2. Run multi-angle review via subagents (`code-reviewer`, `security-auditor`, `test-engineer`) and fix any Critical/Important findings.
