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

from wble_organizer.api import LocalConfig, OrganizerApi, _default_subprocess_opener
from wble_organizer.classifier import MAX_COURSE_FOLDER_LEN
from wble_organizer.manifest import load_courses, load_manifest, save_manifest
from wble_organizer.models import FileLockedError
from wble_organizer.wble_extractor import WBLE_HOST
from wble_organizer.wble_login import WBLE_HOME_URL


@pytest.fixture(autouse=True)
def _isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_cfg = tmp_path / ".gitconfig_isolated"
    empty_cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_cfg))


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
    assert "Content-Security-Policy" in index_html
    assert "script-src 'self'" in index_html
    assert "innerHTML" not in app_js
    assert '"dragover"' in app_js and '"drop"' in app_js and "preventDefault()" in app_js
    assert len(styles_css) > 100


def test_api_restore_then_sync_now_concurrency_lock_and_per_course_manifest_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    remote = _init_bare_remote(tmp_path / "remote.git")
    lib = tmp_path / "Lib"
    pdf_bytes = _build_pdf_bytes(["Slide"])

    home_html = (
        "<html><body>"
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=k1">Logout</a>'
        '<div class="block_course_list">'
        '<a href="https://ewble-sl.utar.edu.my/course/view.php?id=16240">UECM1723 Math</a>'
        '<a href="https://ewble-sl.utar.edu.my/course/view.php?id=16241">UEME4253 Project</a>'
        "</div></body></html>"
    )
    course1_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=k1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-101"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=101"><span>Lecture 1</span></a></li>'
        '</ul></td></tr></table>'
    )
    course2_html = (
        '<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=k1">Out</a>'
        '<table><tr id="section-1"><td><ul>'
        '<li class="activity resource" id="module-201"><a href="https://ewble-sl.utar.edu.my/mod/resource/view.php?id=201"><span>Lecture 2</span></a></li>'
        '</ul></td></tr></table>'
    )

    c2_entered = threading.Event()
    c2_release = threading.Event()
    manifest_after_c1: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == WBLE_HOME_URL or u == f"https://{WBLE_HOST}/":
            return httpx.Response(200, text=home_html, headers={"content-type": "text/html"})
        if "course/view.php?id=16240" in u:
            return httpx.Response(200, text=course1_html, headers={"content-type": "text/html"})
        if "course/view.php?id=16241" in u:
            # Course 1's manifest must already be persisted on disk before Course 2 finishes!
            manifest_after_c1.update({k: v.relative_path for k, v in load_manifest(lib).items()})
            c2_entered.set()
            assert c2_release.wait(timeout=5.0)
            return httpx.Response(200, text=course2_html, headers={"content-type": "text/html"})
        return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = OrganizerApi(settings_path=tmp_path / "settings.json", wble_client=client)
    try:
        api.configure_library(str(lib), "Laptop", str(remote))

        # Run initial extraction (release gate right away)
        c2_release.set()
        res1 = api.start_wble_sync()
        assert res1["downloaded"] == 2
        assert "101::" in manifest_after_c1

        # 1. restore_ignored_item -> sync_now() -> start_wble_sync() re-downloads cleanly
        rel_101 = load_manifest(lib)["101::"].relative_path
        api.delete_file(rel_101)
        assert load_manifest(lib)["101::"].deleted is True
        api.restore_ignored_item("101::")
        assert load_manifest(lib)["101::"].deleted is False

        sync_res = api.sync_now()
        assert sync_res["conflicts"] == []
        assert load_manifest(lib)["101::"].deleted is False  # NOT re-tombstoned!

        res2 = api.start_wble_sync()
        assert res2["downloaded"] == 1
        assert (lib / rel_101).is_file()

        # 2. Concurrency lock & list_files non-clobbering during active extraction
        manifest_after_c1.clear()
        c2_entered.clear()
        c2_release.clear()

        save_calls: list[int] = []
        import wble_organizer.api as api_mod

        orig_save = api_mod.save_manifest

        def tracked_save(root_arg, entries_arg):
            save_calls.append(len(entries_arg))
            return orig_save(root_arg, entries_arg)

        monkeypatch.setattr(api_mod, "save_manifest", tracked_save)

        result_holder: dict[str, object] = {}

        def _worker():
            result_holder["res"] = api.start_wble_sync()

        t = threading.Thread(target=_worker)
        t.start()
        assert c2_entered.wait(timeout=5.0)
        try:
            for mut_fn in (
                lambda: api.move_file(rel_101, "Tutorial"),
                lambda: api.delete_file(rel_101),
                lambda: api.sync_now(),
                lambda: api.set_course_enabled("16240", False),
                lambda: api.rename_course_folder("16240", "Other"),
                lambda: api.restore_ignored_item("101::"),
            ):
                with pytest.raises(RuntimeError, match="running"):
                    mut_fn()

            # list_files works while extracting without calling save_manifest
            saves_before_list = len(save_calls)
            listed = api.list_files()
            assert len(listed["files"]) >= 1
            assert len(save_calls) == saves_before_list
        finally:
            c2_release.set()
            t.join(timeout=5.0)
        assert result_holder["res"]["ok"] is True
    finally:
        client.close()


def test_api_case_only_rename_folder_allocation_and_security_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = _init_bare_remote(tmp_path / "remote.git")
    lib = tmp_path / "Lib"
    pdf_bytes = _build_pdf_bytes(["Note"])
    client = _build_mock_wble_client(pdf_bytes)

    api = OrganizerApi(settings_path=tmp_path / "settings.json", wble_client=client)
    try:
        api.configure_library(str(lib), "Laptop", str(remote))
        api.start_wble_sync()

        # 1. _allocate_course_folder truncates long base cleanly before appending (course_id)
        long_title = "UECM9999 " + ("A" * 100)
        used = {api._allocate_course_folder(long_title, "111", set()).lower()}
        second = api._allocate_course_folder(long_title, "222", used)
        assert len(second) <= MAX_COURSE_FOLDER_LEN
        assert second.endswith(" (222)")

        # 2. Rename to clean name, commit to git, then case-only rename updates NTFS + Git + manifest
        api.rename_course_folder("16240", "UECM1723 Math")
        assert api.sync_now()["pushed"] is True

        courses_after_case = api.rename_course_folder("16240", "uecm1723 math")
        folder_map = {c["course_id"]: c["folder_name"] for c in courses_after_case}
        assert folder_map["16240"] == "uecm1723 math"
        assert [p.name for p in lib.iterdir() if p.name.lower() == "uecm1723 math"] == ["uecm1723 math"]
        assert load_manifest(lib)["101::"].relative_path.startswith("uecm1723 math/")
        assert any(c.folder_name == "uecm1723 math" for c in load_courses(lib))

        ls_proc = subprocess.run(
            ["git", "ls-files", "--", "uecm1723 math"],
            cwd=lib,
            capture_output=True,
            text=True,
            check=True,
        )
        assert any(line.startswith("uecm1723 math/") for line in ls_proc.stdout.splitlines())

        # 3. Study path guards on open_in_edge, open_folder, delete_file, rename_course_folder, and symlinks
        for bad_path in (".git/config", ".GIT/HEAD", ".wble-organizer/manifest.json", ".gitignore", "C:rel.pdf"):
            with pytest.raises(ValueError):
                api.open_in_edge(bad_path)
            with pytest.raises(ValueError):
                api.open_folder(bad_path)
            with pytest.raises(ValueError):
                api.delete_file(bad_path)
        with pytest.raises(ValueError):
            api.rename_course_folder("16240", ".gitignore")

        # Symlink check on delete_file before resolving
        import wble_organizer.api as api_mod

        target_file = load_manifest(lib)["101::"].relative_path
        with monkeypatch.context() as mp:
            mp.setattr(api_mod, "is_symlink_or_junction", lambda p: Path(p).name == Path(target_file).name)
            with pytest.raises(ValueError, match="symlink"):
                api.delete_file(target_file)
            assert (lib / target_file).is_file()

        # 4. _default_subprocess_opener blocks unsafe extensions when Edge missing and uses -- + URI when found
        with monkeypatch.context() as mp:
            mp.setattr(api_mod, "_find_edge_executable", lambda: None)
            started: list[str] = []
            mp.setattr(api_mod.os, "startfile", lambda path: started.append(path), raising=False)
            with pytest.raises(RuntimeError, match="Microsoft Edge not found"):
                _default_subprocess_opener(["msedge", str(lib / "evil.exe")])
            _default_subprocess_opener(["msedge", str(lib / target_file)])
            assert len(started) == 1

            popen_calls: list[list[str]] = []
            mp.setattr(api_mod, "_find_edge_executable", lambda: r"C:\Edge\msedge.exe")
            mp.setattr(api_mod.subprocess, "Popen", lambda cmd, **_kw: popen_calls.append(cmd))
            _default_subprocess_opener(["msedge", str(lib / target_file)])
            assert popen_calls[0][0] == r"C:\Edge\msedge.exe"
            assert popen_calls[0][1] == "--"
            assert popen_calls[0][2].startswith("file:///")

        # 5. _compute_sync_status validates cfg.branch
        cfg_path = lib / ".wble-organizer" / "local" / "config.json"
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_data["branch"] = "+bad@{0}"
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        with pytest.raises(ValueError):
            api.get_state()
    finally:
        client.close()


def test_api_search_and_download_past_year_papers_end_to_end(tmp_path: Path) -> None:
    from wble_organizer.models import PAST_YEAR_CATEGORY, Course
    from wble_organizer.manifest import save_courses
    from wble_organizer.past_paper import PAST_PAPER_SEARCH_URL, PORTAL_HOST

    lib = tmp_path / "Library"
    settings = tmp_path / "settings.json"
    logout_bar = '<span onClick="logout(\'https://portal.utar.edu.my/intranetLogout.jsp\')">Out</span>'

    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "index.jsp" in u:
            return httpx.Response(200, text=f"<html><body>{logout_bar}</body></html>")
        if u == PAST_PAPER_SEARCH_URL:
            body = req.content.decode("utf-8")
            if "UECM1723" in body:
                html = (
                    f"<html><body>{logout_bar}<table class='tblblue'>"
                    "<tr><td><a href='#' onclick=\"mypopup('downloadFile.jsp?text=2001.pdf&fname=UECM1723_DECEMBER2025','yes')\">"
                    "UECM1723-MATH TECH DECEMBER 2025 EXAM - FULL TIME BACHELOR PAPER (310KB)</a></td></tr>"
                    "</table></body></html>"
                )
            else:
                html = (
                    f"<html><body>{logout_bar}<table class='tblblue'>"
                    "<tr><td><a href='#' onclick=\"mypopup('downloadFile.jsp?text=3001.pdf&fname=UBAF1163_APRIL2017','yes')\">"
                    "UBAF1163-ACCOUNTING APRIL 2017 EXAM - FULL TIME (100KB)</a></td></tr>"
                    "<tr><td><a href='#' onclick=\"mypopup('downloadFile.jsp?text=3002.pdf&fname=UBAF1163_APRIL2017','yes')\">"
                    "UBAF1163-ACCOUNTING APRIL 2017 EXAM - PART TIME (100KB)</a></td></tr>"
                    "</table></body></html>"
                )
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        if "downloadFile.jsp" in u:
            return httpx.Response(200, content=b"%PDF-1.4 exam", headers={"content-type": "application/pdf"})
        raise AssertionError(f"Unexpected portal request: {req.method} {u}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as portal_client:
        api = OrganizerApi(
            settings_path=settings,
            portal_client=portal_client,
            portal_login_provider=lambda cb: False,
        )
        api.configure_library(str(lib), "Laptop", "")
        save_courses(lib, [Course("16240", "UECM1723 / UECM1733 Math Tech", "UECM1723 Math", True)])

        state = api.get_state()
        assert "UECM1723" in state["suggested_course_codes"]
        assert "UECM1733" in state["suggested_course_codes"]
        assert PAST_YEAR_CATEGORY in state["categories"]
        assert state["sync_status"]["portal_session_active"] is True

        search_res = api.search_past_papers("uecm1723")
        assert search_res["ok"] is True
        assert search_res["target_folder"] == f"UECM1723 Math/{PAST_YEAR_CATEGORY}"
        assert len(search_res["papers"]) == 1
        assert search_res["papers"][0]["already_downloaded"] is False

        dl_res = api.download_past_papers("UECM1723")
        assert dl_res["ok"] is True
        assert dl_res["downloaded"] == 1
        saved_pdf = lib / "UECM1723 Math" / PAST_YEAR_CATEGORY / "UECM1723_DECEMBER2025_FULL_TIME.pdf"
        assert saved_pdf.read_bytes() == b"%PDF-1.4 exam"

        # Non-enrolled course creates its own top-level folder and disambiguates FULL TIME vs PART TIME
        dl_other = api.download_past_papers("UBAF1163")
        assert dl_other["downloaded"] == 2
        assert any("FULL_TIME.pdf" in p for p in dl_other["new_files"])
        assert any("PART_TIME.pdf" in p for p in dl_other["new_files"])

        files_view = api.list_files(category=PAST_YEAR_CATEGORY)
        assert len(files_view["files"]) == 3

        # Delete & ignore stays marked ignored in subsequent search
        api.delete_file(saved_pdf.relative_to(lib).as_posix())
        after_del = api.search_past_papers("UECM1723")
        assert after_del["papers"][0]["ignored"] is True

    # Cancelled portal login returns cancelled=True cleanly
    cancel_api = OrganizerApi(settings_path=tmp_path / "c.json", portal_login_provider=lambda _cb: False)
    cancel_api.configure_library(str(tmp_path / "CLib"), "Laptop", "")
    assert cancel_api.search_past_papers("UECM1723")["cancelled"] is True
    assert cancel_api.download_past_papers("UECM1723")["cancelled"] is True
    assert PORTAL_HOST == "portal.utar.edu.my"


def test_api_study_hub_power_tools_end_to_end(tmp_path: Path) -> None:
    import io
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, StreamObject, TextStringObject
    from wble_organizer.manifest import save_courses
    from wble_organizer.models import Course
    from wble_organizer.portal_timetable import AUTH_SLIP_URL, CLASS_TIMETABLE_URL, EXAM_TIMETABLE_URL
    from wble_organizer.study_tools import save_course_intel

    def _pdf(text: str, note: str = "") -> bytes:
        writer = PdfWriter()
        page = writer.add_blank_page(width=612, height=792)
        font_ref = writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }))
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        })
        stream = StreamObject()
        stream._data = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
        page[NameObject("/Contents")] = writer._add_object(stream)
        if note:
            annot = DictionaryObject({
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Text"),
                NameObject("/Rect"): ArrayObject([FloatObject(70), FloatObject(700), FloatObject(120), FloatObject(740)]),
                NameObject("/Contents"): TextStringObject(note),
                NameObject("/P"): page.indirect_reference,
            })
            page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()

    lib = tmp_path / "Lib"
    lec = lib / "UECM1723 Math" / "Lecture"
    lec.mkdir(parents=True)
    (lec / "Topic 1.pdf").write_bytes(_pdf("Fourier series orthogonal basis", note="Focus on even odd"))
    (lec / "Topic 1 (WBLE Updated 2026-12-01).pdf").write_bytes(_pdf("Fourier series orthogonal basis"))

    opened_cmds: list[list[str]] = []

    def portal_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == CLASS_TIMETABLE_URL:
            return httpx.Response(200, text="<html><body><table><tr><th>Day</th><th>Time</th><th>Course</th><th>Venue</th></tr><tr><td>Mon</td><td>08:00 AM - 10:00 AM</td><td>UECM1723</td><td>KB213</td></tr></table></body></html>")
        if u == EXAM_TIMETABLE_URL:
            return httpx.Response(200, text="<html><body><table><tr><th>Date</th><th>Time</th><th>Unit</th><th>Venue</th></tr><tr><td>18/01/2027</td><td>09:00 AM - 11:00 AM</td><td>UECM1723</td><td>KB HALL</td></tr></table></body></html>")
        if u == AUTH_SLIP_URL:
            return httpx.Response(200, text='<a href="getStatement.jsp?fkey=AAA&amp;fkey2=BBB&amp;fkey3=CCC">Slip</a>')
        if "getStatement.jsp" in u:
            return httpx.Response(200, content=b"%PDF-1.4 auth slip", headers={"content-type": "application/pdf"})
        return httpx.Response(200, text="<html><body><span onClick=\"logout('https://portal.utar.edu.my/intranetLogout.jsp')\">Out</span></body></html>")

    with httpx.Client(transport=httpx.MockTransport(portal_handler)) as portal_client:
        api = OrganizerApi(
            settings_path=tmp_path / "settings.json",
            opener=opened_cmds.append,
            portal_client=portal_client,
        )
        api.configure_library(str(lib), "Laptop", "")
        save_courses(lib, [Course("16240", "UECM1723 / UECM1733 Math", "UECM1723 Math", True)])
        save_course_intel(lib, {
            "16240": {
                "course_id": "16240",
                "course_folder": "UECM1723 Math",
                "raw_title": "UECM1723 Math",
                "updated_at": "2026-12-01T00:00:00Z",
                "teams_codes": ["5d50o7r"],
                "notices": [{"kind": "test", "title": "Test 1", "date_iso": "2026-11-23", "start_time": "18:30", "end_time": "19:45", "venue": "KB206", "summary": "Test notice"}],
            }
        })

        # Cohort filter API
        updated_courses = api.set_course_preferred_code("16240", "uecm1723")
        assert updated_courses[0]["preferred_code"] == "UECM1723"

        # Pair detection & highlight migration
        pairs = api.find_updated_pdf_pairs()
        assert len(pairs) == 1
        mig = api.migrate_highlights(pairs[0]["source_path"], pairs[0]["target_path"], dry_run=False)
        assert mig["ok"] is True
        assert mig["copied_count"] == 1

        # Search inside PDFs & open page in Edge
        search_res = api.search_library_content("even odd", notes_only=True)
        assert len(search_res["results"]) >= 1
        api.open_in_edge(search_res["results"][0]["relative_path"], page=1)
        assert opened_cmds[-1][0] == "msedge"
        assert "#page=1" in opened_cmds[-1][1]

        # Revision summary export
        rev = api.export_revision_summary("UECM1723 Math", "md", open_after=False)
        assert rev["ok"] is True
        assert rev["annotation_count"] >= 1

        # Deadlines ICS export
        dl_ics = api.export_deadlines_ics()
        assert dl_ics["ok"] is True
        assert Path(dl_ics["path"]).is_file()

        # UTAR timetable pull & ICS export
        tt_res = api.fetch_utar_timetable()
        assert tt_res["ok"] is True
        assert len(tt_res["timetable"]["classes"]) == 1
        assert len(tt_res["timetable"]["exams"]) == 1
        tt_ics = api.export_timetable_ics("all")
        assert tt_ics["ok"] is True
        assert tt_ics["event_count"] == 2

        # Exam Authorization Slip download & open in Edge
        slip_res = api.download_exam_auth_slip(open_after=True)
        assert slip_res["ok"] is True
        assert slip_res["relative_path"] == "UTAR Exams/Exam Authorization Slip.pdf"
        assert (lib / slip_res["relative_path"]).read_bytes() == b"%PDF-1.4 auth slip"
        assert opened_cmds[-1][0] == "msedge"

        # Study hub snapshot
        hub = api.get_study_hub()
        assert "16240" in hub["course_intel"]
        assert len(hub["timetable"]["classes"]) == 1
        assert len(hub["updated_pairs"]) == 1


def test_api_connect_utar_accounts_and_dpapi_session_reuse(tmp_path: Path) -> None:
    settings = tmp_path / "app" / "settings.json"
    lib = tmp_path / "Lib"
    wble_alive = True
    portal_alive = True

    def make_wble(cookies: dict[str, str], _ua: str) -> httpx.Client:
        def h(_req: httpx.Request) -> httpx.Response:
            if wble_alive and cookies.get("MoodleSession") == "live-wble":
                return httpx.Response(200, text='<a href="https://ewble-sl.utar.edu.my/login/logout.php">Out</a>')
            return httpx.Response(200, text='<form id="login"></form>')
        return httpx.Client(transport=httpx.MockTransport(h))

    def make_portal(cookies: dict[str, str], _ua: str) -> httpx.Client:
        def h(_req: httpx.Request) -> httpx.Response:
            if portal_alive and cookies.get("JSESSIONID") == "live-portal":
                return httpx.Response(200, text='<span onClick="logout(\'https://portal.utar.edu.my/intranetLogout.jsp\')">Out</span>')
            return httpx.Response(200, text='<input type="password">')
        return httpx.Client(transport=httpx.MockTransport(h))

    calls: list[tuple[bool, bool]] = []

    def fake_combined(need_wble: bool, need_portal: bool, on_w, on_p) -> dict[str, bool]:
        calls.append((need_wble, need_portal))
        if need_wble:
            on_w({"MoodleSession": "live-wble"}, "UA/1")
        if need_portal:
            on_p({"JSESSIONID": "live-portal"}, "UA/1")
        return {"wble": True, "portal": True}

    api1 = OrganizerApi(
        settings_path=settings,
        client_factory=make_wble,
        portal_client_factory=make_portal,
        combined_login_provider=fake_combined,
    )
    api1.configure_library(str(lib), "Laptop", "")
    r1 = api1.connect_utar_accounts()
    assert r1["ok"] is True
    assert r1["wble_connected"] is True
    assert r1["portal_connected"] is True
    assert calls == [(True, True)]

    # Simulate app relaunch with a brand new OrganizerApi pointing at the same settings/cache
    api2 = OrganizerApi(
        settings_path=settings,
        client_factory=make_wble,
        portal_client_factory=make_portal,
        combined_login_provider=lambda *_a: (_ for _ in ()).throw(AssertionError("Should not prompt when cache is alive")),
    )
    restored = api2.restore_cached_sessions()
    assert restored == {"wble_connected": True, "portal_connected": True}
    already = api2.connect_utar_accounts()
    assert already["already_connected"] is True

    # Expire only Portal session -> restore keeps WBLE alive and clears expired Portal cache
    portal_alive = False
    api3 = OrganizerApi(
        settings_path=settings,
        client_factory=make_wble,
        portal_client_factory=make_portal,
        combined_login_provider=fake_combined,
    )
    restored3 = api3.restore_cached_sessions()
    assert restored3 == {"wble_connected": True, "portal_connected": False}
    portal_alive = True
    r3 = api3.connect_utar_accounts()
    assert r3["ok"] is True
    assert calls[-1] == (False, True)



