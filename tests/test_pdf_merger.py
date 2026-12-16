"""Tests for 3-way PDF annotation diffing, merging, and backup safety."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import FreeText, Highlight, Popup, Text
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    StreamObject,
    TextStringObject,
)

from wble_organizer.models import FileLockedError, PdfMergeResult
from wble_organizer.pdf_merger import analyze_pdf_merge, apply_pdf_merge


def _build_pdf(
    page_texts: list[str],
    annotate_fn=None,
) -> bytes:
    """Create a real multi-page in-memory PDF with optional annotations."""
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=612, height=792)
        if text:
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("utf-8"))
            page[NameObject("/Contents")] = writer._add_object(stream)
    if annotate_fn is not None:
        annotate_fn(writer)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _clone_writer(pdf_bytes: bytes) -> PdfWriter:
    return PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes)))


def _finish_writer(writer: PdfWriter) -> bytes:
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_highlight(
    rect: tuple[float, float, float, float],
    contents: str,
    nm: str | None = None,
    color: tuple[float, float, float] = (1.0, 1.0, 0.0),
) -> Highlight:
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
    hl[NameObject("/C")] = ArrayObject([FloatObject(c) for c in color])
    if nm is not None:
        hl[NameObject("/NM")] = TextStringObject(nm)
    return hl


def _make_freetext(
    rect: tuple[float, float, float, float],
    text: str,
    nm: str | None = None,
) -> FreeText:
    ft = FreeText(rect=rect, text=text)
    if nm is not None:
        ft[NameObject("/NM")] = TextStringObject(nm)
    return ft


def _add_text_with_popup(
    writer: PdfWriter,
    page_index: int,
    rect: tuple[float, float, float, float],
    popup_rect: tuple[float, float, float, float],
    contents: str,
    nm: str | None = None,
    ap_data: bytes | None = None,
) -> DictionaryObject:
    txt = writer.add_annotation(page_index, Text(rect=rect, text=contents))
    if nm is not None:
        txt[NameObject("/NM")] = TextStringObject(nm)
    if ap_data is not None:
        ap_stream = StreamObject()
        ap_stream.set_data(ap_data)
        ap_stream[NameObject("/Type")] = NameObject("/XObject")
        ap_stream[NameObject("/Subtype")] = NameObject("/Form")
        txt[NameObject("/AP")] = DictionaryObject({NameObject("/N"): writer._add_object(ap_stream)})
    writer.add_annotation(page_index, Popup(rect=popup_rect, parent=txt))
    return txt


def _make_ink(
    rect: tuple[float, float, float, float],
    strokes: list[list[float]],
    contents: str = "",
    nm: str | None = None,
) -> DictionaryObject:
    ink = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Ink"),
            NameObject("/Rect"): ArrayObject([FloatObject(v) for v in rect]),
            NameObject("/InkList"): ArrayObject(
                [ArrayObject([FloatObject(p) for p in stroke]) for stroke in strokes]
            ),
            NameObject("/C"): ArrayObject([FloatObject(1.0), FloatObject(0.0), FloatObject(0.0)]),
            NameObject("/Contents"): TextStringObject(contents),
        }
    )
    if nm is not None:
        ink[NameObject("/NM")] = TextStringObject(nm)
    return ink


def _page_annots(pdf_bytes_or_path: bytes | Path, page_index: int) -> list[DictionaryObject]:
    reader = (
        PdfReader(pdf_bytes_or_path)
        if isinstance(pdf_bytes_or_path, Path)
        else PdfReader(io.BytesIO(pdf_bytes_or_path))
    )
    raw = reader.pages[page_index].get("/Annots") or []
    return [item.get_object() for item in raw]


def test_auto_merge_non_overlapping_additions(tmp_path: Path) -> None:
    base = _build_pdf(["Page 1 text", "Page 2 text"])

    w_local = _clone_writer(base)
    w_local.add_annotation(0, _make_highlight((50, 700, 200, 720), "Laptop HL", nm="nm-hl-1"))
    local = _finish_writer(w_local)

    w_remote = _clone_writer(base)
    w_remote.add_annotation(1, _make_freetext((60, 620, 240, 660), "PC FreeText", nm="nm-ft-2"))
    w_remote.add_annotation(
        1,
        _make_ink(
            (100, 400, 220, 480),
            [[100, 400, 150, 450, 220, 480]],
            contents="PC Ink",
            nm="nm-ink-3",
        ),
    )
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert result.base_diverged is False
    assert result.conflicts == []
    assert result.auto_merged_count == 3

    # Must survive JSON round-trip (used across js_api / sync persistence)
    roundtripped = PdfMergeResult.from_dict(json.loads(json.dumps(result.to_dict())))
    assert roundtripped == result

    out_path = tmp_path / "merged.pdf"
    backup_dir = tmp_path / "backups"
    returned = apply_pdf_merge(local, remote, roundtripped, {}, out_path, backup_dir)
    assert returned == out_path
    assert out_path.exists()

    p0 = _page_annots(out_path, 0)
    p1 = _page_annots(out_path, 1)
    assert len(p0) == 1
    assert p0[0]["/Subtype"] == "/Highlight"
    assert str(p0[0]["/Contents"]) == "Laptop HL"
    assert len(p0[0]["/QuadPoints"]) == 8

    assert len(p1) == 2
    subtypes_p1 = {str(a["/Subtype"]): str(a["/Contents"]) for a in p1}
    assert subtypes_p1 == {"/FreeText": "PC FreeText", "/Ink": "PC Ink"}
    ink_annot = next(a for a in p1 if a["/Subtype"] == "/Ink")
    assert len(ink_annot["/InkList"]) == 1
    assert len(ink_annot["/InkList"][0]) == 6

    # Verify /P on every merged annotation points to its own page in output reader
    out_reader = PdfReader(out_path)
    for page_idx in (0, 1):
        page_ref_obj = out_reader.pages[page_idx].get_object()
        for annot in out_reader.pages[page_idx]["/Annots"]:
            assert annot.get_object()["/P"].get_object() == page_ref_obj

    # Verify timestamped backups saved both local and remote bytes
    backup_pdfs = list(backup_dir.rglob("*.pdf"))
    assert len(backup_pdfs) == 2
    backup_contents = {p.read_bytes() for p in backup_pdfs}
    assert backup_contents == {local, remote}


def test_respects_single_side_deletion_and_remote_addition(tmp_path: Path) -> None:
    def init_base(writer: PdfWriter) -> None:
        writer.add_annotation(0, _make_highlight((50, 700, 180, 720), "Delete me", nm="nm-a"))
        _add_text_with_popup(
            writer,
            1,
            (80, 500, 104, 524),
            (110, 450, 260, 550),
            "Keep sticky",
            nm="nm-keep",
        )

    base = _build_pdf(["P1", "P2"], annotate_fn=init_base)

    # Laptop deletes highlight A on page 0
    w_local = _clone_writer(base)
    w_local.pages[0][NameObject("/Annots")] = ArrayObject()
    local = _finish_writer(w_local)

    # PC keeps A unchanged and adds highlight B on page 0
    w_remote = _clone_writer(base)
    w_remote.add_annotation(0, _make_highlight((50, 620, 180, 640), "Keep B", nm="nm-b"))
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert result.base_diverged is False
    assert result.conflicts == []

    out_path = tmp_path / "deleted.pdf"
    apply_pdf_merge(local, remote, result, {}, out_path, tmp_path / "backups")

    p0 = _page_annots(out_path, 0)
    assert [str(a["/Contents"]) for a in p0] == ["Keep B"]
    p1 = _page_annots(out_path, 1)
    assert {str(a["/Subtype"]) for a in p1} == {"/Text", "/Popup"}


def test_same_annotation_edit_conflict_and_all_resolutions(tmp_path: Path) -> None:
    def init_base(writer: PdfWriter) -> None:
        writer.add_annotation(0, _make_highlight((50, 700, 200, 720), "Original", nm="nm-edit"))

    base = _build_pdf(["Slide 1"], annotate_fn=init_base)

    w_local = _clone_writer(base)
    w_local.pages[0]["/Annots"][0].get_object()[NameObject("/Contents")] = TextStringObject("Laptop edit")
    local = _finish_writer(w_local)

    w_remote = _clone_writer(base)
    remote_obj = w_remote.pages[0]["/Annots"][0].get_object()
    remote_obj[NameObject("/Contents")] = TextStringObject("PC edit")
    remote_obj[NameObject("/C")] = ArrayObject([FloatObject(0.0), FloatObject(1.0), FloatObject(0.5)])
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert result.base_diverged is False
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.kind == "edit"
    assert conflict.page_index == 0
    assert "Laptop edit" in conflict.local_summary
    assert "PC edit" in conflict.remote_summary

    for choice, expected_texts in (
        ("local", ["Laptop edit"]),
        ("remote", ["PC edit"]),
        ("both", ["Laptop edit", "PC edit"]),
    ):
        out_path = tmp_path / f"resolved_{choice}.pdf"
        apply_pdf_merge(
            local,
            remote,
            result,
            {conflict.conflict_id: choice},
            out_path,
            tmp_path / f"backups_{choice}",
        )
        texts = [str(a["/Contents"]) for a in _page_annots(out_path, 0)]
        assert texts == expected_texts
        if choice == "both":
            nms = [str(a["/NM"]) for a in _page_annots(out_path, 0)]
            assert len(set(nms)) == 2


def test_no_nm_single_side_edit_and_adjacent_non_overlap(tmp_path: Path) -> None:
    def init_base(writer: PdfWriter) -> None:
        writer.add_annotation(0, _make_highlight((50, 700, 200, 720), "Old text"))

    base = _build_pdf(["Page 0"], annotate_fn=init_base)

    # Local edits /Contents on no-/NM highlight and adds highlight on line above (6pt gap)
    w_local = _clone_writer(base)
    w_local.pages[0]["/Annots"][0].get_object()[NameObject("/Contents")] = TextStringObject("Updated text")
    w_local.add_annotation(0, _make_highlight((50, 726, 200, 746), "Line above"))
    local = _finish_writer(w_local)

    # Remote leaves base highlight unchanged and adds highlight 6pt below (no false overlap!)
    w_remote = _clone_writer(base)
    w_remote.add_annotation(0, _make_highlight((50, 674, 200, 694), "Line below"))
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert result.base_diverged is False
    assert result.conflicts == []

    out_path = tmp_path / "adjacent.pdf"
    apply_pdf_merge(local, remote, result, {}, out_path, tmp_path / "backups")
    contents = sorted(str(a["/Contents"]) for a in _page_annots(out_path, 0))
    assert contents == ["Line above", "Line below", "Updated text"]


def test_spatial_overlap_conflict_on_new_additions(tmp_path: Path) -> None:
    base = _build_pdf(["Lecture slide"])

    w_local = _clone_writer(base)
    w_local.add_annotation(0, _make_highlight((50, 700, 200, 720), "Local overlap", nm="nm-l1"))
    local = _finish_writer(w_local)

    w_remote = _clone_writer(base)
    w_remote.add_annotation(0, _make_highlight((120, 702, 260, 722), "Remote overlap", nm="nm-r1"))
    w_remote.add_annotation(0, _make_freetext((50, 400, 220, 440), "Far note", nm="nm-r2"))
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert result.base_diverged is False
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.kind == "overlap"
    assert conflict.default_choice == "both"

    out_both = tmp_path / "overlap_both.pdf"
    apply_pdf_merge(local, remote, result, {}, out_both, tmp_path / "b1")
    texts_both = sorted(str(a["/Contents"]) for a in _page_annots(out_both, 0))
    assert texts_both == ["Far note", "Local overlap", "Remote overlap"]

    out_remote = tmp_path / "overlap_remote.pdf"
    apply_pdf_merge(
        local,
        remote,
        result,
        {conflict.conflict_id: "remote"},
        out_remote,
        tmp_path / "b2",
    )
    texts_remote = sorted(str(a["/Contents"]) for a in _page_annots(out_remote, 0))
    assert texts_remote == ["Far note", "Remote overlap"]


def test_delete_vs_edit_conflict(tmp_path: Path) -> None:
    def init_base(writer: PdfWriter) -> None:
        writer.add_annotation(0, _make_freetext((60, 600, 220, 640), "Base note", nm="nm-de"))

    base = _build_pdf(["Page"], annotate_fn=init_base)

    w_local = _clone_writer(base)
    w_local.pages[0][NameObject("/Annots")] = ArrayObject()
    local = _finish_writer(w_local)

    w_remote = _clone_writer(base)
    w_remote.pages[0]["/Annots"][0].get_object()[NameObject("/Contents")] = TextStringObject("Remote edited")
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.kind == "delete_edit"
    assert conflict.default_choice == "remote"

    out_keep_delete = tmp_path / "keep_del.pdf"
    apply_pdf_merge(local, remote, result, {conflict.conflict_id: "local"}, out_keep_delete, tmp_path / "b1")
    assert _page_annots(out_keep_delete, 0) == []

    out_keep_edit = tmp_path / "keep_edit.pdf"
    apply_pdf_merge(local, remote, result, {conflict.conflict_id: "remote"}, out_keep_edit, tmp_path / "b2")
    assert [str(a["/Contents"]) for a in _page_annots(out_keep_edit, 0)] == ["Remote edited"]


def test_review_focus_3_no_nm_fingerprint_popup_and_ap_stream(tmp_path: Path) -> None:
    """Review Focus #3: Edge PDFs missing /NM with linked /Popup and /AP streams merge without duplication."""

    def init_base(writer: PdfWriter) -> None:
        writer.add_annotation(0, _make_highlight((50, 700, 200, 720), "Base HL"))
        _add_text_with_popup(
            writer,
            0,
            (100, 600, 124, 624),
            (130, 560, 280, 650),
            "Base sticky",
            ap_data=b"q 0 0 1 rg 0 0 24 24 re f Q",
        )
        writer.add_annotation(
            0,
            _make_ink((80, 400, 160, 460), [[80, 400, 120, 430, 160, 460]], contents="Base ink"),
        )

    base = _build_pdf(["Page 0", "Page 1"], annotate_fn=init_base)

    # Local keeps base untouched and adds a new no-/NM Highlight on page 0
    w_local = _clone_writer(base)
    w_local.add_annotation(0, _make_highlight((50, 500, 200, 520), "Local added HL"))
    local = _finish_writer(w_local)

    # Remote slightly jitters base float coords (< 1pt) as Edge re-saves do, plus adds Text+Popup+AP on page 1
    w_remote = _clone_writer(base)
    base_hl = w_remote.pages[0]["/Annots"][0].get_object()
    base_hl[NameObject("/Rect")] = ArrayObject(
        [FloatObject(50.2), FloatObject(700.1), FloatObject(200.2), FloatObject(720.1)]
    )
    _add_text_with_popup(
        w_remote,
        1,
        (90, 650, 114, 674),
        (120, 600, 270, 700),
        "Remote sticky",
        ap_data=b"q 1 0 0 rg 0 0 24 24 re f Q",
    )
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert result.base_diverged is False
    assert result.conflicts == []

    out_path = tmp_path / "no_nm_merged.pdf"
    apply_pdf_merge(local, remote, result, {}, out_path, tmp_path / "backups")

    out_reader = PdfReader(out_path)
    p0 = _page_annots(out_path, 0)
    # Expect exactly: Base HL, Base Text, Base Popup, Base Ink, Local added HL (NO duplicates!)
    p0_subtypes = [str(a["/Subtype"]) for a in p0]
    assert p0_subtypes.count("/Highlight") == 2
    assert p0_subtypes.count("/Text") == 1
    assert p0_subtypes.count("/Popup") == 1
    assert p0_subtypes.count("/Ink") == 1

    # Page 1 should have Remote sticky Text + linked Popup + preserved /AP stream
    p1 = [a.get_object() for a in out_reader.pages[1]["/Annots"]]
    assert [str(a["/Subtype"]) for a in p1] == ["/Text", "/Popup"]
    remote_txt, remote_popup = p1[0], p1[1]
    assert str(remote_txt["/Contents"]) == "Remote sticky"
    assert remote_txt["/Popup"].get_object() == remote_popup
    assert remote_popup["/Parent"].get_object() == remote_txt
    assert remote_txt.raw_get("/P") == out_reader.pages[1].indirect_reference
    assert remote_popup.raw_get("/P") == out_reader.pages[1].indirect_reference
    ap_stream = remote_txt["/AP"]["/N"].get_object()
    assert ap_stream.get_data() == b"q 1 0 0 rg 0 0 24 24 re f Q"


def test_popup_only_edit_and_duplicate_no_nm_annots(tmp_path: Path) -> None:
    def init_base(writer: PdfWriter) -> None:
        _add_text_with_popup(
            writer,
            0,
            (100, 600, 124, 624),
            (130, 560, 280, 650),
            "Sticky parent",
        )
        # Two identical-fingerprint annotations on same page without /NM
        writer.add_annotation(0, _make_highlight((50, 700, 200, 720), "Same HL"))
        writer.add_annotation(0, _make_highlight((50, 700, 200, 720), "Same HL"))

    base = _build_pdf(["Page 0"], annotate_fn=init_base)

    # Local edits only the linked /Popup contents
    w_local = _clone_writer(base)
    local_popup = w_local.pages[0]["/Annots"][1].get_object()
    local_popup[NameObject("/Contents")] = TextStringObject("Local popup reply")
    local = _finish_writer(w_local)

    # Remote edits only the linked /Popup contents differently -> conflict
    w_remote = _clone_writer(base)
    remote_popup = w_remote.pages[0]["/Annots"][1].get_object()
    remote_popup[NameObject("/Contents")] = TextStringObject("Remote popup reply")
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert len(result.conflicts) == 1
    assert result.conflicts[0].kind == "edit"

    out_path = tmp_path / "popup_resolved.pdf"
    apply_pdf_merge(
        local,
        remote,
        result,
        {result.conflicts[0].conflict_id: "remote"},
        out_path,
        tmp_path / "backups",
    )
    p0 = _page_annots(out_path, 0)
    highlights = [a for a in p0 if a["/Subtype"] == "/Highlight"]
    popups = [a for a in p0 if a["/Subtype"] == "/Popup"]
    assert len(highlights) == 2
    assert len(popups) == 1
    assert str(popups[0]["/Contents"]) == "Remote popup reply"


def test_base_bytes_none_handles_shared_and_new_annots(tmp_path: Path) -> None:
    def init_common(writer: PdfWriter) -> None:
        writer.add_annotation(0, _make_highlight((50, 700, 200, 720), "Common HL"))

    common = _build_pdf(["Page 0", "Page 1"], annotate_fn=init_common)

    w_local = _clone_writer(common)
    w_local.add_annotation(0, _make_freetext((50, 500, 220, 540), "Local FT"))
    local = _finish_writer(w_local)

    w_remote = _clone_writer(common)
    w_remote.add_annotation(1, _make_highlight((60, 680, 210, 700), "Remote HL"))
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(None, local, remote)
    assert result.base_diverged is False
    assert result.conflicts == []
    assert result.auto_merged_count == 2

    out_path = tmp_path / "no_base.pdf"
    apply_pdf_merge(local, remote, result, {}, out_path, tmp_path / "backups")

    p0 = _page_annots(out_path, 0)
    p1 = _page_annots(out_path, 1)
    assert sorted(str(a["/Contents"]) for a in p0) == ["Common HL", "Local FT"]
    assert [str(a["/Contents"]) for a in p1] == ["Remote HL"]


def test_base_content_divergence_detection(tmp_path: Path) -> None:
    base = _build_pdf(["Original text"])
    diff_pages = _build_pdf(["Original text", "Extra page"])
    diff_text = _build_pdf(["Completely rewritten slide"])

    # Same visible text stream with extra whitespace between PDF operators
    w_ws = PdfWriter()
    p_ws = w_ws.add_blank_page(width=612, height=792)
    s_ws = DecodedStreamObject()
    s_ws.set_data(b"BT  /F1  12  Tf\n  72  720  Td  (Original text)  Tj\nET")
    p_ws[NameObject("/Contents")] = w_ws._add_object(s_ws)
    same_ws = _finish_writer(w_ws)

    res_pages = analyze_pdf_merge(base, base, diff_pages)
    assert res_pages.base_diverged is True
    assert res_pages.conflicts == []
    assert res_pages.auto_merged_count == 0

    res_text = analyze_pdf_merge(base, base, diff_text)
    assert res_text.base_diverged is True

    res_ws = analyze_pdf_merge(base, base, same_ws)
    assert res_ws.base_diverged is False

    with pytest.raises(ValueError, match="diverged"):
        apply_pdf_merge(base, diff_text, res_text, {}, tmp_path / "bad.pdf", tmp_path / "b")


def test_backups_written_before_locked_output_error_and_invalid_choice(tmp_path: Path) -> None:
    base = _build_pdf(["Page"])
    w_local = _clone_writer(base)
    w_local.add_annotation(0, _make_highlight((50, 700, 180, 720), "L", nm="nm-x"))
    local = _finish_writer(w_local)

    w_remote = _clone_writer(base)
    w_remote.add_annotation(0, _make_highlight((50, 700, 180, 720), "R", nm="nm-x"))
    remote = _finish_writer(w_remote)

    result = analyze_pdf_merge(base, local, remote)
    assert len(result.conflicts) == 1
    cid = result.conflicts[0].conflict_id

    with pytest.raises(ValueError, match="Invalid resolution"):
        apply_pdf_merge(local, remote, result, {cid: "invalid"}, tmp_path / "out.pdf", tmp_path / "b1")

    out_path = tmp_path / "locked.pdf"
    out_path.write_bytes(local)
    backup_dir = tmp_path / "backups"

    real_atomic_write = __import__("wble_organizer.paths", fromlist=["atomic_write_bytes"]).atomic_write_bytes

    def fail_on_output(path: Path, data: bytes) -> None:
        if Path(path) == out_path:
            raise FileLockedError(path)
        real_atomic_write(path, data)

    with patch("wble_organizer.pdf_merger.atomic_write_bytes", side_effect=fail_on_output):
        with pytest.raises(FileLockedError) as exc_info:
            apply_pdf_merge(local, remote, result, {cid: "both"}, out_path, backup_dir)

    assert exc_info.value.path == out_path
    assert out_path.read_bytes() == local
    assert len(list(backup_dir.rglob("*.pdf"))) == 2


def test_popup_open_boolean_object_toggle_and_omitted_open(tmp_path: Path) -> None:
    def init_base(writer: PdfWriter) -> None:
        _add_text_with_popup(
            writer,
            0,
            (100, 600, 124, 624),
            (130, 560, 280, 650),
            "Sticky note",
            nm="nm-pop-open",
        )

    base = _build_pdf(["Page 0"], annotate_fn=init_base)

    # Omitting /Open (defaults to false per PDF spec) vs explicit BooleanObject(False) must not trigger false edit
    w_omitted = _clone_writer(base)
    omitted_popup = w_omitted.pages[0]["/Annots"][1].get_object()
    omitted_popup.pop(NameObject("/Open"), None)
    local_omitted = _finish_writer(w_omitted)

    res_same = analyze_pdf_merge(base, local_omitted, base)
    assert res_same.conflicts == []
    assert res_same.auto_merged_count == 0

    # Remote toggling /Open from BooleanObject(False) -> BooleanObject(True) must be detected & merged
    w_open_true = _clone_writer(base)
    remote_popup = w_open_true.pages[0]["/Annots"][1].get_object()
    remote_popup[NameObject("/Open")] = BooleanObject(True)
    remote_open = _finish_writer(w_open_true)

    res_toggle = analyze_pdf_merge(base, base, remote_open)
    assert res_toggle.conflicts == []
    assert res_toggle.auto_merged_count == 1

    out_path = tmp_path / "open_toggled.pdf"
    apply_pdf_merge(base, remote_open, res_toggle, {}, out_path, tmp_path / "backups")
    merged_popup = _page_annots(out_path, 0)[1]
    assert merged_popup["/Subtype"] == "/Popup"
    assert merged_popup["/Open"].value is True

    # Local editing /Text contents while remote toggles /Popup /Open must surface an edit conflict
    w_local_edit = _clone_writer(base)
    w_local_edit.pages[0]["/Annots"][0].get_object()[NameObject("/Contents")] = TextStringObject("Local text edit")
    local_edit = _finish_writer(w_local_edit)

    res_conflict = analyze_pdf_merge(base, local_edit, remote_open)
    assert len(res_conflict.conflicts) == 1
    assert res_conflict.conflicts[0].kind == "edit"
