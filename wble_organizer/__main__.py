"""Desktop application entry point launching the single-loop Edge WebView2 dashboard."""

from __future__ import annotations

from pathlib import Path
import sys

import webview

from wble_organizer.api import OrganizerApi, default_webview_profile_dir


def _resolve_ui_index() -> Path:
    """Locate index.html both in editable/source installs and PyInstaller onefile bundles."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "wble_organizer" / "ui" / "index.html"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parent / "ui" / "index.html"


def main() -> int:
    """Launch the WBLE Organizer desktop dashboard on a single pywebview event loop."""
    ui_index = _resolve_ui_index()
    if not ui_index.is_file():
        raise FileNotFoundError(f"Dashboard UI entry file is missing: {ui_index}")

    profile_dir = default_webview_profile_dir()
    profile_dir.mkdir(parents=True, exist_ok=True)

    api = OrganizerApi(webview_profile_dir=profile_dir)
    window = webview.create_window(
        "WBLE Organizer",
        url=ui_index.resolve().as_uri(),
        js_api=api,
        width=1200,
        height=800,
        min_size=(920, 620),
        background_color="#F8FAFC",
        text_select=True,
    )
    if window is None:
        raise RuntimeError("Failed to create main WBLE Organizer window.")

    api._attach_window(window)
    webview.start(
        gui="edgechromium",
        http_server=False,
        private_mode=False,
        storage_path=str(profile_dir),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
