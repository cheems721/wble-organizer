"""End-to-end tests for OrganizerApi js_api bridge without GUI."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Highlight
from pypdf.generic import ArrayObject, DecodedStreamObject, FloatObject, NameObject, TextStringObject

from wble_organizer.api import LocalConfig, OrganizerApi
from wble_organizer.manifest import load_manifest
from wble_organizer.models import FileLockedError
from wble_organizer.wble_extractor import WBLE_HOST
from wble_organizer.wble_login import WBLE_HOME_URL


def _init_bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def _build_pdf_bytes(
    page_texts: list[str],
    highlights: list[tuple[int, tuple[float, float, float, float], str, str | None]] | None = None,
) -> bytes:
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=612, height=792)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("utf-8"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    for page_idx, rect, contents, nm in highlights or []:
        _add_highlight(writer, page_idx, rect, contents, nm)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _add_highlight(
    writer: PdfWriter,
    page_idx: int,
    rect: tuple[float, float, float, float],
    contents: str,
    nm: str | None = None,
) -> None:
    x1, y1, x2, y2 = rect
    quads = ArrayObject(
        [
            FloatObject(x1),
            FloatObject(y2),
            FloatObject(x2),
            FloatObject(y2),
            FloatObject(x1),
            FloatObject(y1),
            FloatObject(x2),
            FloatObject(y1),
        ]
    )
    hl = Highlight(rect=rect, quad_points=quads)
    hl[NameObject("/Contents")] = TextStringObject(contents)
    if nm is not None:
        hl[NameObject("/NM")] = TextStringObject(nm)
    writer.add_annotation(page_idx, hl)


def _append_highlight(
    pdf_bytes: bytes,
    page_idx: int,
    rect: tuple[float, float, float, float],
    contents: str,
    nm: str | None = None,
) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes)))
    _add_highlight(writer, page_idx, rect, contents, nm)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _edit_highlight(pdf_bytes: bytes, page_idx: int, annot_idx: int, new_contents: str) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes)))
    annot = writer.pages[page_idx]["/Annots"][annot_idx].get_object()
    annot[NameObject("/Contents")] = TextStringObject(new_contents)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _annot_contents(pdf_path: Path, page_idx: int) -> list[str]:
    reader = PdfReader(pdf_path)
    annots = reader.pages[page_idx].get("/Annots") or []
    return [str(a.get_object().get("/Contents", "")) for a in annots]


def _build_mock_wble_client(shared_pdf_bytes: bytes) -> httpx.Client:
    home_html = (
        "<html><body>"
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=k1">Logout</a>'
        '<div class="block_course_list">'
        '<a href="https://ewble-sl.utar.edu.my/course/view.php?id=16240">'
        "UECM1723 / UECM1733 Mathematical Techniques for Engineering"
        "</a>"
        '<a href="https://ewble-sl.utar.edu.my/course/view.php?id=99999">'
        "LIBRARY USER EDUCATION PROGRAMME"
        "</a>"
        "</div>"
        "</body></html>"
    )
    math_course_html = (
        "<html><body>"
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=k1">Logout</a>'
        "<table>"
        '<tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-101">'
        '<a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=101">'
        '<img class="activityicon" src="pdf.gif"><span>Topic 1 Lecture Notes<span class="accesshide"> PDF document</span></span>'
        "</a></li>"
        '<li class="activity resource" id="module-103">'
        '<a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=103">'
        '<img class="activityicon" src="image.gif"><span>Haze<span class="accesshide"> file</span></span>'
        "</a></li>"
        "</ul></td></tr>"
        '<tr id="section-2"><td><ul>'
        '<li class="activity resource" id="module-102">'
        '<a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=102">'
        '<img class="activityicon" src="pdf.gif"><span>Question<span class="accesshide"> PDF document</span></span>'
        "</a></li>"
        "</ul></td></tr>"
        "</table>"
        "</body></html>"
    )
    non_academic_html = (
        "<html><body>"
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=k1">Logout</a>'
        '<table><tr id="section-0"><td><ul>'
        '<li class="activity resource" id="module-901">'
        '<a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=901">'
        '<img class="activityicon" src="pdf.gif"><span>Library Guide<span class="accesshide"> PDF document</span></span>'
        "</a></li>"
        "</ul></td></tr></table>"
        "</body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == WBLE_HOME_URL or url == f"https://{WBLE_HOST}/":
            return httpx.Response(200, text=home_html, headers={"content-type": "text/html"})
        if "course/view.php?id=16240" in url:
            return httpx.Response(200, text=math_course_html, headers={"content-type": "text/html"})
        if "course/view.php?id=99999" in url:
            return httpx.Response(200, text=non_academic_html, headers={"content-type": "text/html"})
        if "mod/resource/view.php?id=101" in url:
            return httpx.Response(
                200,
                content=shared_pdf_bytes,
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="Topic 1 Lecture Notes.pdf"',
                },
            )
        if "mod/resource/view.php?id=102" in url:
            return httpx.Response(
                200,
                content=b"%PDF-1.4 question sheet",
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="Question.pdf"',
                },
            )
        if "mod/resource/view.php?id=103" in url:
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\nhaze",
                headers={
                    "content-type": "image/png",
                    "content-disposition": 'attachment; filename="Haze.png"',
                },
            )
        if "mod/resource/view.php?id=901" in url:
            return httpx.Response(
                200,
                content=b"%PDF-1.4 library guide",
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="Library Guide.pdf"',
                },
            )
        return httpx.Response(404, text="Not found")

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_end_to_end_extract_move_sticky_delete_and_restore(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    library_root = tmp_path / "StudyLibrary"
    settings_path = tmp_path / "appdata" / "settings.json"
    opened_cmds: list[list[str]] = []

    pdf_bytes = _build_pdf_bytes(["Topic 1 Slide"])
    client = _build_mock_wble_client(pdf_bytes)

    api = OrganizerApi(
        settings_path=settings_path,
        wble_client=client,
        opener=opened_cmds.append,
    )

    try:
        # Unconfigured initial state
        initial = api.get_state()
        assert initial["configured"] is False
        assert initial["config"] is None
        assert initial["courses"] == []

        # Step 1: Configure library and extract courses
        cfg_state = api.configure_library(str(library_root), "Laptop", str(remote))
        assert cfg_state["configured"] is True
        assert cfg_state["config"]["device_name"] == "Laptop"

        local_cfg = LocalConfig.from_dict(
            json.loads((library_root / ".wble-organizer" / "local" / "config.json").read_text(encoding="utf-8"))
        )
        assert local_cfg.library_root == str(library_root.resolve())
        assert local_cfg.device_name == "Laptop"
        assert local_cfg.remote_url == str(remote)
        assert json.loads(settings_path.read_text(encoding="utf-8"))["library_root"] == str(library_root.resolve())

        extract_res = api.start_wble_sync()
        assert extract_res["ok"] is True
        assert extract_res["downloaded"] == 3  # 99999 non-academic course is disabled by default

        courses = {c["course_id"]: c for c in extract_res["courses"]}
        assert courses["16240"]["enabled"] is True
        assert courses["99999"]["enabled"] is False
        course_folder = courses["16240"]["folder_name"]

        assert (library_root / course_folder / "Lecture" / "Topic 1 Lecture Notes.pdf").is_file()
        assert (library_root / course_folder / "Others" / "Question.pdf").is_file()
        assert (library_root / course_folder / "Others" / "Haze.png").is_file()
        assert not (library_root / courses["99999"]["folder_name"]).exists()

        listed = api.list_files()
        by_name = {f["filename"]: f for f in listed["files"]}
        assert by_name["Topic 1 Lecture Notes.pdf"]["category"] == "Lecture"
        assert by_name["Topic 1 Lecture Notes.pdf"]["confidence"] == "high"
        assert by_name["Question.pdf"]["category"] == "Others"
        assert by_name["Question.pdf"]["confidence"] == "low"
        assert listed["ignored_items"] == []

        # Open in Edge & Open Folder launch safely via opener
        api.open_in_edge(by_name["Topic 1 Lecture Notes.pdf"]["relative_path"])
        api.open_folder(by_name["Topic 1 Lecture Notes.pdf"]["relative_path"])
        assert len(opened_cmds) == 2
        assert opened_cmds[0][0] == "msedge"
        assert opened_cmds[0][1].endswith("Topic 1 Lecture Notes.pdf")
        assert opened_cmds[1][0] == "explorer"
        assert opened_cmds[1][1].startswith("/select,")

        # Step 2: Move low-confidence Question.pdf to Tutorial, re-extract -> stays in Tutorial
        move_res = api.move_file(by_name["Question.pdf"]["relative_path"], "Tutorial")
        assert move_res["ok"] is True
        assert move_res["new_path"] == f"{course_folder}/Tutorial/Question.pdf"
        assert (library_root / course_folder / "Tutorial" / "Question.pdf").is_file()
        assert not (library_root / course_folder / "Others" / "Question.pdf").exists()

        extract_res_2 = api.start_wble_sync()
        assert extract_res_2["downloaded"] == 0
        assert (library_root / course_folder / "Tutorial" / "Question.pdf").is_file()
        assert not (library_root / course_folder / "Others" / "Question.pdf").exists()
        assert load_manifest(library_root)["102::"].user_moved is True

        # Step 3: Delete Haze.png -> re-extract -> stays deleted & appears in ignored_items -> restore
        del_res = api.delete_file(f"{course_folder}/Others/Haze.png")
        assert del_res["ok"] is True
        assert del_res["manifest_key"] == "103::"
        assert not (library_root / course_folder / "Others" / "Haze.png").exists()

        extract_res_3 = api.start_wble_sync()
        assert extract_res_3["downloaded"] == 0
        assert not (library_root / course_folder / "Others" / "Haze.png").exists()

        listed_after_del = api.list_files()
        assert [item["manifest_key"] for item in listed_after_del["ignored_items"]] == ["103::"]

        restore_res = api.restore_ignored_item("103::")
        assert restore_res["ok"] is True
        assert load_manifest(library_root)["103::"].deleted is False

        extract_res_4 = api.start_wble_sync()
        assert extract_res_4["downloaded"] == 1
        assert (library_root / course_folder / "Others" / "Haze.png").is_file()

        # Course rename updates folder on disk and manifest paths
        renamed = api.rename_course_folder("16240", "UECM1723 Math")
        renamed_map = {c["course_id"]: c for c in renamed}
        assert renamed_map["16240"]["folder_name"] == "UECM1723 Math"
        assert (library_root / "UECM1723 Math" / "Tutorial" / "Question.pdf").is_file()
        assert load_manifest(library_root)["102::"].relative_path == "UECM1723 Math/Tutorial/Question.pdf"

        # Enable non-academic course and extract its file
        toggled = api.set_course_enabled("99999", True)
        assert {c["course_id"]: c for c in toggled}["99999"]["enabled"] is True
        extract_res_5 = api.start_wble_sync()
        assert extract_res_5["downloaded"] == 1
    finally:
        client.close()


def test_two_device_sync_auto_merge_conflict_resolution_and_history(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    laptop_root = tmp_path / "LaptopLib"
    pc_root = tmp_path / "HomePCLib"
    laptop_opened: list[list[str]] = []
    pc_opened: list[list[str]] = []

    laptop_api = OrganizerApi(
        settings_path=tmp_path / "laptop_settings.json",
        opener=laptop_opened.append,
    )
    pc_api = OrganizerApi(
        settings_path=tmp_path / "pc_settings.json",
        opener=pc_opened.append,
    )

    laptop_api.configure_library(str(laptop_root), "Laptop", str(remote))
    pc_api.configure_library(str(pc_root), "Home PC", str(remote))

    rel = "UECM1723 Math/Lecture/Slides.pdf"
    base_pdf = _build_pdf_bytes(
        ["Page 1", "Page 2"],
        highlights=[(0, (70, 700, 200, 720), "Initial highlight", "hl-base")],
    )
    (laptop_root / rel).parent.mkdir(parents=True, exist_ok=True)
    (laptop_root / rel).write_bytes(base_pdf)

    sync_l1 = laptop_api.sync_now()
    assert sync_l1["committed"] is True
    assert sync_l1["pushed"] is True
    assert sync_l1["conflicts"] == []

    sync_p1 = pc_api.sync_now()
    assert sync_p1["conflicts"] == []
    assert (pc_root / rel).read_bytes() == base_pdf

    # Different-page annotations -> auto-merge cleanly
    (laptop_root / rel).write_bytes(
        _append_highlight(base_pdf, 0, (70, 620, 210, 640), "Laptop P1 note", nm="hl-lap-p1")
    )
    assert laptop_api.sync_now()["pushed"] is True

    (pc_root / rel).write_bytes(
        _append_highlight(base_pdf, 1, (80, 650, 220, 670), "PC P2 note", nm="hl-pc-p2")
    )
    sync_p2 = pc_api.sync_now()
    assert sync_p2["committed"] is True
    assert sync_p2["pushed"] is True
    assert sync_p2["conflicts"] == []
    assert sync_p2["auto_merged_pdfs"] == [rel]
    assert _annot_contents(pc_root / rel, 0) == ["Initial highlight", "Laptop P1 note"]
    assert _annot_contents(pc_root / rel, 1) == ["PC P2 note"]

    sync_l2 = laptop_api.sync_now()
    assert sync_l2["conflicts"] == []
    assert _annot_contents(laptop_root / rel, 0) == ["Initial highlight", "Laptop P1 note"]
    assert _annot_contents(laptop_root / rel, 1) == ["PC P2 note"]

    # Same highlight edited differently on both PCs -> conflict -> preview -> resolve -> complete_merge
    merged_base = (laptop_root / rel).read_bytes()
    (laptop_root / rel).write_bytes(_edit_highlight(merged_base, 0, 0, "Laptop edited initial"))
    assert laptop_api.sync_now()["pushed"] is True

    (pc_root / rel).write_bytes(_edit_highlight(merged_base, 0, 0, "PC edited initial"))
    sync_p3 = pc_api.sync_now()
    assert sync_p3["committed"] is True
    assert sync_p3["pushed"] is False
    assert len(sync_p3["conflicts"]) == 1

    conflict = sync_p3["conflicts"][0]
    assert conflict["path"] == rel
    assert conflict["kind"] == "pdf_annotation"
    cid = conflict["pdf_result"]["conflicts"][0]["conflict_id"]

    state_conflict = pc_api.get_state()
    assert state_conflict["active_conflicts_count"] == 1

    preview_res = pc_api.preview_merged_pdf(rel, {cid: "both"})
    assert preview_res["ok"] is True
    assert Path(preview_res["preview_path"]).is_file()
    assert pc_opened[-1][0] == "msedge"

    resolve_res = pc_api.resolve_conflict(rel, "merge", {cid: "remote"})
    assert resolve_res["ok"] is True
    assert resolve_res["remaining_count"] == 0
    assert pc_api.get_state()["sync_status"]["merge_in_progress"] is True

    complete_res = pc_api.complete_merge()
    assert complete_res["committed"] is True
    assert complete_res["pushed"] is True
    assert pc_api.get_state()["sync_status"]["merge_in_progress"] is False
    assert _annot_contents(pc_root / rel, 0) == ["Laptop edited initial", "Laptop P1 note"]

    # Laptop pulls resolved merge + check history preview & restore
    assert laptop_api.sync_now()["conflicts"] == []
    assert _annot_contents(laptop_root / rel, 0) == ["Laptop edited initial", "Laptop P1 note"]

    history = laptop_api.get_history()
    assert len(history) >= 3
    oldest_sha = history[-1]["sha"]
    hist_preview = laptop_api.preview_history_file(oldest_sha, rel)
    assert hist_preview["ok"] is True
    assert Path(hist_preview["preview_path"]).is_file()

    hist_restore = laptop_api.restore_history_file(oldest_sha, rel)
    assert hist_restore["ok"] is True
    assert _annot_contents(laptop_root / rel, 0) == ["Initial highlight"]


def test_api_security_path_traversal_locked_file_and_auth_login_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "Lib"
    settings_path = tmp_path / "settings.json"
    secret_outside = tmp_path / "outside.txt"
    secret_outside.write_text("do not touch", encoding="utf-8")

    # Test login_provider + client_factory flow on expired/missing client
    login_calls = 0

    def fake_login_provider(on_auth) -> bool:
        nonlocal login_calls
        login_calls += 1
        on_auth({"MoodleSession": "fresh-sess"}, "TestEdge/1.0")
        return True

    created_clients: list[httpx.Client] = []

    def fake_client_factory(cookies: dict[str, str], ua: str) -> httpx.Client:
        assert cookies == {"MoodleSession": "fresh-sess"}
        assert ua == "TestEdge/1.0"
        c = _build_mock_wble_client(_build_pdf_bytes(["Slide"]))
        created_clients.append(c)
        return c

    api = OrganizerApi(
        settings_path=settings_path,
        login_provider=fake_login_provider,
        client_factory=fake_client_factory,
    )
    api.configure_library(str(library_root), "Laptop", "")

    res = api.start_wble_sync()
    assert res["ok"] is True
    assert login_calls == 1
    assert len(created_clients) == 1

    # Second extract reuses live client without re-opening login window
    res2 = api.start_wble_sync()
    assert res2["ok"] is True
    assert login_calls == 1
    for c in created_clients:
        c.close()

    # Path traversal guards on every file-taking endpoint
    for fn in (
        lambda: api.move_file("../outside.txt", "Lecture"),
        lambda: api.delete_file("../outside.txt"),
        lambda: api.open_in_edge("../outside.txt"),
        lambda: api.open_folder("../outside.txt"),
        lambda: api.preview_history_file("HEAD", "../outside.txt"),
        lambda: api.restore_history_file("HEAD", "../outside.txt"),
        lambda: api.preview_merged_pdf("../outside.txt", {}),
        lambda: api.resolve_conflict("../outside.txt", "local"),
    ):
        with pytest.raises(ValueError):
            fn()

    assert secret_outside.read_text(encoding="utf-8") == "do not touch"

    # Locked file during sync_now returns structured locked_file payload instead of crashing
    def raise_locked(*args, **kwargs):
        raise FileLockedError(library_root / "UECM1723 Mathematical Techniques for Engineeri" / "Lecture" / "Topic 1 Lecture Notes.pdf")

    monkeypatch.setattr("wble_organizer.api.sync_library", raise_locked)
    locked_res = api.sync_now()
    assert locked_res["locked_file"] is not None
    assert "Topic 1 Lecture Notes.pdf" in locked_res["locked_file"]

    # Cancelled login returns ok=False, cancelled=True cleanly
    cancel_api = OrganizerApi(
        settings_path=tmp_path / "cancel_settings.json",
        login_provider=lambda _cb: False,
    )
    cancel_api.configure_library(str(tmp_path / "CancelLib"), "Laptop", "")
    cancel_res = cancel_api.start_wble_sync()
    assert cancel_res["ok"] is False
    assert cancel_res["cancelled"] is True


def test_main_entry_point_and_ui_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    import wble_organizer.__main__ as app_main

    profile_dir = tmp_path / "webview_profile"
    monkeypatch.setattr(app_main, "default_webview_profile_dir", lambda: profile_dir)

    create_calls: list[dict] = []
    start_calls: list[dict] = []
    fake_window = SimpleNamespace(title="WBLE Organizer")

    def fake_create_window(title: str, **kwargs):
        create_calls.append({"title": title, **kwargs})
        return fake_window

    def fake_start(**kwargs):
        start_calls.append(kwargs)

    monkeypatch.setattr(app_main.webview, "create_window", fake_create_window)
    monkeypatch.setattr(app_main.webview, "start", fake_start)

    rc = app_main.main()
    assert rc == 0
    assert profile_dir.is_dir()

    assert len(create_calls) == 1
    c_call = create_calls[0]
    assert c_call["url"].startswith("file://")
    assert isinstance(c_call["js_api"], OrganizerApi)
    # Every public attribute exposed to pywebview inject_pywebview must be a callable method
    public_attrs = [name for name in dir(c_call["js_api"]) if not name.startswith("_")]
    assert all(callable(getattr(c_call["js_api"], name)) for name in public_attrs)

    assert len(start_calls) == 1
    s_call = start_calls[0]
    assert s_call["gui"] == "edgechromium"
    assert s_call["http_server"] is False
    assert s_call["private_mode"] is False
    assert s_call["storage_path"] == str(profile_dir)

    # Verify static UI bundle exists, uses classic script over file://, and avoids innerHTML
    ui_dir = Path(app_main.__file__).resolve().parent / "ui"
    index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
    app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
    styles_css = (ui_dir / "styles.css").read_text(encoding="utf-8")
    assert 'type="module"' not in index_html
    assert 'href="styles.css"' in index_html
    assert 'src="app.js"' in index_html
    assert 'src="http' not in index_html and 'href="http' not in index_html
    assert "innerHTML" not in app_js
    assert len(styles_css) > 100

