"""3-way PDF annotation diffing, merging, and backup-safe writer."""

from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    TextStringObject,
)

from wble_organizer.models import AnnotationConflict, PdfMergeResult
from wble_organizer.paths import atomic_write_bytes

_WHITESPACE_BYTES_RE = re.compile(rb"\s+")
_VALID_RESOLUTIONS = frozenset({"local", "remote", "both"})
_CLONE_IGNORE_FIELDS = ("/P", "/Popup", "/Parent")
_CLONE_POPUP_IGNORE_FIELDS = ("/P", "/Parent")
_OVERLAP_PADDING_PT = 2.0


@dataclass(frozen=True)
class _ParsedAnnot:
    key: str
    payload_hash: str
    subtype: str
    subtype_label: str
    rect: tuple[float, float, float, float]
    annot_index: int
    popup_index: int | None
    summary: str


def _resolve(obj: Any) -> Any:
    return obj.get_object() if hasattr(obj, "get_object") else obj


def _pdf_text(obj: Any) -> str:
    val = _resolve(obj)
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    return str(val)


def _pdf_bool(obj: Any, default: bool = False) -> bool:
    val = _resolve(obj)
    if val is None:
        return default
    if isinstance(val, BooleanObject):
        return bool(val.value)
    return bool(val)


def _to_float(val: Any, default: float = 0.0) -> float:
    resolved = _resolve(val)
    if resolved is None:
        return default
    try:
        return float(resolved)
    except (TypeError, ValueError):
        return default


def _normalize_rect(raw_rect: Any) -> tuple[float, float, float, float]:
    rect_obj = _resolve(raw_rect)
    if not isinstance(rect_obj, (ArrayObject, list, tuple)) or len(rect_obj) < 4:
        return (0.0, 0.0, 0.0, 0.0)
    x1, y1, x2, y2 = (_to_float(rect_obj[i]) for i in range(4))
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def _round_2pt(val: float) -> int:
    return int(round(val / 2.0) * 2)


def _round_value(val: float, decimals: int | None = None, step_2pt: bool = False) -> float | int:
    if step_2pt:
        return _round_2pt(val)
    if decimals is not None:
        return round(val, decimals)
    return val


def _normalize_numbers(raw: Any, decimals: int | None = None, step_2pt: bool = False) -> list[float | int] | None:
    arr = _resolve(raw)
    if not isinstance(arr, (ArrayObject, list, tuple)):
        return None
    return [_round_value(_to_float(item), decimals=decimals, step_2pt=step_2pt) for item in arr]


def _normalize_inklist(raw: Any, decimals: int | None = None, step_2pt: bool = False) -> list[list[float | int]] | None:
    arr = _resolve(raw)
    if not isinstance(arr, (ArrayObject, list, tuple)):
        return None
    strokes: list[list[float | int]] = []
    flat_fallback: list[float | int] = []
    for item in arr:
        resolved = _resolve(item)
        if isinstance(resolved, (ArrayObject, list, tuple)):
            pts = _normalize_numbers(resolved, decimals=decimals, step_2pt=step_2pt)
            if pts is not None:
                strokes.append(pts)
        else:
            flat_fallback.append(_round_value(_to_float(resolved), decimals=decimals, step_2pt=step_2pt))
    if flat_fallback and not strokes:
        strokes.append(flat_fallback)
    return strokes


def _normalize_border_array(raw: Any) -> list[Any] | None:
    arr = _resolve(raw)
    if not isinstance(arr, (ArrayObject, list, tuple)):
        return None
    out: list[Any] = []
    for item in arr:
        resolved = _resolve(item)
        if isinstance(resolved, (ArrayObject, list, tuple)):
            out.append(_normalize_numbers(resolved, decimals=3))
        else:
            out.append(round(_to_float(resolved), 3))
    return out


def _normalize_border_style(raw: Any) -> dict[str, Any] | None:
    bs = _resolve(raw)
    if not isinstance(bs, DictionaryObject):
        return None
    out: dict[str, Any] = {}
    if "/W" in bs:
        out["W"] = round(_to_float(bs.get("/W")), 3)
    if "/S" in bs:
        out["S"] = _pdf_text(bs.get("/S"))
    if "/D" in bs:
        out["D"] = _normalize_numbers(bs.get("/D"), decimals=3)
    return out or None


def _sha256_json(data: Any) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _page_content_hash(page: Any) -> str:
    contents = page.get_contents()
    raw = contents.get_data() if contents is not None else b""
    normalized = _WHITESPACE_BYTES_RE.sub(b" ", raw).strip()
    return hashlib.sha256(normalized).hexdigest()


def _pages_match_content(reader_a: PdfReader, reader_b: PdfReader) -> bool:
    if len(reader_a.pages) != len(reader_b.pages):
        return False
    return all(
        _page_content_hash(pa) == _page_content_hash(pb)
        for pa, pb in zip(reader_a.pages, reader_b.pages)
    )


def _obj_identity(ref: Any, obj: DictionaryObject) -> tuple[str, int, int]:
    if isinstance(ref, IndirectObject):
        return ("ref", ref.idnum, ref.generation)
    ind = getattr(obj, "indirect_reference", None)
    if isinstance(ind, IndirectObject):
        return ("ref", ind.idnum, ind.generation)
    return ("id", id(obj), 0)


def _format_summary(subtype_label: str, annot: DictionaryObject, popup: DictionaryObject | None, rect: tuple[float, float, float, float]) -> str:
    text = " ".join(_pdf_text(annot.get("/Contents")).split())
    if not text and popup is not None:
        text = " ".join(_pdf_text(popup.get("/Contents")).split())
    if len(text) > 70:
        text = f"{text[:67]}..."
    coords = f"({int(round(rect[0]))}, {int(round(rect[1]))}, {int(round(rect[2]))}, {int(round(rect[3]))})"
    if text:
        return f'{subtype_label} "{text}" at {coords}'
    return f"{subtype_label} at {coords}"


def _compute_annotation_key(
    obj: DictionaryObject,
    subtype: str,
    rect: tuple[float, float, float, float],
) -> str:
    nm = _pdf_text(obj.get("/NM")).strip()
    if nm:
        return f"nm:{nm}"
    rect_2pt = [_round_2pt(v) for v in rect]
    contents_norm = " ".join(_pdf_text(obj.get("/Contents")).split())
    geom_hash = _sha256_json(
        {
            "quadpoints": _normalize_numbers(obj.get("/QuadPoints"), step_2pt=True),
            "inklist": _normalize_inklist(obj.get("/InkList"), step_2pt=True),
            "vertices": _normalize_numbers(obj.get("/Vertices"), step_2pt=True),
            "line": _normalize_numbers(obj.get("/L"), step_2pt=True),
        }
    )
    return f"fp:{_sha256_json([subtype, rect_2pt, contents_norm, geom_hash])}"


def _compute_payload_hash(
    obj: DictionaryObject,
    subtype: str,
    rect: tuple[float, float, float, float],
    popup_obj: DictionaryObject | None,
) -> str:
    popup_payload = None
    if popup_obj is not None:
        popup_payload = {
            "contents": _pdf_text(popup_obj.get("/Contents")).replace("\r\n", "\n").strip(),
            "open": _pdf_bool(popup_obj.get("/Open"), default=False),
            "rect": [round(v, 1) for v in _normalize_rect(popup_obj.get("/Rect"))],
        }
    return _sha256_json(
        {
            "subtype": subtype,
            "rect": [round(v, 1) for v in rect],
            "contents": _pdf_text(obj.get("/Contents")).replace("\r\n", "\n").strip(),
            "rc": _pdf_text(obj.get("/RC")).replace("\r\n", "\n").strip() if "/RC" in obj else None,
            "color": _normalize_numbers(obj.get("/C"), decimals=4),
            "interior_color": _normalize_numbers(obj.get("/IC"), decimals=4),
            "border": _normalize_border_array(obj.get("/Border")),
            "border_style": _normalize_border_style(obj.get("/BS")),
            "opacity": round(_to_float(obj.get("/CA")), 4) if "/CA" in obj else None,
            "da": _pdf_text(obj.get("/DA")).strip() if "/DA" in obj else None,
            "quadpoints": _normalize_numbers(obj.get("/QuadPoints"), decimals=2),
            "inklist": _normalize_inklist(obj.get("/InkList"), decimals=2),
            "vertices": _normalize_numbers(obj.get("/Vertices"), decimals=2),
            "line": _normalize_numbers(obj.get("/L"), decimals=2),
            "popup": popup_payload,
        }
    )


def _parse_page_annotations(page: Any) -> dict[str, _ParsedAnnot]:
    annots_arr = _resolve(page.get("/Annots"))
    if not isinstance(annots_arr, ArrayObject):
        return {}

    entries: list[tuple[int, Any, DictionaryObject]] = []
    by_identity: dict[tuple[str, int, int], tuple[int, DictionaryObject]] = {}
    parent_to_popup: dict[tuple[str, int, int], tuple[int, DictionaryObject]] = {}

    for idx, ref in enumerate(annots_arr):
        obj = _resolve(ref)
        if not isinstance(obj, DictionaryObject):
            continue
        entries.append((idx, ref, obj))
        by_identity[_obj_identity(ref, obj)] = (idx, obj)
        if _pdf_text(obj.get("/Subtype")) == "/Popup" and "/Parent" in obj:
            parent_ref = obj.raw_get("/Parent")
            parent_obj = _resolve(parent_ref)
            if isinstance(parent_obj, DictionaryObject):
                parent_to_popup[_obj_identity(parent_ref, parent_obj)] = (idx, obj)

    parsed: dict[str, _ParsedAnnot] = {}
    key_counts: dict[str, int] = {}

    for idx, ref, obj in entries:
        subtype = _pdf_text(obj.get("/Subtype")) or "/Annotation"
        if subtype == "/Popup":
            continue

        popup_idx: int | None = None
        popup_obj: DictionaryObject | None = None
        if "/Popup" in obj:
            p_ref = obj.raw_get("/Popup")
            resolved_popup = _resolve(p_ref)
            if isinstance(resolved_popup, DictionaryObject):
                popup_obj = resolved_popup
                matched = by_identity.get(_obj_identity(p_ref, resolved_popup))
                if matched is not None:
                    popup_idx = matched[0]
        if popup_obj is None:
            linked = parent_to_popup.get(_obj_identity(ref, obj))
            if linked is not None:
                popup_idx, popup_obj = linked

        rect = _normalize_rect(obj.get("/Rect"))
        base_key = _compute_annotation_key(obj, subtype, rect)
        count = key_counts.get(base_key, 0) + 1
        key_counts[base_key] = count
        key = base_key if count == 1 else f"{base_key}#{count}"

        payload_hash = _compute_payload_hash(obj, subtype, rect, popup_obj)
        subtype_label = subtype.lstrip("/") or "Annotation"
        parsed[key] = _ParsedAnnot(
            key=key,
            payload_hash=payload_hash,
            subtype=subtype,
            subtype_label=subtype_label,
            rect=rect,
            annot_index=idx,
            popup_index=popup_idx,
            summary=_format_summary(subtype_label, obj, popup_obj, rect),
        )

    return parsed


def _padded_intersection_area(
    r1: tuple[float, float, float, float],
    r2: tuple[float, float, float, float],
    padding: float = _OVERLAP_PADDING_PT,
) -> float:
    ix = min(r1[2] + padding, r2[2] + padding) - max(r1[0] - padding, r2[0] - padding)
    iy = min(r1[3] + padding, r2[3] + padding) - max(r1[1] - padding, r2[1] - padding)
    if ix <= 0.0 or iy <= 0.0:
        return 0.0
    return ix * iy


def _make_local_descriptor(annot: _ParsedAnnot) -> dict[str, Any]:
    return {
        "source": "local",
        "key": annot.key,
        "subtype": annot.subtype_label,
        "local_index": annot.annot_index,
        "local_popup_index": annot.popup_index,
        "summary": annot.summary,
    }


def _make_remote_descriptor(annot: _ParsedAnnot) -> dict[str, Any]:
    return {
        "source": "remote",
        "key": annot.key,
        "subtype": annot.subtype_label,
        "remote_index": annot.annot_index,
        "remote_popup_index": annot.popup_index,
        "summary": annot.summary,
    }


def _make_conflict_pair(
    page_index: int,
    conflict_seq: int,
    kind: str,
    local_annot: _ParsedAnnot | None,
    remote_annot: _ParsedAnnot | None,
) -> tuple[AnnotationConflict, dict[str, Any]]:
    if local_annot is not None and remote_annot is not None:
        if local_annot.subtype_label == remote_annot.subtype_label:
            subtype = local_annot.subtype_label
        else:
            subtype = f"{local_annot.subtype_label}/{remote_annot.subtype_label}"
    elif local_annot is not None:
        subtype = local_annot.subtype_label
    else:
        assert remote_annot is not None
        subtype = remote_annot.subtype_label

    if kind == "overlap":
        default_choice = "both"
    elif kind == "delete_edit":
        default_choice = "local" if local_annot is not None else "remote"
    else:
        default_choice = "local"

    short_hash = _sha256_json(
        [
            page_index,
            kind,
            local_annot.key if local_annot else None,
            remote_annot.key if remote_annot else None,
        ]
    )[:8]
    conflict_id = f"p{page_index}-c{conflict_seq}-{short_hash}"

    local_summary = local_annot.summary if local_annot is not None else "[Deleted locally]"
    remote_summary = remote_annot.summary if remote_annot is not None else "[Deleted on remote]"

    conflict = AnnotationConflict(
        conflict_id=conflict_id,
        page_index=page_index,
        kind=kind,
        subtype=subtype,
        local_summary=local_summary,
        remote_summary=remote_summary,
        default_choice=default_choice,
    )
    descriptor = {
        "source": "conflict",
        "conflict_id": conflict_id,
        "kind": kind,
        "subtype": subtype,
        "local_index": local_annot.annot_index if local_annot is not None else None,
        "local_popup_index": local_annot.popup_index if local_annot is not None else None,
        "remote_index": remote_annot.annot_index if remote_annot is not None else None,
        "remote_popup_index": remote_annot.popup_index if remote_annot is not None else None,
        "default_choice": default_choice,
    }
    return conflict, descriptor


def _diff_page(
    page_index: int,
    base_map: dict[str, _ParsedAnnot],
    local_map: dict[str, _ParsedAnnot],
    remote_map: dict[str, _ParsedAnnot],
) -> tuple[int, list[AnnotationConflict], list[dict[str, Any]]]:
    auto_merged = 0
    conflicts: list[AnnotationConflict] = []
    descriptors: list[dict[str, Any]] = []

    local_added: list[tuple[int, _ParsedAnnot]] = []
    remote_added: list[_ParsedAnnot] = []

    for key, local_annot in local_map.items():
        base_annot = base_map.get(key)
        remote_annot = remote_map.get(key)

        if base_annot is not None and remote_annot is not None:
            local_changed = local_annot.payload_hash != base_annot.payload_hash
            remote_changed = remote_annot.payload_hash != base_annot.payload_hash
            if not local_changed and not remote_changed:
                descriptors.append(_make_local_descriptor(local_annot))
            elif local_changed and not remote_changed:
                auto_merged += 1
                descriptors.append(_make_local_descriptor(local_annot))
            elif not local_changed and remote_changed:
                auto_merged += 1
                descriptors.append(_make_remote_descriptor(remote_annot))
            elif local_annot.payload_hash == remote_annot.payload_hash:
                descriptors.append(_make_local_descriptor(local_annot))
            else:
                conflict, desc = _make_conflict_pair(
                    page_index, len(conflicts), "edit", local_annot, remote_annot
                )
                conflicts.append(conflict)
                descriptors.append(desc)
        elif base_annot is not None and remote_annot is None:
            if local_annot.payload_hash != base_annot.payload_hash:
                conflict, desc = _make_conflict_pair(
                    page_index, len(conflicts), "delete_edit", local_annot, None
                )
                conflicts.append(conflict)
                descriptors.append(desc)
            else:
                # Single-side deletion by remote -> respect deletion
                auto_merged += 1
        elif base_annot is None and remote_annot is not None:
            if local_annot.payload_hash == remote_annot.payload_hash:
                descriptors.append(_make_local_descriptor(local_annot))
            else:
                conflict, desc = _make_conflict_pair(
                    page_index, len(conflicts), "edit", local_annot, remote_annot
                )
                conflicts.append(conflict)
                descriptors.append(desc)
        else:
            # Candidate new local addition (may overlap with new remote addition)
            slot = len(descriptors)
            descriptors.append(_make_local_descriptor(local_annot))
            local_added.append((slot, local_annot))

    for key, remote_annot in remote_map.items():
        if key in local_map:
            continue
        base_annot = base_map.get(key)
        if base_annot is not None:
            if remote_annot.payload_hash != base_annot.payload_hash:
                conflict, desc = _make_conflict_pair(
                    page_index, len(conflicts), "delete_edit", None, remote_annot
                )
                conflicts.append(conflict)
                descriptors.append(desc)
            else:
                # Single-side deletion by local -> respect deletion
                auto_merged += 1
        else:
            remote_added.append(remote_annot)

    # Pair spatially overlapping newly added local and remote annotations
    overlap_candidates: list[tuple[float, int, int]] = []
    for l_idx, (_, l_annot) in enumerate(local_added):
        for r_idx, r_annot in enumerate(remote_added):
            area = _padded_intersection_area(l_annot.rect, r_annot.rect)
            if area > 0.0:
                overlap_candidates.append((area, l_idx, r_idx))
    overlap_candidates.sort(key=lambda item: (-item[0], item[1], item[2]))

    matched_local: set[int] = set()
    matched_remote: set[int] = set()
    for _, l_idx, r_idx in overlap_candidates:
        if l_idx in matched_local or r_idx in matched_remote:
            continue
        matched_local.add(l_idx)
        matched_remote.add(r_idx)
        slot, l_annot = local_added[l_idx]
        r_annot = remote_added[r_idx]
        conflict, desc = _make_conflict_pair(
            page_index, len(conflicts), "overlap", l_annot, r_annot
        )
        conflicts.append(conflict)
        descriptors[slot] = desc

    for l_idx, _ in enumerate(local_added):
        if l_idx not in matched_local:
            auto_merged += 1

    for r_idx, r_annot in enumerate(remote_added):
        if r_idx not in matched_remote:
            auto_merged += 1
            descriptors.append(_make_remote_descriptor(r_annot))

    return auto_merged, conflicts, descriptors


def analyze_pdf_merge(
    base_bytes: bytes | None,
    local_bytes: bytes,
    remote_bytes: bytes,
) -> PdfMergeResult:
    """Perform a 3-way annotation diff across BASE, LOCAL, and REMOTE PDFs."""
    local_reader = PdfReader(io.BytesIO(local_bytes))
    remote_reader = PdfReader(io.BytesIO(remote_bytes))

    if not _pages_match_content(local_reader, remote_reader):
        return PdfMergeResult(
            base_diverged=True,
            auto_merged_count=0,
            conflicts=[],
            merged_page_annots={},
        )

    base_reader: PdfReader | None = None
    if base_bytes is not None:
        candidate_base = PdfReader(io.BytesIO(base_bytes))
        if _pages_match_content(candidate_base, local_reader):
            base_reader = candidate_base

    total_auto_merged = 0
    all_conflicts: list[AnnotationConflict] = []
    merged_page_annots: dict[int, list[dict[str, Any]]] = {}

    for page_index in range(len(local_reader.pages)):
        base_map = (
            _parse_page_annotations(base_reader.pages[page_index])
            if base_reader is not None
            else {}
        )
        local_map = _parse_page_annotations(local_reader.pages[page_index])
        remote_map = _parse_page_annotations(remote_reader.pages[page_index])

        auto_count, page_conflicts, descriptors = _diff_page(
            page_index, base_map, local_map, remote_map
        )
        total_auto_merged += auto_count
        all_conflicts.extend(page_conflicts)
        merged_page_annots[page_index] = descriptors

    return PdfMergeResult(
        base_diverged=False,
        auto_merged_count=total_auto_merged,
        conflicts=all_conflicts,
        merged_page_annots=merged_page_annots,
    )


def _write_backups(
    backup_dir: Path,
    stem: str,
    local_bytes: bytes,
    remote_bytes: bytes,
) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    snapshot_dir = Path(backup_dir) / stamp
    suffix = 1
    while snapshot_dir.exists():
        snapshot_dir = Path(backup_dir) / f"{stamp}_{suffix}"
        suffix += 1
    atomic_write_bytes(snapshot_dir / f"{stem}.local.pdf", local_bytes)
    atomic_write_bytes(snapshot_dir / f"{stem}.remote.pdf", remote_bytes)
    return snapshot_dir


def _find_popup_in_annots(
    annots: list[Any] | ArrayObject,
    parent_obj: DictionaryObject,
    popup_index: int | None,
) -> tuple[Any, DictionaryObject | None]:
    if popup_index is not None and 0 <= popup_index < len(annots):
        ref = annots[popup_index]
        obj = _resolve(ref)
        if isinstance(obj, DictionaryObject):
            return ref, obj
    if "/Popup" in parent_obj:
        ref = parent_obj.raw_get("/Popup")
        obj = _resolve(ref)
        if isinstance(obj, DictionaryObject):
            return ref, obj
    return None, None


def _ensure_indirect(writer: PdfWriter, ref: Any, obj: DictionaryObject) -> IndirectObject:
    if isinstance(ref, IndirectObject):
        return ref
    ind = getattr(obj, "indirect_reference", None)
    if isinstance(ind, IndirectObject):
        return ind
    return writer._add_object(obj)


def _attach_popup(
    writer: PdfWriter,
    page: Any,
    annot_obj: DictionaryObject,
    annot_ref: IndirectObject,
    popup_ref: Any,
    popup_obj: DictionaryObject,
    new_annots: list[Any],
) -> None:
    resolved_popup_ref = _ensure_indirect(writer, popup_ref, popup_obj)
    popup_obj[NameObject("/P")] = page.indirect_reference
    popup_obj[NameObject("/Parent")] = annot_ref
    annot_obj[NameObject("/Popup")] = resolved_popup_ref
    new_annots.append(resolved_popup_ref)


def _append_local_annot(
    writer: PdfWriter,
    page: Any,
    orig_local_annots: list[Any],
    new_annots: list[Any],
    local_index: int,
    local_popup_index: int | None,
) -> None:
    annot_ref = orig_local_annots[local_index]
    annot_obj = _resolve(annot_ref)
    if not isinstance(annot_obj, DictionaryObject):
        return
    resolved_annot_ref = _ensure_indirect(writer, annot_ref, annot_obj)
    annot_obj[NameObject("/P")] = page.indirect_reference
    new_annots.append(resolved_annot_ref)

    popup_ref, popup_obj = _find_popup_in_annots(
        orig_local_annots, annot_obj, local_popup_index
    )
    if popup_obj is not None:
        _attach_popup(
            writer, page, annot_obj, resolved_annot_ref, popup_ref, popup_obj, new_annots
        )


def _append_remote_annot(
    writer: PdfWriter,
    page: Any,
    remote_annots: ArrayObject,
    new_annots: list[Any],
    remote_index: int,
    remote_popup_index: int | None,
    suffix_nm: str | None = None,
) -> None:
    remote_annot_obj = _resolve(remote_annots[remote_index])
    if not isinstance(remote_annot_obj, DictionaryObject):
        return

    cloned_annot = remote_annot_obj.clone(
        writer,
        force_duplicate=False,
        ignore_fields=_CLONE_IGNORE_FIELDS,
    )
    annot_ref = _ensure_indirect(writer, None, cloned_annot)
    cloned_annot[NameObject("/P")] = page.indirect_reference
    if suffix_nm and NameObject("/NM") in cloned_annot:
        existing_nm = _pdf_text(cloned_annot.get("/NM")).strip()
        if existing_nm:
            cloned_annot[NameObject("/NM")] = TextStringObject(f"{existing_nm}{suffix_nm}")
    new_annots.append(annot_ref)

    _, remote_popup_obj = _find_popup_in_annots(
        remote_annots, remote_annot_obj, remote_popup_index
    )
    if remote_popup_obj is not None:
        cloned_popup = remote_popup_obj.clone(
            writer,
            force_duplicate=False,
            ignore_fields=_CLONE_POPUP_IGNORE_FIELDS,
        )
        _attach_popup(
            writer, page, cloned_annot, annot_ref, None, cloned_popup, new_annots
        )


def apply_pdf_merge(
    local_bytes: bytes,
    remote_bytes: bytes,
    result: PdfMergeResult,
    resolutions: dict[str, str],
    output_path: Path,
    backup_dir: Path,
) -> Path:
    """Apply reconciled and conflict-resolved annotations, back up inputs, verify, and write atomically."""
    if result.base_diverged:
        raise ValueError("Cannot apply PDF merge when base PDF content has diverged")

    for cid, choice in resolutions.items():
        if choice not in _VALID_RESOLUTIONS:
            raise ValueError(f"Invalid resolution {choice!r} for conflict {cid!r}")

    resolved_choices: dict[str, str] = {}
    for conflict in result.conflicts:
        choice = resolutions.get(conflict.conflict_id, conflict.default_choice)
        if choice not in _VALID_RESOLUTIONS:
            raise ValueError(
                f"Invalid resolution {choice!r} for conflict {conflict.conflict_id!r}"
            )
        resolved_choices[conflict.conflict_id] = choice

    out_target = Path(output_path)
    _write_backups(Path(backup_dir), out_target.stem or "document", local_bytes, remote_bytes)

    local_reader = PdfReader(io.BytesIO(local_bytes))
    remote_reader = PdfReader(io.BytesIO(remote_bytes))
    writer = PdfWriter(clone_from=local_reader)

    for page_index, page in enumerate(writer.pages):
        descriptors = result.merged_page_annots.get(page_index)
        if descriptors is None:
            continue

        orig_local_annots = list(_resolve(page.get("/Annots")) or [])
        remote_annots_raw = _resolve(remote_reader.pages[page_index].get("/Annots"))
        remote_annots = (
            remote_annots_raw
            if isinstance(remote_annots_raw, ArrayObject)
            else ArrayObject()
        )

        new_annots: list[Any] = []
        for item in descriptors:
            source = item["source"]
            if source == "local":
                _append_local_annot(
                    writer,
                    page,
                    orig_local_annots,
                    new_annots,
                    item["local_index"],
                    item.get("local_popup_index"),
                )
            elif source == "remote":
                _append_remote_annot(
                    writer,
                    page,
                    remote_annots,
                    new_annots,
                    item["remote_index"],
                    item.get("remote_popup_index"),
                )
            elif source == "conflict":
                choice = resolved_choices.get(
                    item["conflict_id"], item["default_choice"]
                )
                local_idx = item.get("local_index")
                remote_idx = item.get("remote_index")
                if choice in ("local", "both") and local_idx is not None:
                    _append_local_annot(
                        writer,
                        page,
                        orig_local_annots,
                        new_annots,
                        local_idx,
                        item.get("local_popup_index"),
                    )
                if choice in ("remote", "both") and remote_idx is not None:
                    need_nm_suffix = (
                        choice == "both"
                        and item.get("kind") == "edit"
                        and local_idx is not None
                    )
                    _append_remote_annot(
                        writer,
                        page,
                        remote_annots,
                        new_annots,
                        remote_idx,
                        item.get("remote_popup_index"),
                        suffix_nm="-remote" if need_nm_suffix else None,
                    )
            else:
                raise ValueError(f"Unknown merged annotation descriptor source: {source!r}")

        if new_annots:
            page[NameObject("/Annots")] = ArrayObject(new_annots)
        elif NameObject("/Annots") in page:
            page[NameObject("/Annots")] = ArrayObject()

    out_buf = io.BytesIO()
    writer.write(out_buf)
    out_bytes = out_buf.getvalue()

    # Verify serialized bytes re-parse cleanly before writing to disk
    verify_reader = PdfReader(io.BytesIO(out_bytes))
    if len(verify_reader.pages) != len(local_reader.pages):
        raise ValueError("Merged PDF page count verification failed")

    atomic_write_bytes(out_target, out_bytes)
    return out_target


_WORD_NORM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_page_text(text: str) -> tuple[str, set[str]]:
    cleaned = _WORD_NORM_RE.sub(" ", (text or "").lower()).strip()
    if not cleaned:
        return "", set()
    tokens = {tok for tok in cleaned.split() if len(tok) >= 2}
    return cleaned, tokens


def _safe_extract_page_text(page: Any) -> str:
    try:
        return page.extract_text() or ""
    except Exception:
        return ""


def _match_source_pages(
    source_reader: PdfReader,
    target_reader: PdfReader,
) -> dict[int, tuple[int | None, float, str]]:
    """Map each source page index to `(target_index | None, score, method)`."""
    src_meta: list[tuple[str, set[str], str]] = []
    for page in source_reader.pages:
        norm, toks = _normalize_page_text(_safe_extract_page_text(page))
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest() if norm else ""
        src_meta.append((norm, toks, digest))

    dst_meta: list[tuple[str, set[str], str]] = []
    dst_by_hash: dict[str, list[int]] = {}
    for ti, page in enumerate(target_reader.pages):
        norm, toks = _normalize_page_text(_safe_extract_page_text(page))
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest() if norm else ""
        dst_meta.append((norm, toks, digest))
        if digest:
            dst_by_hash.setdefault(digest, []).append(ti)

    same_count = len(source_reader.pages) == len(target_reader.pages)
    mapping: dict[int, tuple[int | None, float, str]] = {}

    for si, (s_norm, s_toks, s_hash) in enumerate(src_meta):
        if s_hash and s_hash in dst_by_hash:
            candidates = dst_by_hash[s_hash]
            best_ti = min(candidates, key=lambda ti: (abs(ti - si), ti))
            mapping[si] = (best_ti, 1.0, "exact")
            continue

        if s_toks:
            best_ti = -1
            best_score = 0.0
            best_dist = 10**9
            s_slice = s_norm[:2000]
            for ti, (t_norm, t_toks, _) in enumerate(dst_meta):
                if not t_toks:
                    continue
                union_len = len(s_toks | t_toks)
                jaccard = len(s_toks & t_toks) / union_len if union_len else 0.0
                if jaccard < 0.2:
                    continue
                seq_ratio = SequenceMatcher(None, s_slice, t_norm[:2000]).ratio()
                score = 0.5 * jaccard + 0.5 * seq_ratio
                dist = abs(ti - si)
                if score > best_score + 1e-9 or (abs(score - best_score) <= 1e-9 and dist < best_dist):
                    best_score = score
                    best_ti = ti
                    best_dist = dist
            if best_ti >= 0 and best_score >= 0.45:
                mapping[si] = (best_ti, round(best_score, 3), "similarity")
                continue

        if same_count and len(s_norm) < 20 and len(dst_meta[si][0]) < 20:
            mapping[si] = (si, 0.5, "same_index_fallback")
            continue

        mapping[si] = (None, 0.0, "unmatched")

    return mapping


def migrate_pdf_annotations(
    source_pdf: Path,
    target_pdf: Path,
    backup_dir: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy user annotations from `source_pdf` onto matching pages of `target_pdf`.

    Uses exact text hash and Jaccard + SequenceMatcher similarity so inserted/shifted
    slides still receive the right highlights and notes. Creates a backup before writing.
    """
    src_path = Path(source_pdf)
    dst_path = Path(target_pdf)
    src_bytes = src_path.read_bytes()
    dst_bytes = dst_path.read_bytes()

    src_reader = PdfReader(io.BytesIO(src_bytes))
    dst_reader = PdfReader(io.BytesIO(dst_bytes))
    page_map = _match_source_pages(src_reader, dst_reader)

    matched_pages: list[dict[str, Any]] = []
    unmatched_pages: list[dict[str, Any]] = []
    source_annot_count = 0
    copied_count = 0
    skipped_duplicate_count = 0
    plan_by_target: dict[int, list[tuple[int, _ParsedAnnot]]] = {}

    for si, src_page in enumerate(src_reader.pages):
        src_annots = _parse_page_annotations(src_page)
        if not src_annots:
            continue
        source_annot_count += len(src_annots)
        ti, score, method = page_map.get(si, (None, 0.0, "unmatched"))
        if ti is None:
            unmatched_pages.append({"source_page": si + 1, "annot_count": len(src_annots)})
            continue

        dst_existing = _parse_page_annotations(dst_reader.pages[ti])
        existing_sigs = {(a.key, a.payload_hash) for a in dst_existing.values()}
        existing_contents = {
            _pdf_text(_resolve(ann_ref).get("/Contents")).strip()
            for ann_ref in (_resolve(dst_reader.pages[ti].get("/Annots")) or [])
            if isinstance(_resolve(ann_ref), DictionaryObject)
        }
        page_copied = 0
        for annot in src_annots.values():
            sig = (annot.key, annot.payload_hash)
            raw_src_annots = _resolve(src_page.get("/Annots")) or []
            src_obj = _resolve(raw_src_annots[annot.annot_index]) if annot.annot_index < len(raw_src_annots) else None
            src_contents = _pdf_text(src_obj.get("/Contents")).strip() if isinstance(src_obj, DictionaryObject) else ""
            if sig in existing_sigs:
                skipped_duplicate_count += 1
                continue
            if annot.key in dst_existing and src_contents and src_contents in existing_contents:
                skipped_duplicate_count += 1
                continue
            plan_by_target.setdefault(ti, []).append((si, annot))
            page_copied += 1
            copied_count += 1

        matched_pages.append(
            {
                "source_page": si + 1,
                "target_page": ti + 1,
                "score": score,
                "method": method,
                "annot_count": len(src_annots),
                "to_copy": page_copied,
            }
        )

    base_result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "source_annot_count": source_annot_count,
        "copied_count": copied_count,
        "skipped_duplicate_count": skipped_duplicate_count,
        "matched_pages": matched_pages,
        "unmatched_pages": unmatched_pages,
        "backup_path": None,
    }
    if dry_run or copied_count == 0:
        return base_result

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    snapshot_dir = Path(backup_dir) / stamp
    suffix = 1
    while snapshot_dir.exists():
        snapshot_dir = Path(backup_dir) / f"{stamp}_{suffix}"
        suffix += 1
    backup_path = snapshot_dir / f"{dst_path.stem or 'document'}.before-migrate.pdf"
    atomic_write_bytes(backup_path, dst_bytes)

    writer = PdfWriter(clone_from=dst_reader)
    for ti, items in plan_by_target.items():
        page = writer.pages[ti]
        existing_raw = _resolve(page.get("/Annots"))
        new_annots = list(existing_raw) if isinstance(existing_raw, ArrayObject) else []
        for si, annot in items:
            src_annots_raw = _resolve(src_reader.pages[si].get("/Annots"))
            if not isinstance(src_annots_raw, ArrayObject):
                continue
            _append_remote_annot(
                writer,
                page,
                src_annots_raw,
                new_annots,
                annot.annot_index,
                annot.popup_index,
            )
        if new_annots:
            page[NameObject("/Annots")] = ArrayObject(new_annots)

    out_buf = io.BytesIO()
    writer.write(out_buf)
    out_bytes = out_buf.getvalue()

    verify_reader = PdfReader(io.BytesIO(out_bytes))
    if len(verify_reader.pages) != len(dst_reader.pages):
        raise ValueError("Migrated PDF page count verification failed")

    atomic_write_bytes(dst_path, out_bytes)
    base_result["backup_path"] = str(backup_path)
    return base_result
