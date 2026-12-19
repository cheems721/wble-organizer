"""WebView2 interactive UTAR WBLE authentication and httpx session bridge."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import http.cookiejar
from http.cookies import SimpleCookie
import json
from pathlib import Path
import threading
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx
import webview

from wble_organizer.models import SessionExpiredError
from wble_organizer.past_paper import (
    PAST_PAPER_INDEX_URL,
    PORTAL_HOME_URL,
    PORTAL_HOST,
    is_portal_logged_in_html,
)
from wble_organizer.paths import atomic_write_bytes
from wble_organizer.wble_extractor import WBLE_HOST
from wble_organizer.wble_parser import is_logged_in_html, parse_enrolled_courses

WBLE_LOGIN_URL = "https://ewble-sl.utar.edu.my/login/index.php"
WBLE_HOME_URL = "https://ewble-sl.utar.edu.my/"

_ALLOWED_COOKIE_ROOT_DOMAIN = "utar.edu.my"
_MAX_SESSION_REDIRECT_HOPS = 3
_LOGIN_DOM_CHECK_JS = (
    "Boolean("
    "document.querySelector('a[href*=\"logout.php\"]') && "
    "!document.querySelector('form#login, form[action*=\"login/index.php\"] input[type=\"password\"]')"
    ")"
)
_PORTAL_DOM_CHECK_JS = (
    "(function() {"
    "  function hasLogout(doc) {"
    "    if (!doc) return false;"
    "    if (doc.querySelector('input[type=\"password\"], input[name=\"otp\"]')) return false;"
    "    return Boolean(doc.querySelector('a[href*=\"intranetLogout.jsp\"], [onclick*=\"intranetLogout.jsp\"]'));"
    "  }"
    "  if (hasLogout(document)) return true;"
    "  var frames = document.querySelectorAll('frame, iframe');"
    "  for (var i = 0; i < frames.length; i++) {"
    "    try { if (hasLogout(frames[i].contentDocument)) return true; } catch (_e) {}"
    "  }"
    "  return false;"
    "})()"
)

__all__ = [
    "PORTAL_HOME_URL",
    "WBLE_HOME_URL",
    "WBLE_LOGIN_URL",
    "build_authenticated_client",
    "build_portal_client",
    "check_portal_session_alive",
    "check_session_alive",
    "clear_cached_session",
    "cookies_from_webview",
    "js_fetch_resource_bytes",
    "load_cached_session",
    "open_child_combined_login_window",
    "open_child_portal_login_window",
    "open_child_wble_login_window",
    "open_wble_login_window",
    "parse_enrolled_courses",
    "save_cached_session",
]


def _is_allowed_cookie_domain(raw_domain: str, target_host: str | None = None) -> bool:
    domain = raw_domain.strip().lower().lstrip(".")
    if not domain:
        return False
    allowed_utar = (
        domain == WBLE_HOST.lower()
        or domain == _ALLOWED_COOKIE_ROOT_DOMAIN
        or domain.endswith(f".{_ALLOWED_COOKIE_ROOT_DOMAIN}")
    )
    if not allowed_utar:
        return False
    if target_host is None:
        return True
    target = target_host.strip().lower().lstrip(".")
    return domain == target or target.endswith(f".{domain}")


def cookies_from_webview(
    raw_cookies: list[Any],
    *,
    target_host: str | None = None,
) -> dict[str, str]:
    """Normalize pywebview cookie objects, scoped to UTAR (and optionally a specific `target_host`)."""
    cookies: dict[str, str] = {}
    for item in raw_cookies or []:
        if isinstance(item, SimpleCookie):
            for name, morsel in item.items():
                if _is_allowed_cookie_domain(str(morsel["domain"] or ""), target_host=target_host):
                    cookies[name] = str(morsel.value)
        elif isinstance(item, dict):
            domain = str(item.get("domain") or "")
            name = str(item.get("name") or "")
            if name and _is_allowed_cookie_domain(domain, target_host=target_host):
                cookies[name] = str(item.get("value") or "")
    return cookies


# ---------------------------------------------------------------------------
# Windows DPAPI per-user session cookie cache (never stores passwords/2FA)
# ---------------------------------------------------------------------------

_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(data: bytes) -> bytes:
    if not hasattr(ctypes, "windll"):
        raise OSError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _DATA_BLOB(len(data), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("CryptProtectData failed.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    if not hasattr(ctypes, "windll"):
        raise OSError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(blob, len(blob))
    in_blob = _DATA_BLOB(len(blob), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("CryptUnprotectData failed.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _read_session_cache_dict(cache_path: Path) -> dict[str, Any]:
    path = Path(cache_path)
    if not path.is_file():
        return {}
    try:
        encrypted = path.read_bytes()
        if not encrypted:
            return {}
        plaintext = _dpapi_unprotect(encrypted)
        parsed = json.loads(plaintext.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _write_session_cache_dict(cache_path: Path, data: dict[str, Any]) -> None:
    path = Path(cache_path)
    if not data:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        return
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    encrypted = _dpapi_protect(raw)
    atomic_write_bytes(path, encrypted)


def load_cached_session(cache_path: Path, service: str) -> tuple[dict[str, str], str] | None:
    """Load DPAPI-encrypted `(cookies, user_agent)` for `service` (`'wble'` or `'portal'`)."""
    entry = _read_session_cache_dict(cache_path).get(service)
    if not isinstance(entry, dict):
        return None
    raw_cookies = entry.get("cookies")
    if not isinstance(raw_cookies, dict) or not raw_cookies:
        return None
    cookies = {str(k): str(v) for k, v in raw_cookies.items() if str(k).strip()}
    if not cookies:
        return None
    return cookies, str(entry.get("user_agent") or "")


def save_cached_session(
    cache_path: Path,
    service: str,
    cookies: dict[str, str],
    user_agent: str,
) -> None:
    """Persist `(cookies, user_agent)` for `service` encrypted under the current Windows user via DPAPI."""
    if not cookies:
        return
    data = _read_session_cache_dict(cache_path)
    data[service] = {"cookies": {str(k): str(v) for k, v in cookies.items()}, "user_agent": str(user_agent or "")}
    _write_session_cache_dict(cache_path, data)


def clear_cached_session(cache_path: Path, service: str) -> None:
    """Remove a cached session entry for `service` (`'wble'` or `'portal'`)."""
    data = _read_session_cache_dict(cache_path)
    if service in data:
        data.pop(service, None)
        _write_session_cache_dict(cache_path, data)


def _build_scoped_client(
    host: str,
    cookies: dict[str, str],
    user_agent: str,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    jar = httpx.Cookies()
    for name, value in cookies.items():
        jar.jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=host,
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )
    headers = {"User-Agent": user_agent} if user_agent else {}
    return httpx.Client(
        cookies=jar,
        headers=headers,
        follow_redirects=False,
        timeout=30.0,
        transport=transport,
    )


def build_authenticated_client(
    cookies: dict[str, str],
    user_agent: str,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Create an httpx.Client with WBLE-scoped HTTPS-only session cookies and browser User-Agent."""
    return _build_scoped_client(WBLE_HOST, cookies, user_agent, transport=transport)


def build_portal_client(
    cookies: dict[str, str],
    user_agent: str,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Create an httpx.Client with UTAR Student Intranet HTTPS-only session cookies."""
    return _build_scoped_client(PORTAL_HOST, cookies, user_agent, transport=transport)


def check_session_alive(client: httpx.Client) -> bool:
    """Return True when the client still has an active logged-in WBLE session."""
    current_url = WBLE_HOME_URL
    for _ in range(_MAX_SESSION_REDIRECT_HOPS + 1):
        parsed = urlparse(current_url)
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != WBLE_HOST.lower():
            return False
        if "/login/index.php" in parsed.path.lower():
            return False

        try:
            resp = client.get(current_url, follow_redirects=False)
        except httpx.HTTPError:
            return False

        if 300 <= resp.status_code < 400 and "location" in resp.headers:
            current_url = urljoin(current_url, resp.headers["location"].strip())
            continue

        if resp.status_code >= 400:
            return False
        if "/login/index.php" in resp.url.path.lower():
            return False
        return is_logged_in_html(resp.text)

    return False


def check_portal_session_alive(client: httpx.Client) -> bool:
    """Return True when the client still has an active UTAR Student Intranet session."""
    current_url = PAST_PAPER_INDEX_URL
    for _ in range(_MAX_SESSION_REDIRECT_HOPS + 1):
        parsed = urlparse(current_url)
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != PORTAL_HOST.lower():
            return False
        if "login" in parsed.path.lower() and "intranetlogout" not in parsed.path.lower():
            return False
        try:
            resp = client.get(current_url, follow_redirects=False)
        except httpx.HTTPError:
            return False
        if 300 <= resp.status_code < 400 and "location" in resp.headers:
            current_url = urljoin(current_url, resp.headers["location"].strip())
            continue
        if resp.status_code >= 400:
            return False
        return is_portal_logged_in_html(resp.content.decode("windows-1252", errors="replace"))
    return False


def js_fetch_resource_bytes(window: Any, url: str, timeout: float = 30.0) -> bytes:
    """Fallback helper that fetches an HTTPS WBLE URL inside WebView2 using credentials='include'."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != WBLE_HOST.lower():
        raise ValueError(f"Refusing WebView2 JS fetch outside https://{WBLE_HOST}: {url}")

    url_literal = json.dumps(url)
    expected_origin = json.dumps(f"https://{WBLE_HOST.lower()}")
    script = (
        "(async function() {\n"
        "  try {\n"
        f"    const resp = await fetch({url_literal}, {{ credentials: 'include' }});\n"
        "    const finalUrl = resp.url || '';\n"
        "    let originOk = false;\n"
        "    try {\n"
        f"      originOk = new URL(finalUrl).origin.toLowerCase() === {expected_origin};\n"
        "    } catch (_e) {\n"
        "      originOk = false;\n"
        "    }\n"
        "    if (!originOk) {\n"
        "      return { ok: false, status: resp.status, url: finalUrl, error: 'Refusing cross-origin redirect' };\n"
        "    }\n"
        "    if (!resp.ok) {\n"
        "      return { ok: false, status: resp.status, url: finalUrl, error: 'HTTP ' + resp.status };\n"
        "    }\n"
        "    const buf = await resp.arrayBuffer();\n"
        "    const bytes = new Uint8Array(buf);\n"
        "    const chunkSize = 0x8000;\n"
        "    const parts = [];\n"
        "    for (let i = 0; i < bytes.length; i += chunkSize) {\n"
        "      parts.push(String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize)));\n"
        "    }\n"
        "    return { ok: true, url: finalUrl, b64: btoa(parts.join('')) };\n"
        "  } catch (err) {\n"
        "    return { ok: false, url: '', error: String(err) };\n"
        "  }\n"
        "})()"
    )

    done = threading.Event()
    holder: dict[str, Any] = {}

    def _on_result(value: Any) -> None:
        holder["result"] = value
        done.set()

    immediate = window.evaluate_js(script, _on_result)
    if not done.is_set() and isinstance(immediate, dict):
        holder["result"] = immediate
        done.set()

    if not done.wait(timeout):
        raise TimeoutError(f"Timed out waiting for WebView2 fetch of {url}")

    payload = holder.get("result")
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected WebView2 fetch payload: {payload!r}")

    final_url = str(payload.get("url") or "")
    if final_url:
        final_parsed = urlparse(final_url)
        if "/login/index.php" in final_parsed.path.lower():
            raise SessionExpiredError("WBLE session expired during WebView2 resource fetch.")
        if final_parsed.scheme.lower() != "https" or (final_parsed.hostname or "").lower() != WBLE_HOST.lower():
            raise ValueError(f"WebView2 JS fetch redirected outside https://{WBLE_HOST}: {final_url}")

    if not payload.get("ok"):
        raise RuntimeError(str(payload.get("error") or f"WebView2 fetch failed for {url}"))

    return base64.b64decode(str(payload.get("b64") or ""))


def _create_login_window_and_poller(
    on_authenticated: Callable[[dict[str, str], str], None],
    poll_interval_seconds: float,
    *,
    title: str = "WBLE Organizer - UTAR Login",
    start_url: str = WBLE_LOGIN_URL,
    target_host: str = WBLE_HOST,
    dom_check_js: str = _LOGIN_DOM_CHECK_JS,
    excluded_path_substring: str = "/login/index.php",
) -> tuple[threading.Event, threading.Event, list[BaseException], Callable[[], None]]:
    closed = threading.Event()
    authenticated = threading.Event()
    auth_errors: list[BaseException] = []

    window = webview.create_window(
        title,
        start_url,
        width=1024,
        height=768,
    )
    if window is None:
        raise RuntimeError(f"Failed to create WebView2 login window for {target_host}.")

    def _mark_closed(*_args: Any) -> None:
        closed.set()

    window.events.closed += _mark_closed

    def _poll_until_authenticated() -> None:
        try:
            while not closed.is_set():
                if not window.events.loaded.is_set():
                    closed.wait(min(poll_interval_seconds, 0.25))
                    continue

                matched_auth: tuple[dict[str, str], str] | None = None
                try:
                    current_url = window.get_current_url() or ""
                    parsed = urlparse(current_url)
                    on_target_host = (
                        parsed.scheme.lower() == "https"
                        and (parsed.hostname or "").lower() == target_host.lower()
                    )
                    off_login_page = (
                        not excluded_path_substring
                        or excluded_path_substring not in parsed.path.lower()
                    )
                    if on_target_host and off_login_page and bool(window.evaluate_js(dom_check_js)):
                        cookies = cookies_from_webview(window.get_cookies(), target_host=target_host)
                        user_agent = str(window.evaluate_js("navigator.userAgent") or "")
                        matched_auth = (cookies, user_agent)
                except Exception:
                    # Navigation transitions can momentarily invalidate DOM/JS queries; retry next tick.
                    if closed.is_set():
                        return

                if matched_auth is not None:
                    cookies, user_agent = matched_auth
                    try:
                        on_authenticated(cookies, user_agent)
                        authenticated.set()
                    except BaseException as exc:
                        auth_errors.append(exc)
                    finally:
                        window.destroy()
                    return

                closed.wait(poll_interval_seconds)
        finally:
            closed.set()

    return closed, authenticated, auth_errors, _poll_until_authenticated


def open_child_wble_login_window(
    on_authenticated: Callable[[dict[str, str], str], None],
    poll_interval_seconds: float = 0.5,
    profile_dir: Path | None = None,
) -> bool:
    """Open a child WebView2 UTAR login window on an already-running pywebview event loop."""
    if profile_dir is not None:
        Path(profile_dir).mkdir(parents=True, exist_ok=True)

    closed, authenticated, auth_errors, poll_fn = _create_login_window_and_poller(
        on_authenticated,
        poll_interval_seconds,
    )
    poller = threading.Thread(target=poll_fn, daemon=True)
    poller.start()
    closed.wait()
    poller.join(timeout=2.0)

    if auth_errors:
        raise auth_errors[0]
    return authenticated.is_set()


def open_child_portal_login_window(
    on_authenticated: Callable[[dict[str, str], str], None],
    poll_interval_seconds: float = 0.5,
    profile_dir: Path | None = None,
) -> bool:
    """Open a child WebView2 UTAR Student Intranet login (+ 2FA) window on the live pywebview loop."""
    if profile_dir is not None:
        Path(profile_dir).mkdir(parents=True, exist_ok=True)

    closed, authenticated, auth_errors, poll_fn = _create_login_window_and_poller(
        on_authenticated,
        poll_interval_seconds,
        title="WBLE Organizer - UTAR Student Intranet Login (2FA)",
        start_url=PORTAL_HOME_URL,
        target_host=PORTAL_HOST,
        dom_check_js=_PORTAL_DOM_CHECK_JS,
        excluded_path_substring="",
    )
    poller = threading.Thread(target=poll_fn, daemon=True)
    poller.start()
    closed.wait()
    poller.join(timeout=2.0)

    if auth_errors:
        raise auth_errors[0]
    return authenticated.is_set()


def open_child_combined_login_window(
    *,
    need_wble: bool,
    need_portal: bool,
    on_wble_authenticated: Callable[[dict[str, str], str], None],
    on_portal_authenticated: Callable[[dict[str, str], str], None],
    poll_interval_seconds: float = 0.5,
    profile_dir: Path | None = None,
) -> dict[str, bool]:
    """Open ONE child WebView2 window that guides the user through WBLE and/or UTAR Portal sequentially."""
    if not need_wble and not need_portal:
        return {"wble": True, "portal": True}
    if profile_dir is not None:
        Path(profile_dir).mkdir(parents=True, exist_ok=True)

    closed = threading.Event()
    result = {"wble": not need_wble, "portal": not need_portal}
    auth_errors: list[BaseException] = []

    if need_wble and need_portal:
        title = "WBLE Organizer - Step 1/2: UTAR WBLE Login"
        start_url = WBLE_LOGIN_URL
    elif need_wble:
        title = "WBLE Organizer - UTAR WBLE Login"
        start_url = WBLE_LOGIN_URL
    else:
        title = "WBLE Organizer - UTAR Student Intranet Login (2FA)"
        start_url = PORTAL_HOME_URL

    window = webview.create_window(title, start_url, width=1024, height=768)
    if window is None:
        raise RuntimeError("Failed to create WebView2 combined login window.")

    def _mark_closed(*_args: Any) -> None:
        closed.set()

    window.events.closed += _mark_closed

    def _poll() -> None:
        stage = "wble" if need_wble else "portal"
        try:
            while not closed.is_set():
                if not window.events.loaded.is_set():
                    closed.wait(min(poll_interval_seconds, 0.25))
                    continue

                try:
                    current_url = window.get_current_url() or ""
                    parsed = urlparse(current_url)
                    if stage == "wble":
                        on_host = (
                            parsed.scheme.lower() == "https"
                            and (parsed.hostname or "").lower() == WBLE_HOST.lower()
                        )
                        off_login = "/login/index.php" not in parsed.path.lower()
                        if on_host and off_login and bool(window.evaluate_js(_LOGIN_DOM_CHECK_JS)):
                            cookies = cookies_from_webview(window.get_cookies(), target_host=WBLE_HOST)
                            ua = str(window.evaluate_js("navigator.userAgent") or "")
                            try:
                                on_wble_authenticated(cookies, ua)
                                result["wble"] = True
                            except BaseException as exc:
                                auth_errors.append(exc)
                                window.destroy()
                                return
                            if need_portal:
                                stage = "portal"
                                try:
                                    window.set_title("WBLE Organizer - Step 2/2: UTAR Student Intranet (2FA)")
                                except Exception:
                                    pass
                                try:
                                    window.events.loaded.clear()
                                except Exception:
                                    pass
                                window.load_url(PORTAL_HOME_URL)
                                closed.wait(min(poll_interval_seconds, 0.25))
                                continue
                            window.destroy()
                            return
                    else:
                        on_host = (
                            parsed.scheme.lower() == "https"
                            and (parsed.hostname or "").lower() == PORTAL_HOST.lower()
                        )
                        if on_host and bool(window.evaluate_js(_PORTAL_DOM_CHECK_JS)):
                            cookies = cookies_from_webview(window.get_cookies(), target_host=PORTAL_HOST)
                            ua = str(window.evaluate_js("navigator.userAgent") or "")
                            try:
                                on_portal_authenticated(cookies, ua)
                                result["portal"] = True
                            except BaseException as exc:
                                auth_errors.append(exc)
                            finally:
                                window.destroy()
                            return
                except Exception:
                    if closed.is_set():
                        return

                closed.wait(poll_interval_seconds)
        finally:
            closed.set()

    poller = threading.Thread(target=_poll, daemon=True)
    poller.start()
    closed.wait()
    poller.join(timeout=2.0)

    if auth_errors:
        raise auth_errors[0]
    return result


def open_wble_login_window(
    profile_dir: Path,
    on_authenticated: Callable[[dict[str, str], str], None],
    poll_interval_seconds: float = 0.5,
) -> None:
    """Open an interactive Edge WebView2 window for UTAR login and invoke callback on success."""
    resolved_profile = Path(profile_dir)
    resolved_profile.mkdir(parents=True, exist_ok=True)

    _, _, auth_errors, poll_fn = _create_login_window_and_poller(
        on_authenticated,
        poll_interval_seconds,
    )

    webview.start(
        poll_fn,
        gui="edgechromium",
        private_mode=False,
        storage_path=str(resolved_profile),
    )
    if auth_errors:
        raise auth_errors[0]
