# WBLE Organizer — Design Specification

Date: 2026-12-16
Status: Draft (pending user approval)

## 1. Intent & Why

UTAR Sungai Long students download course materials from WBLE (`https://ewble-sl.utar.edu.my`), a Moodle 1.9 portal where lecturers organize files inconsistently—some dump an entire semester's slides in Week 1, others drip files weekly, some label sections (`Notes`, `Tutorial`, `Others`), others omit labels or mix notices (`Attendance rate`, `Class Postponement`) right next to lectures. Manually downloading and sorting every file into folders wastes time every week.

After downloading, the student opens PDFs directly in **Microsoft Edge** to highlight and add small notes—both on a **Windows laptop** (including offline in lecture halls) and a **home Windows PC**. Because those edited PDFs live locally on two machines, they fall out of sync when both devices are edited before syncing, or risk overwriting one machine's highlights.

**WBLE Organizer** is a lightweight, local-first Windows desktop app that:
1. Lets the student log into WBLE inside the app (completing UTAR's reCAPTCHA normally) and incrementally extracts all new or updated course materials at once.
2. Automatically sorts downloaded files into clean local category folders right away, while making it effortless to move misclassified files afterward and remembering those moves forever.
3. Syncs the local study library between laptop and home PC via a Git-backed remote (e.g., a private GitHub repository) with human-friendly version history and rollback—no Git commands required.
4. Automatically merges diverging PDF highlights/notes (using 3-way PDF annotation merging against Git's common ancestor) whenever laptop and home PC both edited the same PDF.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **One-app Windows workflow:** Launch one app on laptop or home PC to extract from WBLE, inspect/reorganize files, sync with the other machine, browse version history, and resolve PDF edit conflicts.
- **Incremental, idempotent WBLE extraction:** Handle both Week-1 bulk dumps and weekly dripped uploads by tracking every WBLE resource by its stable Moodle `module-id`.
- **Automatic sorting + sticky manual overrides:** Immediately classify and save files into `<Course>/<Category>/` folders; allow moving any file to another category afterward, and never move it back on subsequent syncs.
- **Offline-first local files:** Files live as ordinary Windows folders so Edge opens, highlights, and saves them normally—even with zero campus Wi-Fi.
- **Safe sync, version history, and PDF annotation merging:** Keep laptop and home PC aligned when online, allow one-click rollback to any prior snapshot, and merge non-conflicting PDF highlights/notes from both devices.

### Non-Goals
- **No automated login or CAPTCHA bypass:** Never store UTAR passwords or attempt to automate/solve Google reCAPTCHA.
- **No custom built-in PDF editor:** The user edits PDFs in Microsoft Edge (or any local PDF viewer they prefer).
- **No hosted web server or cloud SaaS backend:** Uses a private Git remote (e.g., GitHub) the user owns—zero hosting bill, zero custom server ops.
- **No macOS/Linux packaging or multi-user SaaS polish in v1:** Built specifically for the user's Windows laptop and home PC (though standard Python + Git keeps portability straightforward if ever needed).
- **No assignment submission or forum scraping:** Only downloadable course materials/resources are extracted (forum threads and assignment dropboxes are skipped).

### Anti-Goals (Failure Modes Even If Features Technically Work)
- **Silent annotation loss:** Overwriting a locally highlighted PDF because a lecturer re-uploaded a file or because the other PC synced first. Every destructive or ambiguous operation must preserve a recoverable Git commit or backup copy.
- **Fighting the user's folder choices:** Re-downloading or moving a file back to its original auto-sorted category after the user moved it.
- **Triggering reCAPTCHA loops:** Using an automated browser driver (Selenium/Playwright) that Google reCAPTCHA flags and blocks.
- **Bloated footprint:** Bundling a 150MB Chromium runtime or requiring complex manual CLI setup to sync.

## 3. Constraints & Real-World Observations

Grounded in the three saved UTAR WBLE course pages (`UECM1723`, `UEME4253`, `MPU3102`), the UTAR login page, and the target Windows environment:

- **Authentication:** `https://ewble-sl.utar.edu.my/login/index.php` requires username, password, and **Google reCAPTCHA v2**. The user must complete login manually in a genuine, non-automated browser surface (Windows Edge WebView2).
- **Moodle 1.9 structure:**
  - Enrolled courses appear in the `My courses` block as `/course/view.php?id=<course_id>`. UTAR auto-enrolls students in non-academic courses (e.g., `INTERNET ENGLISH LEARNING RESOURCES`, `LIBRARY USER EDUCATION PROGRAMME`), so courses must be selectable.
  - Course contents live in `<tr id="section-N">` rows containing `<li class="activity <type>" id="module-<id>">`:
    - `activity resource`: links to `/mod/resource/view.php?id=<module_id>`, with icon filenames (`pdf.gif`, `zip.gif`, `image.gif`, `word.gif`, `powerpoint.gif`, `icon.gif`) and hidden type text (`PDF document`, `zip archive`, `file`, `Resource`).
    - `activity label`: inline section headings (`Syllabus`, `Notes`, `Tutorial`, `Others`) or long notice blocks.
    - `activity forum` and `activity assignment`: non-downloadable links (skipped).
  - Accessing `/mod/resource/view.php?id=<id>` in Moodle 1.9 can behave in three ways:
    1. Direct HTTP `302` redirect to `file.php/<course_id>/<filename>` (binary download).
    2. HTML wrapper/frameset (`<frame>`, `<iframe>`, `<object>`, or download link pointing to `file.php/...`) embedding the actual file.
    3. Inline HTML resource page (e.g., `Welcome Note_Compulsory to Read`), with no `file.php` attachment—saved as `.html` if enabled, or classified under `Others`.
  - Lecturers upload revised versions either by creating a new module alongside the old one (e.g., `Topic 2 (Part B) ... (1)` and `Topic 2 (Part B) ... (1) Updated`) or by replacing the underlying file of an existing `module-id`.
  - Some courses combine multiple course codes (`UECM1723 / UECM1733`, `UEME4253 / UEEP3413 / EEME4253`).
- **Target environment:** Windows 10/11 with Edge WebView2 built in, Python 3.14, Git 2.52, and GitHub CLI (`gh`) already available.

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| **Approach 1: Edge Extension + Local Companion + Git Sync** | Unpacked Edge MV3 extension piggybacks on the user's logged-in Edge tab, sends files to a local companion dashboard, Git syncs laptop ↔ PC. | Avoids logging in inside a second window, but requires maintaining two moving parts (extension + local app) and enabling Edge Developer Mode on both machines. |
| **Approach 2: Standalone Desktop App (WebView2 Login) + Git Sync *(Selected)*** | Single lightweight Python desktop app (`pywebview` using Windows' built-in Edge WebView2) handles in-app WBLE login, incremental extraction, auto-sorting, move UI, Git-backed sync/history, and 3-way PDF annotation merging. | One app to launch, no Edge Developer Mode nags, genuine non-automated WebView2 avoids reCAPTCHA bot detection, and since extraction is weekly the user isn't doing an extra login. Requires verifying WebView2 cookie extraction against UTAR's live login early (Milestone 0 spike). |
| **Approach 3: Edge Extension + OneDrive / Google Drive Conflict Resolver** | Save organized folders inside OneDrive/Google Drive and add a conflict-copy merger tool. | Smallest codebase, but OneDrive/Drive can silently overwrite open/offline PDFs rather than guaranteeing conflict detection, and lacks a clean cross-course version timeline. |

**Why Approach 2 was selected:** The user prefers a single cohesive desktop app over managing a browser extension plus a separate companion server, while still keeping local files editable in Edge and gaining Git's guaranteed conflict detection and version rollback.

## 5. System Architecture & Component Design

Following a minimal-dependency ("ponytail") architecture, the app is a single Python package using standard library + minimal focused libraries:
- **UI & Login Shell:** `pywebview` (Windows Edge WebView2 backend — zero bundled Chromium, exposes Python methods via `js_api` with no open local TCP port needed).
- **WBLE HTTP & HTML:** `httpx` + `beautifulsoup4` (already installed).
- **PDF Annotation Engine:** `pypdf` (pure Python PDF object/annotation reader & writer).
- **Sync & Version Control:** System `git` CLI via `subprocess` (already installed; no `GitPython` bloat).

```
┌─────────────────────────────────────────────────────────────┐
│                 WBLE Organizer (pywebview)                  │
│  ┌──────────────────────┐    ┌───────────────────────────┐  │
│  │  Dashboard UI (HTML) │    │  WBLE Login Window        │  │
│  │  • Courses & Extract │    │  (Edge WebView2, persists │  │
│  │  • Files & Move      │    │   user profile & cookies) │  │
│  │  • Sync & History    │    └─────────────┬─────────────┘  │
│  │  • PDF Merge View    │                  │ cookies        │
│  └──────────┬───────────┘                  ▼                │
│             │ js_api         ┌───────────────────────────┐  │
│             ▼                │ WBLE Extractor (httpx+BS4)│  │
│  ┌───────────────────────────────────────────────────────┐  │
│  │               Core Application Services               │  │
│  │  • Classifier & Manifest (auto-sort + sticky moves)   │  │
│  │  • Git Sync Manager (commit / pull / push / restore)  │  │
│  │  • 3-Way PDF Annotation Merger (pypdf)                │  │
│  └──────────────────────────┬────────────────────────────┘  │
└─────────────────────────────┼───────────────────────────────┘
                              ▼
        Local Study Library Folder (Git Repository)
        ├── .wble-organizer/manifest.json   (tracked in Git)
        ├── .gitignore                      (ignores local cache/temp)
        ├── UECM1723 Mathematical Techniques/
        │   ├── Lecture/
        │   ├── Tutorial/
        │   ├── Practical/
        │   ├── Assignment/
        │   ├── Test/
        │   └── Others/
        └── ...
```

### 5.1 Milestone 0 Verification Spike (Pre-Build Check)
Before building the full UI, run a minimal throwaway verification check on Windows verifying that `pywebview` (Edge WebView2) loads `https://ewble-sl.utar.edu.my/login/index.php`, lets the user pass reCAPTCHA normally, returns `HttpOnly` `MoodleSession` cookies via `window.get_cookies()`, and downloads a real `/mod/resource/view.php?id=...` file via `httpx`. If `get_cookies()` has any WebView2 quirk with `HttpOnly` cookies, the fallback is executing `fetch()` inside the authenticated WebView2 context via `evaluate_js` and streaming base64/chunks back to Python.

### 5.2 WBLE Login & Incremental Extractor
- **Login flow:** Clicking **Sync WBLE** checks whether the persisted WebView2 session is still authenticated (lightweight `GET` to WBLE home checking for `logout.php`). If expired, opens a child WebView2 window at `https://ewble-sl.utar.edu.my/login/index.php`. Once login succeeds (redirect off `/login/index.php` and `logout.php` detected), cookies are handed to `httpx.Client` (matching the WebView2 `User-Agent`) and the login window closes.
- **Course discovery & selection:** Parses the `My courses` list for all `(course_id, course_name)` pairs. Users toggle which courses to sync; non-academic university courses (those without a standard course code like `[A-Z]{4}\d{4}`) default to unchecked on first discovery. *(My call — easy to toggle in UI.)*
- **Resource extraction:** For each enabled course, fetches `/course/view.php?id=<course_id>` and walks sections in order, tracking the nearest preceding short `activity label` (e.g., `Syllabus`, `Notes`, `Tutorial`, `Others`) as section context for each `activity resource`.
- **Resolving `/mod/resource/view.php?id=<id>`:**
  1. Inspect redirects carefully (respecting the `ewble-sl.utar.edu.my` domain boundary). If a resource redirects to an **external domain** (e.g., MS Teams, YouTube, Google Drive), do **not** download or archive the external webpage HTML—instead save a standard Windows `.url` shortcut (`[InternetShortcut]\nURL=<target>`) in its classified folder. *(My call.)*
  2. If staying on WBLE and response `Content-Type` is not `text/html`, download directly using `Content-Disposition` filename (fallback: URL basename, fallback: sanitized resource title + extension from MIME type).
  3. If `text/html` on WBLE, inspect for Moodle 1.9 wrapper patterns (`<frame>`, `<iframe>`, `<object data=...>`, or one or more `file.php/...` links—supporting both single-file wrappers and Moodle 1.9 **multi-file directory resources**). Download every resolved `file.php` attachment. *(My call.)*
  4. If no `file.php` attachment or external redirect exists (true inline HTML resource like `Welcome Note`), save the cleaned HTML body as `<title>.html` under `Others`.
- **Incremental tracking, sticky deletions & safe updates:**
  - Every extracted WBLE item is keyed in `.wble-organizer/manifest.json` by composite key `<module_id>::<sub_path>` (where `sub_path` is `""` for single-file/shortcut/HTML resources and the relative path for multi-file directory resources) so multi-file Moodle directory resources are supported from day one without schema migrations. *(My call.)*
  - Each manifest entry records `module_id`, `sub_path`, `course_id`, `title`, `source_url`, `remote_etag`/`last_modified`, `original_sha256`, `category`, `relative_path`, `user_moved`, `deleted`, `deleted_at`, and `updated_at` (ISO-8601 UTC).
  - On re-sync:
    - **Existing entry with `deleted: true`:** Skip unconditionally (sticky ignore—never re-downloaded unless the user explicitly restores/un-ignores it).
    - **Existing entry, unchanged remote metadata/hash:** Skip.
    - **Existing entry, changed remote file:** Check local file hash against `original_sha256`.
      - If local file is **unmodified** (user never annotated it): safely replace with new version and update `original_sha256`.
      - If local file **was modified locally** (user highlighted/annotated it): do **not** overwrite. Save the new download alongside as `<stem> (WBLE Updated YYYY-MM-DD)<ext>`, mark it as an update notice in the dashboard, and optionally offer to copy existing annotations onto the new PDF (best-effort page-count match).
    - **New `module_id` whose title looks like an updated sibling** (e.g., `Topic 2 ... (1) Updated` matching `Topic 2 ... (1)`): download as a normal new file in the same category and badge it as `Updated` in the UI so the student notices immediately.

### 5.3 Auto-Sorter & Sticky Override Manifest
- **Folder layout:** `<LibraryRoot>/<CleanCourseFolder>/<Category>/<SanitizedFilename>`
  - Default categories *(My call — fixed standard set matching user's request, extensible later)*:
    - `Lecture`
    - `Tutorial`
    - `Practical`
    - `Assignment`
    - `Test`
    - `Others`
  - Empty category folders are not created until a file lands in them.
  - Course folder names are shortened sensibly (e.g., `UECM1723 Mathematical Techniques` derived from the course title, user-renamable in course settings).
- **Deterministic classification priority** (evaluated top-to-bottom on `(resource_title, filename, preceding_label, icon_type)`):
  1. **Explicit user override:** If `module_id` already exists in `manifest.json` with `user_moved: true`, keep its current category/path unconditionally.
  2. **Strong filename/title keywords:**
     - `Test`: `test`, `midterm`, `final exam`, `quiz`, `exam`, `past year` (except pure notices? Wait: `Notice for Test` → `Test` or `Others`; placing test notices/results/solutions in `Test` keeps everything test-related together; `Attendance`, `Postponement`, `Haze`, `Teams Code`, `AI Policy`, `Welcome Note`, `Syllabus`, `Briefing`, `OBE`, `Formula` → `Others`).
     - `Assignment`: `assignment`, `assessment`, `rubric`, `cover page`, `case study`, `project`, `coursework`, `presentation` (unless prefixed as lecture `L\d+` like `L5_... (Assignment Reference)`, which stays in `Lecture`).
     - `Practical`: `practical`, `lab`, `experiment`, `workshop`.
     - `Tutorial`: `tutorial`, `tut\b`, `exercise` (note: `Topic 6 Solution (Exercise 2)` → `Tutorial` or `Lecture`; `tutorial` / `tut` strongly maps to `Tutorial`).
     - `Lecture`: `lecture`, `topic\s*\d+`, `chapter\s*\d+`, `week\s*\d+\s*note`, `^L\d+[_\s-]`, `slides`, `notes`, `supplementary`.
  3. **Preceding section label fallback:** If title is vague (e.g., `Question`, `Sample`), inherit from nearest short `activity label` (`Notes` → `Lecture`, `Tutorial` → `Tutorial`, `Practical`/`Lab` → `Practical`, `Assignment` → `Assignment`, `Test` → `Test`, `Others`/`Syllabus` → `Others`) or neighboring items in the same section.
  4. **Fallback:** `Others`, flagged with `confidence: "low"` in the dashboard so the user can spot and move it in one click.
- **Post-sort Move, Sticky Deletion & Explorer Reconciliation:**
  - **Full-folder support:** Users may freely place their own non-WBLE files (assignment drafts, personal PDF notes, extracted `.zip` contents) and create custom subfolders (e.g., `Assignment/Drafts/`) anywhere inside `<LibraryRoot>`. The `Files & Organize` view walks the actual filesystem under `<LibraryRoot>` and overlays `manifest.json` metadata (showing WBLE badges, `Low-Confidence`, `Updated`, and `Personal` files).
  - In the dashboard, any file (WBLE or personal) can be moved to another category or subfolder. For WBLE-tracked files, the app moves the file on disk and updates `manifest.json` (`category`, `relative_path`, `user_moved: true`, `updated_at`).
  - **File Explorer reconciliation (moves & sticky deletions):** Before every WBLE extract or Git sync, the app verifies every non-deleted `manifest.json` entry against disk:
    - If a tracked file is missing from `relative_path`, scan the course folder tree (including custom subfolders) by exact SHA-256 hash or matching filename.
    - **Found elsewhere:** Update `relative_path`, set `user_moved: true`, update `updated_at`—preserving moves into arbitrary subfolders without re-downloading duplicates.
    - **Not found anywhere:** Mark the entry as `deleted: true`, set `deleted_at` and `updated_at` (sticky ignore). Subsequent WBLE syncs will never re-download it, and Git sync propagates the deletion to the other PC.
  - **Ignored / Deleted items recovery:** The dashboard provides an **Ignored WBLE Items** panel per course listing all `deleted: true` entries, with a one-click **Restore / Re-download** button (clears `deleted: false` and restores from Git history or re-downloads from WBLE).

### 5.4 Git-Backed Sync & Version Control
- **Library as a Git repo:** The local study library root is a standard Git repository synced to a private remote (GitHub private repo, configured once on setup via repo URL or `gh` CLI).
- **What is tracked vs ignored:**
  - Tracked: the entire `<LibraryRoot>` study tree (all course folders, WBLE files, user-added notes/drafts, unzipped archives, custom subfolders) + `.wble-organizer/manifest.json` + `.wble-organizer/courses.json` (so course selections, manual moves, and sticky deletions sync automatically between laptop and PC).
  - Ignored (`.gitignore`): `.wble-organizer/local/` (machine-local settings, WebView2 browser profile/cookies, temp download staging, pre-merge backups) plus OS/Office transient temp files (`~$*`, `*.tmp`, `Thumbs.db`, `desktop.ini`, `.DS_Store`).
- **One-click Sync workflow:**
  1. Run Explorer reconciliation (detect moves into any category/subfolder and mark local deletions as sticky tombstones in `manifest.json`).
  2. **Pre-commit file size guard:** Scan new/modified files before staging; if any file exceeds **95 MB** (GitHub's 100 MB limit), warn the user with the exact path, skip staging that file, and offer to add it to `.gitignore` or leave it local so the rest of the sync never breaks.
  3. Auto-commit local changes with a readable message (e.g., `Laptop: updated 2 PDFs (UECM1723)` or `WBLE sync: +3 files`).
  4. `git fetch origin` and attempt `git merge origin/<branch>` (preferring merge over rebase so history stays intact and 3-way conflict stages `:1:` BASE, `:2:` LOCAL, `:3:` REMOTE are always cleanly available).
  5. If clean merge → `git push origin <branch>`. Done!
  6. If conflict occurs:
     - **Manifest JSON conflict:** Resolved automatically by deterministic merge: union of all `<module_id>::<sub_path>` entries; for entries present on both sides with differing `relative_path`, `user_moved`, or `deleted` state, newer `updated_at` wins—**except** if one side deleted a file (`deleted: true`) while the other side modified the actual file contents after `deleted_at`, preserve the modified file and surface a clear conflict prompt so edits are never silently lost.
     - **PDF conflict (WBLE or user-added):** Handed directly to the **3-Way PDF Annotation Merger** (Section 5.5), which operates on any `.pdf` in the Git repo regardless of whether it has a `manifest.json` entry.
     - **Other binary/text file conflict (ZIP/DOCX/image/notes):** Prompt user to pick Keep Laptop, Keep PC, or Keep Both.
- **Version History & Restore:**
  - Dashboard shows recent sync/extraction snapshots (`git log`) with human-readable summaries (timestamp, device name, files touched).
  - Clicking any file in a past snapshot lets the user **Preview/Open** (extracted to temp and opened in Edge) or **Restore this version** (restores file content cleanly as a new commit so history is never lost).
- **Large repo hygiene *(My call)*:** Recommend one repository per semester (or year) in setup guidance so repos stay fast and well within GitHub's soft size limits (and warn if any single WBLE file exceeds 95 MB before committing, since GitHub rejects files >100 MB).

### 5.5 3-Way PDF Annotation Diff & Merger
When Git detects a conflict on a `.pdf` file, Git provides all three versions via `git show :1:<path>` (BASE), `git show :2:<path>` (LOCAL / this device), and `git show :3:<path>` (REMOTE / other device):

1. **Base content sanity check:** Compare page count and normalized page content stream hashes (excluding `/Annots`) between LOCAL and REMOTE.
   - If page counts or base page contents differ (meaning the underlying PDF itself was replaced, not just annotated), do **not** attempt blind annotation merging—show a clear warning and let the user choose **Keep Laptop**, **Keep PC**, or **Keep Both (save side-by-side)**.
2. **Annotation extraction (`pypdf`):** For each page `p` in `BASE`, `LOCAL`, and `REMOTE`, extract every annotation dictionary in `page["/Annots"]` and compute a canonical identity key:
   - Primary key: `/NM` (PDF unique annotation identifier, if present and non-empty).
   - Fallback fingerprint (for editors that omit or regenerate `/NM`): `(subtype, rounded_rect_2pt, normalized_contents, quadpoints_or_ink_hash)`.
3. **3-way per-page reconciliation:**
   - **Unchanged:** Present in BASE, LOCAL, and REMOTE with identical payload → keep.
   - **Added on one side only** (`LOCAL - BASE` or `REMOTE - BASE`):
     - Check bounding-box (`/Rect`) overlap against annotations added on the *other* side on the same page.
     - No overlap → **auto-merge** (include cleanly).
     - Overlapping `/Rect` on the same page → flag as a **spatial conflict** for user review (default suggestion: Keep Both, since two highlights/notes near each other are usually both wanted).
   - **Deleted on one side only** (present in BASE, removed on one side, unchanged on the other) → **respect the deletion** (drop it).
   - **Modified on one side only** (same `/NM` or same rect/subtype, changed `/Contents` or color on one side, unchanged on the other) → take the modified version.
   - **Modified on both sides (or modified on one, deleted on the other)** → flag as an **edit conflict** for user review.
4. **Output & Safety:**
   - Before writing the merged PDF, copy both LOCAL and REMOTE conflicting PDFs into `.wble-organizer/local/backups/<timestamp>/` so nothing can ever be lost.
   - If **zero conflicts** remain after 3-way merge: write merged PDF atomically (clone annotation objects + their `/AP` appearance streams and linked `/Popup` objects into a fresh copy of `LOCAL`), verify it parses cleanly with `pypdf`, stage via `git add`, complete the merge commit, and push—showing a clear toast ("Merged highlights from Laptop + PC on 2 pages").
   - If **manual conflicts** remain: display them in the **PDF Merge View** grouped by page number (showing annotation type, quoted comment text, author/timestamp, and bounding location) with one-click **Keep Laptop / Keep PC / Keep Both** toggles, plus a **Preview Merged PDF in Edge** button before confirming the merge commit.

### 5.6 Dashboard UI Structure
Four focused views in a single clean desktop window (vanilla HTML/CSS/JS served inside `pywebview` — no heavy React/Webpack build pipeline needed):
1. **Courses & Extract:** Enabled courses list, last WBLE sync time, big **Sync from WBLE** button, live progress log, and summary of newly downloaded / updated files.
2. **Files & Organize:** Course/category/subfolder filter view (combining live filesystem walk + manifest metadata), list of WBLE and personal files with quick **Open in Edge**, **Open Folder**, one-click **Move to Category**, and an **Ignored WBLE Items** drawer to restore/re-download previously deleted WBLE files; highlights recently downloaded, `Low-Confidence`, and `WBLE Updated` items at the top.
3. **Sync & History:** Device name badge (e.g., `Laptop` / `Home PC`), Sync status (ahead/behind/local edits), one-click **Sync Now** button, and expandable version timeline with **Preview** and **Restore** per file.
4. **Conflicts (shown when active):** Side-by-side per-page annotation conflict list + **Preview Merged PDF** + **Complete Merge** button.

### 5.7 Security & Reliability Guardrails
- **Zero credential storage:** UTAR credentials are never read, intercepted, or stored by the app; WebView2 handles login natively.
- **No open network listener:** Frontend communicates with Python strictly via `pywebview`'s `js_api` bridge (no `localhost` port exposed to other local processes or browser tabs).
- **Path traversal & Windows filename safety:** All WBLE course names and downloaded filenames are stripped of illegal Windows characters (`<>:"/\|?*`), reserved names (`CON`, `NUL`, etc.), `..` segments, and long-path overflow before writing, and resolved paths are verified to stay strictly inside `LibraryRoot`.
- **Edge file-lock handling:** Windows locks files open in some apps; if a file cannot be replaced during sync/merge because it is locked, surface a clear prompt naming the locked file and let the user retry after closing the tab—never crash mid-merge.

## 6. What's Left to the Builder

The following implementation details are intentionally left to the planning/implementation phase:
- Exact visual styling, icons, and layout polish of the `pywebview` HTML/CSS dashboard.
- Exact keyword regex tuning beyond the rules specified in Section 5.3 (verified with unit tests against all three saved real WBLE HTML fixtures in the workspace).
- Exact `pypdf` indirect-object cloning mechanics for `/Popup` and `/AP` streams (verified with real Edge-annotated PDF test fixtures).
- Optional convenience launcher (`WBLE Organizer.bat` or `pyinstaller` exe) once core functionality passes end-to-end verification.
- First-time onboarding wizard layout for connecting the GitHub remote and choosing the local library folder path.
