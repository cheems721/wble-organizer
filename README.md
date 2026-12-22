# WBLE Organizer

A lightweight, local-first Windows desktop app for **UTAR Sungai Long WBLE** (`ewble-sl.utar.edu.my`).

Instead of manually clicking through every course each week to download slides and sort them into folders—or losing PDF highlights when your laptop and home PC get out of sync—WBLE Organizer pulls all new and updated files in one pass, sorts them automatically, syncs your whole study library via a private Git repo, and merges PDF annotations cleanly when both PCs edited the same file.

---

## Features

- **In-app UTAR login (no passwords stored):** Uses Windows' built-in Edge WebView2 so you sign in and complete UTAR's reCAPTCHA/2FA normally—no stored credentials, no browser extension to maintain. Click **Connect UTAR** in the top bar to sign into WBLE and Student Intranet sequentially in **one window**, and still-live session cookies are cached encrypted per Windows user via **DPAPI** (`%LOCALAPPDATA%\WBLE Organizer\session_cache.bin`, never inside your Git repo) so relaunching the app reuses active sessions automatically.
- **Incremental bulk extraction:** Tracks every Moodle resource by its `module-id`, handling both Week-1 material dumps and weekly dripped uploads without re-downloading unchanged files or overwriting PDFs you already annotated.
- **Automatic sorting + sticky manual overrides:** Sorts files straight into `Lecture`, `Tutorial`, `Practical`, `Assignment`, `Test`, and `Others`. Move any misclassified file in the app (or directly in File Explorer) and WBLE Organizer remembers its new home forever.
- **UTAR Past Year Paper downloader:** Enter any course code (with quick-pick chips for your enrolled WBLE subjects) and choose a level (`All Levels`, `Foundation Studies`, `Bachelor Degree`, `Master Degree`) to search and download exam PDFs straight into `<Course>/Past Year Papers/` after signing into `portal.utar.edu.my` with 2FA inside the app. Disambiguates `FULL TIME` / `PART TIME` duplicates automatically and respects sticky deletes.
- **Combined-course cohort filter:** On multi-code courses (e.g. `UECM1723 / UECM1733`), pin your preferred code right in **Courses & Extract** so files exclusively belonging to the other cohort are skipped automatically.
- **Copy highlights to `Updated` slides:** Under **Files & Organize → Copy Highlights**, copy your Edge highlights and sticky notes from an older PDF onto matching pages of an updated slide deck (matched by text similarity so shifted/inserted pages still line up), with dry-run preview and automatic backups.
- **Study Hub (`Alt+4`):**
  - **Search PDFs & Notes:** Incremental local SQLite FTS5 index across slide text, past year papers, and Edge sticky notes—click **Open Page in Edge** to jump straight to `#page=N`.
  - **Notices & MS Teams Codes:** Automatically extracts per-course MS Teams codes (click to copy), test dates, replacement classes, cancellations, and assignment deadlines from WBLE pages, with one-click `.ics` calendar export.
  - **UTAR Class & Final Exam Timetable:** Reuses your `portal.utar.edu.my` WebView2 session to fetch class and main exam timetables (`examTimetableView.jsp?status=M`, with fallback to `authSlip.jsp`), download your **Exam Authorization Slip** straight into `UTAR Exams/`, and export recurring `.ics` events.
  - **One-Click Revision Summary:** Compiles all Edge highlights and sticky notes in a course folder into a clean Markdown (`.md`) or printable, CSP-safe HTML (`.html`) exam revision sheet.
- **Sticky deletions & Ignored drawer:** Delete irrelevant notices or other-cohort files once and they stay skipped on future pulls—with one-click restore anytime under **Ignored WBLE Items**.
- **Full-folder Laptop ↔ Home PC sync:** Syncs both WBLE files and your own notes, drafts, unzipped slides, and custom subfolders through a private GitHub repo, with a 95 MB pre-commit guard and automatic `.gitignore` for Office/Windows temp files.
- **3-way PDF annotation merging:** When both your laptop and home PC highlighted or added notes to the same PDF in Edge, non-overlapping annotations merge automatically against the common base version, while overlapping edits open in a per-page comparison view with **Preview Merged PDF in Edge** and automatic pre-merge backups.
- **Version history & safe rollback:** Preview any past snapshot of a PDF in Edge or restore it cleanly as a new commit without losing later edits.
- **Light & Dark themes + keyboard shortcuts:** Switch between daytime light mode and late-night dark mode in one click.

---

## Quick Start (Windows 10 / 11)

### Prerequisites
- Windows 10/11 (Edge WebView2 is built in)
- Python 3.11+ (`python --version`)
- Git for Windows (`git --version`)

### Option 1: Download the ready-to-run `.exe` (easiest, no Python required)
Download the latest **`WBLE.Organizer.exe`** from **[GitHub Releases](https://github.com/cheems721/wble-organizer/releases/latest)** and double-click it to run (only Edge WebView2 and Git for Windows are needed for sync).

### Option 2: Double-click launcher (run from source)
Double-click **[`Launch WBLE Organizer.bat`](Launch%20WBLE%20Organizer.bat)**.
- On the first run, it automatically creates `.venv`, installs dependencies, and opens WBLE Organizer with no terminal window left open.
- You can right-click `Launch WBLE Organizer.bat` → **Create shortcut** and pin it to your Desktop.

### Option 3: Build a standalone `.exe`
If you prefer to build your own single portable `.exe` file:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1
```

This creates `dist\WBLE Organizer.exe`, which you can double-click or move anywhere on Windows.

### Option 4: Run from PowerShell

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\python -m wble_organizer
```

---

## Setting Up Laptop ↔ Home PC Sync

```mermaid
flowchart LR
    WBLE["UTAR WBLE<br/>(ewble-sl.utar.edu.my)"] -->|"Sign in + Pull"| Laptop["Laptop Study Folder<br/>(Open & highlight in Edge)"]
    Laptop <-->|"Sync Now (Git)"| GitHub["Private GitHub Repo<br/>(Your study backup)"]
    GitHub <-->|"Sync Now (Git)"| HomePC["Home PC Study Folder<br/>(Open & highlight in Edge)"]
```

1. Create a **private** GitHub repository for your semester's notes (for example: `utar-2026-sem3`).
2. In WBLE Organizer → **Settings**, pick your local study library folder (e.g., `C:\Users\You\Documents\UTAR Library`), name this PC (`Laptop`), paste your private repo URL, and click **Save & Initialize Library**.
3. Click **Sync from WBLE** to sign in, pick your active courses, and download everything into sorted folders.
4. Click **Sync Now** when online to push your organized library to GitHub.
5. On your **Home PC**, install WBLE Organizer, point it at a local folder with device name `Home PC` and the same private repo URL, and click **Sync Now**—all your courses, folders, highlights, and ignored items pull down automatically.

> **Tip:** One private repo per semester keeps sync fast and comfortably under GitHub's repository size recommendations.

---

## Folder Layout

```text
<Your Study Library>/
├── .wble-organizer/
│   ├── manifest.json          # Synced: WBLE resource tracking, moves, sticky deletes
│   ├── courses.json           # Synced: enabled courses, folder names & cohort filter
│   ├── course_intel.json      # Synced: extracted MS Teams codes, notices & deadlines
│   ├── timetable.json         # Synced: pulled UTAR class & final exam timetables
│   └── local/                 # Git-ignored: WebView2 profile, backups, search index, exports
├── UECM1723 Mathematical Techniques/
│   ├── Lecture/
│   ├── Tutorial/
│   ├── Practical/
│   ├── Assignment/
│   ├── Test/
│   ├── Past Year Papers/      # Downloaded from UTAR Student Intranet by course code
│   └── Others/
└── ...
```

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+K` | Jump to **Files & Organize** and focus file search |
| `Alt+1` – `Alt+6` | Switch between Courses, Files, Past Year Papers, Study Hub, Sync & History, and Conflicts |
| `Esc` | Close active dialog |

---

## Security & Privacy

- **Zero credential storage:** Your UTAR username and password are never read or saved by the app.
- **No open local ports:** The desktop UI talks to Python exclusively via `pywebview`'s in-process `js_api` bridge under a strict Content Security Policy.
- **Safe HTML & shortcut handling:** External WBLE links save as validated `http`/`https` `.url` shortcuts, inline Moodle HTML pages are stripped of scripts/active elements and given a restrictive CSP, and all file paths are locked strictly inside your study library folder.

---

## Development & Tests

Run the full automated test suite (117 tests covering WBLE parser, classifier, manifest reconciliation, extractor, cohort filter, UTAR past year paper downloader, Study Hub tools, 3-way PDF annotation merger, highlight migration, UTAR timetable parser, Git sync, WebView2 login/DPAPI session cache, and `OrganizerApi`):

```powershell
.venv\Scripts\pytest -v
```

To test live UTAR WBLE login and cookie extraction from the terminal:

```powershell
.venv\Scripts\python scripts/spike_wble_login.py
```

---

## License

This project is licensed under the [MIT License](LICENSE).
