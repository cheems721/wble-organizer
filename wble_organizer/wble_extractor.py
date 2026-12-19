"""Authenticated incremental WBLE resource extractor with domain guard and local-edit safety."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from html import escape
import mimetypes
from pathlib import Path, PurePosixPath
import re
from typing import Callable
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

from wble_organizer.classifier import classify_resource, is_updated_sibling
from wble_organizer.models import Course, ExtractSummary, ManifestEntry, SessionExpiredError, WbleResource
from wble_organizer.past_paper import extract_course_codes, normalize_course_code
from wble_organizer.paths import (
    atomic_write_bytes,
    clamp_filename_for_root,
    ensure_study_path_within_root,
    ensure_within_root,
    is_symlink_or_junction,
    sanitize_filename,
    sha256_file,
)
from wble_organizer.wble_parser import is_logged_in_html, is_login_page_html, parse_course_page

WBLE_HOST = "ewble-sl.utar.edu.my"
_MAX_REDIRECT_HOPS = 5
_HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_ALLOWED_URI_SCHEMES = frozenset({"http", "https"})
_SAFE_HTML_URL_SCHEMES = frozenset({"http", "https", "mailto"})
_ACTIVE_HTML_TAGS = (
    "script, noscript, iframe, frame, frameset, object, embed, applet, "
    "base, meta, link, form, svg, math"
)
_HTML_URL_ATTRS = frozenset({"href", "src", "action", "formaction"})
_HTML_SCHEME_WS_RE = re.compile(r"[\x00-\x20]+")
_HTML_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" '
    "content=\"default-src 'none'; style-src 'unsafe-inline'; "
    "img-src https: data:; base-uri 'none'; form-action 'none';\">"
)

_MIME_EXT_OVERRIDES: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
}

_CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*([^;]+)", re.IGNORECASE)
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)

mimetypes.init()
_RECOGNIZED_EXTENSIONS: frozenset[str] = (
    frozenset(_MIME_EXT_OVERRIDES.values())
    | frozenset(ext.lower() for ext in mimetypes.types_map)
    | frozenset({".rar", ".7z", ".tar", ".gz", ".md", ".ipynb", ".webp", ".svg", ".m4a", ".wav"})
)


@dataclass
class _FetchResult:
    final_url: str
    response: httpx.Response | None = None
    external_url: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_date_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _emit_progress(on_progress: Callable[[str], None] | None, message: str) -> None:
    if on_progress is not None:
        on_progress(message)


def _content_type_of(resp: httpx.Response) -> str:
    return resp.headers.get("content-type", "").split(";")[0].strip().lower()


def _is_html_response(resp: httpx.Response) -> bool:
    return _content_type_of(resp) in _HTML_CONTENT_TYPES


def _conditional_headers_for(
    entry: ManifestEntry | None,
    library_root: Path,
    target_url: str,
) -> dict[str, str]:
    if entry is None or entry.deleted or entry.source_url != target_url:
        return {}
    local_path = ensure_study_path_within_root(library_root, entry.relative_path)
    if not local_path.exists():
        return {}
    headers: dict[str, str] = {}
    if entry.remote_etag:
        headers["If-None-Match"] = entry.remote_etag
    if entry.last_modified:
        headers["If-Modified-Since"] = entry.last_modified
    return headers


def _has_control_chars(value: str) -> bool:
    return any(ch in value for ch in ("\r", "\n", "\x00")) or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _check_wble_url_boundary(url: str) -> str | None:
    """Validate URL scheme/control chars, raise SessionExpiredError on login URLs, or return external URL."""
    if _has_control_chars(url):
        raise ValueError(f"Unsafe control characters in URL: {url!r}")
    parsed = urlparse(url)
    if "/login/index.php" in parsed.path.lower():
        if parsed.scheme.lower() in _ALLOWED_URI_SCHEMES:
            raise SessionExpiredError("WBLE session expired (redirected to login page).")
        raise ValueError(f"Unsupported URL scheme: {url!r}")
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_URI_SCHEMES:
        raise ValueError(f"Unsupported URL scheme: {url!r}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"URL missing host: {url!r}")
    if host == WBLE_HOST.lower():
        if scheme != "https":
            raise ValueError(f"Refusing insecure non-HTTPS WBLE URL: {url!r}")
        return None
    return url


def _fetch_with_redirect_guard(
    client: httpx.Client,
    url: str,
    headers: dict[str, str] | None = None,
) -> _FetchResult:
    """Follow up to 5 hops manually while enforcing WBLE host and login boundaries."""
    current_url = url
    for _ in range(_MAX_REDIRECT_HOPS + 1):
        external = _check_wble_url_boundary(current_url)
        if external is not None:
            return _FetchResult(final_url=external, response=None, external_url=external)

        resp = client.get(current_url, headers=headers or None, follow_redirects=False)
        if 300 <= resp.status_code < 400 and "location" in resp.headers:
            next_url = urljoin(current_url, resp.headers["location"].strip())
            external = _check_wble_url_boundary(next_url)
            if external is not None:
                return _FetchResult(final_url=external, response=resp, external_url=external)
            current_url = next_url
            headers = None
            continue
        return _FetchResult(final_url=current_url, response=resp)

    raise httpx.TooManyRedirects(f"Exceeded {_MAX_REDIRECT_HOPS} redirect hops for {url}")


def _parse_content_disposition_filename(header_val: str | None) -> str:
    if not header_val:
        return ""
    star_match = _CD_FILENAME_STAR_RE.search(header_val)
    if star_match:
        raw_star = star_match.group(1).strip().strip('"')
        if "''" in raw_star:
            _, _, encoded = raw_star.partition("''")
            raw_star = encoded
        candidate = PurePosixPath(unquote(raw_star).replace("\\", "/")).name
        if candidate:
            return candidate

    match = _CD_FILENAME_RE.search(header_val)
    if not match:
        return ""
    raw_name = (match.group(1) or match.group(2) or "").strip()
    return PurePosixPath(unquote(raw_name).replace("\\", "/")).name


def _url_basename(url: str) -> str:
    parsed = urlparse(url)
    path_name = PurePosixPath(unquote(parsed.path)).name
    if path_name and not path_name.lower().endswith(".php"):
        return path_name
    file_params = parse_qs(parsed.query).get("file")
    if file_params:
        param_name = PurePosixPath(unquote(file_params[0])).name
        if param_name and not param_name.lower().endswith(".php"):
            return param_name
    return ""


def _mime_extension(content_type: str) -> str:
    if not content_type:
        return ""
    if content_type in _MIME_EXT_OVERRIDES:
        return _MIME_EXT_OVERRIDES[content_type]
    guessed = mimetypes.guess_extension(content_type, strict=False)
    return guessed or ""


def _has_recognized_extension(name: str) -> bool:
    suffix = Path(name).suffix.lower()
    return bool(suffix) and suffix in _RECOGNIZED_EXTENSIONS


def _append_ext_if_missing(name: str, ext: str) -> str:
    if not ext:
        return name
    suffix = Path(name).suffix.lower()
    if suffix == ext.lower() or _has_recognized_extension(name):
        return name
    return f"{name}{ext}"


def _resolve_binary_filename(
    resp: httpx.Response,
    final_url: str,
    fallback_title: str,
    module_id: str,
) -> str:
    ext = _mime_extension(_content_type_of(resp))
    cd_name = _parse_content_disposition_filename(resp.headers.get("content-disposition"))
    if cd_name:
        return sanitize_filename(_append_ext_if_missing(cd_name, ext))

    url_name = _url_basename(final_url)
    if url_name:
        return sanitize_filename(_append_ext_if_missing(url_name, ext))

    base_title = fallback_title.strip() or f"resource_{module_id}"
    return sanitize_filename(_append_ext_if_missing(base_title, ext))


def _extract_embedded_urls(html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    raw_refs: list[str] = []

    for frame in soup.select("frame[src]"):
        src = str(frame.get("src") or "").strip()
        if src and "frameset=top" not in src.lower() and "logout.php" not in src.lower():
            raw_refs.append(src)

    for iframe in soup.select("iframe[src]"):
        src = str(iframe.get("src") or "").strip()
        if src:
            raw_refs.append(src)

    for obj in soup.select("object[data]"):
        data_ref = str(obj.get("data") or "").strip()
        if data_ref:
            raw_refs.append(data_ref)

    for anchor in soup.select("a[href]"):
        href = str(anchor.get("href") or "").strip()
        if href and "file.php" in href.lower():
            raw_refs.append(href)

    urls: list[str] = []
    seen: set[str] = set()
    for ref in raw_refs:
        resolved, _ = urldefrag(urljoin(base_url, ref))
        if resolved not in seen:
            seen.add(resolved)
            urls.append(resolved)
    return urls


def _clean_html_body(html: str, title: str) -> bytes:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select(_ACTIVE_HTML_TAGS):
        tag.decompose()

    container = soup.select_one(".generalbox") or soup.select_one("#content") or soup.body or soup
    if container in (soup.body, soup):
        for chrome in container.select("#header, #footer, .navbar"):
            chrome.decompose()
        for logout_link in container.select('a[href*="logout.php"]'):
            logout_link.decompose()

    for tag in list(container.find_all(True)):
        for attr_name in list(tag.attrs.keys()):
            lower_attr = attr_name.lower()
            if lower_attr.startswith("on"):
                del tag.attrs[attr_name]
                continue
            if lower_attr in _HTML_URL_ATTRS:
                raw_val = tag.attrs[attr_name]
                val_str = " ".join(raw_val) if isinstance(raw_val, list) else str(raw_val)
                scheme_check = _HTML_SCHEME_WS_RE.sub("", val_str)
                scheme = urlparse(scheme_check).scheme.lower()
                if scheme and scheme not in _SAFE_HTML_URL_SCHEMES:
                    del tag.attrs[attr_name]

    inner_html = container.decode_contents() if hasattr(container, "decode_contents") else str(container)
    doc = (
        "<!DOCTYPE html>\n"
        "<html>\n"
        "<head>\n"
        '  <meta charset="utf-8">\n'
        f"  {_HTML_CSP_META}\n"
        f"  <title>{escape(title or 'WBLE Resource')}</title>\n"
        "</head>\n"
        "<body>\n"
        f"{inner_html}\n"
        "</body>\n"
        "</html>\n"
    )
    return doc.encode("utf-8")


def _build_shortcut_payload(target_url: str) -> tuple[bytes, str]:
    if _has_control_chars(target_url):
        raise ValueError(f"Unsafe control characters in shortcut URL: {target_url!r}")
    parsed = urlparse(target_url)
    if parsed.scheme.lower() not in _ALLOWED_URI_SCHEMES or not parsed.hostname:
        raise ValueError(f"Unsupported shortcut URL scheme: {target_url!r}")
    content = f"[InternetShortcut]\nURL={target_url}\n".encode("utf-8")
    return content, ".url"


def _clamp_with_suffix(
    library_root: Path,
    parent_dir: Path,
    stem: str,
    tag: str,
    ext: str,
    fallback_counter: int | None = None,
    max_total_len: int = 235,
) -> str:
    candidate = f"{stem}{tag}{ext}"
    resolved_parent = ensure_within_root(library_root, parent_dir)
    allowed_len = max_total_len - (len(str(resolved_parent)) + 1)
    if len(candidate) <= allowed_len:
        return candidate
    reserved = len(tag) + len(ext)
    if allowed_len <= reserved:
        short_tag = f"_{fallback_counter}" if fallback_counter is not None else ""
        short_reserved = len(short_tag) + len(ext)
        if allowed_len > short_reserved:
            base = stem[: allowed_len - short_reserved].rstrip(" .") or "f"
            short_name = f"{base}{short_tag}{ext}"
        else:
            short_name = f"f{short_tag}{ext}"
        return sanitize_filename(short_name, max_len=max(len(short_name), 16))
    trimmed_stem = stem[: allowed_len - reserved].rstrip(" .") or "unnamed"[: max(1, allowed_len - reserved)]
    return f"{trimmed_stem}{tag}{ext}"


def _resolve_new_target_path(
    library_root: Path,
    course_folder: str,
    category: str,
    filename: str,
    module_id: str,
    entries: dict[str, ManifestEntry],
    key: str,
    folder_subdir: str = "",
) -> Path:
    resolved_root = Path(library_root).resolve()
    parent_parts = [course_folder, category]
    if folder_subdir:
        parent_parts.append(folder_subdir)
    parent_dir = ensure_study_path_within_root(resolved_root, Path(*parent_parts))

    active_claimed = {
        entry.relative_path.replace("\\", "/").lower()
        for other_key, entry in entries.items()
        if other_key != key and not entry.deleted
    }

    def _candidate_for(name: str) -> tuple[Path, str]:
        clamped = clamp_filename_for_root(resolved_root, parent_dir, name)
        cand = ensure_study_path_within_root(resolved_root, parent_dir / clamped)
        return cand, cand.relative_to(resolved_root).as_posix()

    target, rel_posix = _candidate_for(filename)
    if not target.exists() and rel_posix.lower() not in active_claimed:
        return target

    base_path = Path(filename)
    for counter in range(1, 10_000):
        tag = f" (m{module_id})" if counter == 1 else f" (m{module_id} {counter})"
        candidate_name = _clamp_with_suffix(
            resolved_root,
            parent_dir,
            base_path.stem,
            tag,
            base_path.suffix,
            fallback_counter=counter,
        )
        target = ensure_study_path_within_root(resolved_root, parent_dir / candidate_name)
        rel_posix = target.relative_to(resolved_root).as_posix()
        if not target.exists() and rel_posix.lower() not in active_claimed:
            return target
    raise RuntimeError(f"Could not allocate unique filename for {filename}")


def _resolve_conflict_path(local_path: Path, library_root: Path, remote_sha: str) -> tuple[Path, bool]:
    """Return `(conflict_path, already_present_with_same_hash)` for a locally edited file."""
    date_tag = _today_date_str()
    base_tag = f" (WBLE Updated {date_tag})"
    base_name = _clamp_with_suffix(library_root, local_path.parent, local_path.stem, base_tag, local_path.suffix)
    clamped_stem = base_name[: len(base_name) - len(base_tag) - len(local_path.suffix)] if base_name.endswith(f"{base_tag}{local_path.suffix}") else local_path.stem

    if local_path.parent.is_dir():
        prefixes = (f"{local_path.stem} (WBLE Updated ",)
        if clamped_stem != local_path.stem:
            prefixes = (f"{local_path.stem} (WBLE Updated ", f"{clamped_stem} (WBLE Updated ")
        expected_suffix = f"){local_path.suffix}"
        for sibling in sorted(local_path.parent.iterdir(), key=lambda p: p.name):
            if (
                sibling.name.startswith(prefixes)
                and sibling.name.endswith(expected_suffix)
                and not is_symlink_or_junction(sibling)
                and sibling.is_file()
                and sha256_file(sibling) == remote_sha
            ):
                return sibling, True

    candidate = ensure_study_path_within_root(library_root, local_path.with_name(base_name))
    if not candidate.exists():
        return candidate, False
    if sha256_file(candidate) == remote_sha:
        return candidate, True

    for index in range(2, 10_000):
        tag_n = f" (WBLE Updated {date_tag} {index})"
        numbered_name = _clamp_with_suffix(
            library_root,
            local_path.parent,
            local_path.stem,
            tag_n,
            local_path.suffix,
            fallback_counter=index,
        )
        numbered = ensure_study_path_within_root(library_root, local_path.with_name(numbered_name))
        if not numbered.exists():
            return numbered, False
        if sha256_file(numbered) == remote_sha:
            return numbered, True
    raise RuntimeError(f"Could not allocate unique conflict filename for {local_path.name}")


def _store_resource_bytes(
    library_root: Path,
    course: Course,
    course_folder: str,
    resource: WbleResource,
    key: str,
    sub_path: str,
    source_url: str,
    data: bytes,
    filename: str,
    category: str,
    confidence: str,
    remote_etag: str | None,
    last_modified: str | None,
    updated_sibling: bool,
    entries: dict[str, ManifestEntry],
    summary: ExtractSummary,
    folder_subdir: str = "",
) -> None:
    remote_sha = _sha256_bytes(data)
    now_iso = _utc_now_iso()
    existing = entries.get(key)

    if existing is not None:
        if existing.deleted:
            summary.skipped += 1
            return

        local_path = ensure_study_path_within_root(library_root, existing.relative_path)
        if local_path.exists():
            if remote_sha == existing.original_sha256:
                if remote_etag is not None:
                    existing.remote_etag = remote_etag
                if last_modified is not None:
                    existing.last_modified = last_modified
                summary.skipped += 1
                return

            if sha256_file(local_path) == existing.original_sha256:
                atomic_write_bytes(local_path, data)
                existing.original_sha256 = remote_sha
                existing.source_url = source_url
                existing.remote_etag = remote_etag
                existing.last_modified = last_modified
                existing.updated_at = now_iso
                existing.updated_badge = True
                summary.updated_replaced += 1
                return

            conflict_path, already_saved = _resolve_conflict_path(local_path, library_root, remote_sha)
            if remote_etag is not None:
                existing.remote_etag = remote_etag
            if last_modified is not None:
                existing.last_modified = last_modified
            if already_saved:
                summary.skipped += 1
                return
            atomic_write_bytes(conflict_path, data)
            existing.updated_at = now_iso
            existing.updated_badge = True
            summary.updated_conflicts += 1
            summary.new_files.append(conflict_path.relative_to(library_root).as_posix())
            return

        atomic_write_bytes(local_path, data)
        existing.original_sha256 = remote_sha
        existing.source_url = source_url
        existing.remote_etag = remote_etag
        existing.last_modified = last_modified
        existing.updated_at = now_iso
        summary.downloaded += 1
        summary.new_files.append(local_path.relative_to(library_root).as_posix())
        return

    target = _resolve_new_target_path(
        library_root,
        course_folder,
        category,
        filename,
        resource.module_id,
        entries,
        key,
        folder_subdir=folder_subdir,
    )
    atomic_write_bytes(target, data)
    rel_posix = target.relative_to(library_root).as_posix()
    entries[key] = ManifestEntry(
        key=key,
        module_id=resource.module_id,
        sub_path=sub_path,
        course_id=course.course_id,
        title=resource.title,
        source_url=source_url,
        remote_etag=remote_etag,
        last_modified=last_modified,
        original_sha256=remote_sha,
        category=category,
        relative_path=rel_posix,
        confidence=confidence,
        user_moved=False,
        deleted=False,
        deleted_at=None,
        updated_at=now_iso,
        updated_badge=updated_sibling,
    )
    summary.downloaded += 1
    summary.new_files.append(rel_posix)


def _store_fetch_leaf(
    client: httpx.Client,
    library_root: Path,
    course: Course,
    course_folder: str,
    resource: WbleResource,
    target_url: str,
    sub_path: str,
    neighbor_categories: list[str],
    updated_sibling: bool,
    entries: dict[str, ManifestEntry],
    summary: ExtractSummary,
    folder_subdir: str = "",
    prefetched: _FetchResult | None = None,
) -> None:
    key = ManifestEntry.make_key(resource.module_id, sub_path)
    existing = entries.get(key)
    if existing is not None and existing.deleted:
        summary.skipped += 1
        return

    if prefetched is None:
        cond_headers = _conditional_headers_for(existing, library_root, target_url)
        fetch = _fetch_with_redirect_guard(client, target_url, headers=cond_headers)
    else:
        fetch = prefetched

    if fetch.external_url is not None:
        payload, ext = _build_shortcut_payload(fetch.external_url)
        base_name = Path(sub_path).stem if sub_path else (resource.title.strip() or f"resource_{resource.module_id}")
        filename = sanitize_filename(f"{base_name}{ext}")
        category, confidence = classify_resource(resource, filename=filename, neighbor_categories=neighbor_categories)
        _store_resource_bytes(
            library_root=library_root,
            course=course,
            course_folder=course_folder,
            resource=resource,
            key=key,
            sub_path=sub_path,
            source_url=fetch.external_url,
            data=payload,
            filename=filename,
            category=category,
            confidence=confidence,
            remote_etag=None,
            last_modified=None,
            updated_sibling=updated_sibling,
            entries=entries,
            summary=summary,
            folder_subdir=folder_subdir,
        )
        return

    resp = fetch.response
    assert resp is not None
    if resp.status_code == 304:
        summary.skipped += 1
        return
    if resp.status_code >= 400:
        summary.warnings.append(f"HTTP {resp.status_code} fetching {target_url}")
        return

    if _is_html_response(resp):
        if is_login_page_html(resp.text):
            raise SessionExpiredError("WBLE session expired while fetching resource.")
        payload = _clean_html_body(resp.text, resource.title)
        base_name = Path(sub_path).stem if sub_path else (resource.title.strip() or f"resource_{resource.module_id}")
        filename = sanitize_filename(f"{base_name}.html")
        _store_resource_bytes(
            library_root=library_root,
            course=course,
            course_folder=course_folder,
            resource=resource,
            key=key,
            sub_path=sub_path,
            source_url=fetch.final_url,
            data=payload,
            filename=filename,
            category="Others",
            confidence="high",
            remote_etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"),
            updated_sibling=updated_sibling,
            entries=entries,
            summary=summary,
            folder_subdir=folder_subdir,
        )
        return

    fallback_title = Path(sub_path).stem if sub_path else resource.title
    filename = _resolve_binary_filename(resp, fetch.final_url, fallback_title, resource.module_id)
    category, confidence = classify_resource(resource, filename=filename, neighbor_categories=neighbor_categories)
    _store_resource_bytes(
        library_root=library_root,
        course=course,
        course_folder=course_folder,
        resource=resource,
        key=key,
        sub_path=sub_path,
        source_url=fetch.final_url,
        data=resp.content,
        filename=filename,
        category=category,
        confidence=confidence,
        remote_etag=resp.headers.get("etag"),
        last_modified=resp.headers.get("last-modified"),
        updated_sibling=updated_sibling,
        entries=entries,
        summary=summary,
        folder_subdir=folder_subdir,
    )


def _allocate_sub_path(embedded_url: str, index: int, used_sub_paths: set[str]) -> str:
    base = _url_basename(embedded_url) or f"file_{index}"
    sanitized = sanitize_filename(base)
    if sanitized not in used_sub_paths:
        used_sub_paths.add(sanitized)
        return sanitized

    stem = Path(sanitized).stem
    ext = Path(sanitized).suffix
    counter = 2
    while True:
        candidate = sanitize_filename(f"{stem} ({counter}){ext}")
        if candidate not in used_sub_paths:
            used_sub_paths.add(candidate)
            return candidate
        counter += 1


def _should_skip_by_cohort(course: Course, title: str) -> tuple[bool, str | None]:
    """Return `(True, reason)` when `title` belongs exclusively to another cohort code."""
    pref_raw = str(getattr(course, "preferred_code", "") or "").strip()
    if not pref_raw:
        return False, None
    try:
        pref = normalize_course_code(pref_raw)
    except ValueError:
        return False, None
    course_codes = set(extract_course_codes(course.raw_title))
    other_codes = {code for code in course_codes if code != pref}
    if not other_codes:
        return False, None
    title_codes = set(extract_course_codes(title))
    foreign = title_codes & other_codes
    if foreign and pref not in title_codes:
        return True, f"Skipped other cohort ({', '.join(sorted(foreign))}): {title}"
    return False, None


def extract_course(
    client: httpx.Client,
    course: Course,
    library_root: Path,
    entries: dict[str, ManifestEntry],
    on_progress: Callable[[str], None] | None = None,
    *,
    out_intel: dict[str, dict] | None = None,
) -> ExtractSummary:
    """Incrementally extract all resources for a WBLE course into `library_root`."""
    resolved_root = Path(library_root).resolve()
    course_folder = sanitize_filename(course.folder_name or course.raw_title, max_len=80)
    summary = ExtractSummary(course_id=course.course_id, downloaded=0, skipped=0, updated_replaced=0, updated_conflicts=0)

    course_url = f"https://{WBLE_HOST}/course/view.php?id={course.course_id}"
    _emit_progress(on_progress, f"Fetching course {course_folder}...")
    course_fetch = _fetch_with_redirect_guard(client, course_url)
    if course_fetch.external_url is not None or course_fetch.response is None:
        raise SessionExpiredError("WBLE session expired while loading course page.")
    course_fetch.response.raise_for_status()
    if not is_logged_in_html(course_fetch.response.text):
        raise SessionExpiredError("WBLE session expired while loading course page.")

    course_html = course_fetch.response.text
    if out_intel is not None:
        from wble_organizer.study_tools import parse_course_intel

        out_intel[course.course_id] = parse_course_intel(
            course_html,
            course.course_id,
            course_folder,
            course.raw_title,
        )

    resources = parse_course_page(course_html, course.course_id, base_url=f"https://{WBLE_HOST}")
    intrinsic_cats = {res.module_id: classify_resource(res) for res in resources}

    existing_titles: list[str] = [
        entry.title
        for entry in entries.values()
        if entry.course_id == course.course_id and not entry.deleted and entry.title
    ]
    for res in resources:
        if res.title and res.title not in existing_titles:
            existing_titles.append(res.title)

    for res in resources:
        direct_key = ManifestEntry.make_key(res.module_id, "")
        direct_entry = entries.get(direct_key)
        if direct_entry is not None and direct_entry.deleted:
            summary.skipped += 1
            continue

        skip_cohort, skip_reason = _should_skip_by_cohort(course, res.title)
        if skip_cohort:
            summary.skipped += 1
            if skip_reason:
                _emit_progress(on_progress, skip_reason)
            continue

        _emit_progress(on_progress, f"Processing {res.title or res.module_id}...")
        neighbor_cats = [
            intrinsic_cats[other.module_id][0]
            for other in resources
            if other.module_id != res.module_id
            and other.section_index == res.section_index
            and intrinsic_cats[other.module_id][1] == "high"
            and intrinsic_cats[other.module_id][0] != "Others"
        ]
        updated_sibling = is_updated_sibling(res.title, existing_titles)
        if res.title and res.title not in existing_titles:
            existing_titles.append(res.title)

        cond_headers = _conditional_headers_for(direct_entry, resolved_root, res.url)
        try:
            fetch = _fetch_with_redirect_guard(client, res.url, headers=cond_headers)
        except (httpx.TooManyRedirects, ValueError) as exc:
            summary.warnings.append(str(exc))
            continue

        if fetch.external_url is None and fetch.response is not None and fetch.response.status_code >= 400:
            summary.warnings.append(f"HTTP {fetch.response.status_code} fetching {res.url}")
            continue

        if (
            fetch.external_url is not None
            or fetch.response is None
            or fetch.response.status_code == 304
            or not _is_html_response(fetch.response)
        ):
            try:
                _store_fetch_leaf(
                    client=client,
                    library_root=resolved_root,
                    course=course,
                    course_folder=course_folder,
                    resource=res,
                    target_url=res.url,
                    sub_path="",
                    neighbor_categories=neighbor_cats,
                    updated_sibling=updated_sibling,
                    entries=entries,
                    summary=summary,
                    prefetched=fetch,
                )
            except (httpx.TooManyRedirects, ValueError) as exc:
                summary.warnings.append(str(exc))
            continue

        if is_login_page_html(fetch.response.text):
            raise SessionExpiredError("WBLE session expired while fetching resource page.")

        try:
            embedded_urls = _extract_embedded_urls(fetch.response.text, fetch.final_url)
        except ValueError as exc:
            summary.warnings.append(str(exc))
            continue

        if not embedded_urls:
            try:
                _store_fetch_leaf(
                    client=client,
                    library_root=resolved_root,
                    course=course,
                    course_folder=course_folder,
                    resource=res,
                    target_url=res.url,
                    sub_path="",
                    neighbor_categories=neighbor_cats,
                    updated_sibling=updated_sibling,
                    entries=entries,
                    summary=summary,
                    prefetched=fetch,
                )
            except (httpx.TooManyRedirects, ValueError) as exc:
                summary.warnings.append(str(exc))
            continue

        if len(embedded_urls) == 1:
            try:
                _store_fetch_leaf(
                    client=client,
                    library_root=resolved_root,
                    course=course,
                    course_folder=course_folder,
                    resource=res,
                    target_url=embedded_urls[0],
                    sub_path="",
                    neighbor_categories=neighbor_cats,
                    updated_sibling=updated_sibling,
                    entries=entries,
                    summary=summary,
                )
            except (httpx.TooManyRedirects, ValueError) as exc:
                summary.warnings.append(str(exc))
            continue

        folder_subdir = sanitize_filename(res.title.strip() or f"folder_{res.module_id}")
        used_sub_paths: set[str] = set()
        for idx, sub_url in enumerate(embedded_urls, start=1):
            sub_path = _allocate_sub_path(sub_url, idx, used_sub_paths)
            try:
                _store_fetch_leaf(
                    client=client,
                    library_root=resolved_root,
                    course=course,
                    course_folder=course_folder,
                    resource=res,
                    target_url=sub_url,
                    sub_path=sub_path,
                    neighbor_categories=neighbor_cats,
                    updated_sibling=updated_sibling,
                    entries=entries,
                    summary=summary,
                    folder_subdir=folder_subdir,
                )
            except (httpx.TooManyRedirects, ValueError) as exc:
                summary.warnings.append(str(exc))

    _emit_progress(on_progress, f"Finished {course_folder}")
    return summary
