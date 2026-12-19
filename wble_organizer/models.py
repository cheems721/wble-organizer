"""Core domain models, constants, and exceptions for WBLE Organizer."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CATEGORIES: tuple[str, ...] = (
    "Lecture",
    "Tutorial",
    "Practical",
    "Assignment",
    "Test",
    "Others",
)

PAST_YEAR_CATEGORY = "Past Year Papers"


class SessionExpiredError(Exception):
    """Raised when the WBLE Moodle session has expired or redirected to login."""


class FileLockedError(Exception):
    """Raised when a target file cannot be modified because it is locked (e.g. open in Edge)."""

    def __init__(self, path: Path | str, message: str | None = None) -> None:
        self.path = Path(path)
        super().__init__(message or f"File is locked or inaccessible: {self.path}")


class _DictMixin:
    """Shared serialization helper for flat dataclasses."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)  # type: ignore[arg-type]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Any:
        return cls(**data)


@dataclass
class Course(_DictMixin):
    course_id: str
    raw_title: str
    folder_name: str
    enabled: bool
    preferred_code: str = ""


@dataclass
class PastYearPaper(_DictMixin):
    file_id: str
    course_code: str
    course_title: str
    exam_session: str
    mode: str
    size_label: str
    fname: str
    download_url: str
    raw_label: str


@dataclass
class WbleResource(_DictMixin):
    module_id: str
    course_id: str
    title: str
    url: str
    icon_name: str
    type_hint: str
    section_index: int
    section_label: str


@dataclass
class ManifestEntry(_DictMixin):
    key: str
    module_id: str
    sub_path: str
    course_id: str
    title: str
    source_url: str
    remote_etag: str | None
    last_modified: str | None
    original_sha256: str
    category: str
    relative_path: str
    confidence: str
    user_moved: bool
    deleted: bool
    deleted_at: str | None
    updated_at: str
    updated_badge: bool = False

    @staticmethod
    def make_key(module_id: str, sub_path: str = "") -> str:
        return f"{module_id}::{sub_path}"


@dataclass
class LibraryFile(_DictMixin):
    relative_path: str
    course_folder: str
    category: str
    filename: str
    is_wble: bool
    manifest_key: str | None
    confidence: str | None
    updated_badge: bool
    size_bytes: int


@dataclass
class ExtractSummary(_DictMixin):
    course_id: str
    downloaded: int
    skipped: int
    updated_replaced: int
    updated_conflicts: int
    new_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class AnnotationConflict(_DictMixin):
    conflict_id: str
    page_index: int
    kind: str  # "overlap" | "edit" | "delete_edit"
    subtype: str
    local_summary: str
    remote_summary: str
    default_choice: str


@dataclass
class PdfMergeResult(_DictMixin):
    base_diverged: bool
    auto_merged_count: int
    conflicts: list[AnnotationConflict] = field(default_factory=list)
    merged_page_annots: dict[int, list[dict]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PdfMergeResult:
        conflicts = [
            c if isinstance(c, AnnotationConflict) else AnnotationConflict.from_dict(c)
            for c in data.get("conflicts", [])
        ]
        raw_annots = data.get("merged_page_annots", {})
        merged_page_annots = {int(k): list(v) for k, v in raw_annots.items()}
        return cls(
            base_diverged=bool(data["base_diverged"]),
            auto_merged_count=int(data["auto_merged_count"]),
            conflicts=conflicts,
            merged_page_annots=merged_page_annots,
        )


@dataclass
class SyncConflict(_DictMixin):
    path: str
    kind: str  # "pdf_annotation" | "pdf_base_diverged" | "delete_edit" | "binary"
    message: str
    pdf_result: PdfMergeResult | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SyncConflict:
        raw_pdf = data.get("pdf_result")
        pdf_result = (
            raw_pdf
            if isinstance(raw_pdf, PdfMergeResult) or raw_pdf is None
            else PdfMergeResult.from_dict(raw_pdf)
        )
        return cls(
            path=data["path"],
            kind=data["kind"],
            message=data["message"],
            pdf_result=pdf_result,
        )


@dataclass
class SyncResult(_DictMixin):
    committed: bool
    pushed: bool
    offline: bool
    auto_merged_pdfs: list[str] = field(default_factory=list)
    conflicts: list[SyncConflict] = field(default_factory=list)
    oversized_warnings: list[str] = field(default_factory=list)
    message: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SyncResult:
        conflicts = [
            c if isinstance(c, SyncConflict) else SyncConflict.from_dict(c)
            for c in data.get("conflicts", [])
        ]
        return cls(
            committed=bool(data["committed"]),
            pushed=bool(data["pushed"]),
            offline=bool(data["offline"]),
            auto_merged_pdfs=list(data.get("auto_merged_pdfs", [])),
            conflicts=conflicts,
            oversized_warnings=list(data.get("oversized_warnings", [])),
            message=data.get("message", ""),
        )


@dataclass
class HistoryCommit(_DictMixin):
    sha: str
    timestamp: str
    message: str
    files: list[str] = field(default_factory=list)
