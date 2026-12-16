"""WebView2 interactive UTAR WBLE authentication and httpx session bridge."""

from __future__ import annotations

import base64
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

__all__ = [
    "WBLE_HOME_URL",
    "WBLE_LOGIN_URL",
    "build_authenticated_client",
    "check_session_alive",
    "cookies_from_webview",
    "js_fetch_resource_bytes",
    "open_child_wble_login_window",
    "open_wble_login_window",
    "parse_enrolled_courses",
]


def _is_allowed_cookie_domain(raw_domain: str) -> bool:
    domain = raw_domain.strip().lower().lstrip(".")
    if not domain:
        return False
    return (
        domain == WBLE_HOST.lower()
        or domain == _ALLOWED_COOKIE_ROOT_DOMAIN
        or domain.endswith(f".{_ALLOWED_COOKIE_ROOT_DOMAIN}")
    )


def cookies_from_webview(raw_cookies: list[Any]) -> dict[str, str]:
    """Normalize a list of pywebview SimpleCookie objects, filtered to UTAR domains."""
    cookies: dict[str, str] = {}
    for item in raw_cookies or []:
        if isinstance(item, SimpleCookie):
            for name, morsel in item.items():
                if _is_allowed_cookie_domain(str(morsel["domain"] or "")):
                    cookies[name] = str(morsel.value)
        elif isinstance(item, dict):
            domain = str(item.get("domain") or "")
            name = str(item.get("name") or "")
            if name and _is_allowed_cookie_domain(domain):
                cookies[name] = str(item.get("value") or "")
    return cookies


def build_authenticated_client(
    cookies: dict[str, str],
    user_agent: str,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Create an httpx.Client with WBLE-scoped HTTPS-only session cookies and browser User-Agent."""
    jar = httpx.Cookies()
    for name, value in cookies.items():
        jar.jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=WBLE_HOST,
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
) -> tuple[threading.Event, threading.Event, list[BaseException], Callable[[], None]]:
    closed = threading.Event()
    authenticated = threading.Event()
    auth_errors: list[BaseException] = []

    window = webview.create_window(
        "WBLE Organizer - UTAR Login",
        WBLE_LOGIN_URL,
        width=1024,
        height=768,
    )
    if window is None:
        raise RuntimeError("Failed to create WebView2 login window.")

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
                    on_wble_host = (
                        parsed.scheme.lower() == "https"
                        and (parsed.hostname or "").lower() == WBLE_HOST.lower()
                    )
                    off_login_page = "/login/index.php" not in parsed.path.lower()
                    if on_wble_host and off_login_page and bool(window.evaluate_js(_LOGIN_DOM_CHECK_JS)):
                        cookies = cookies_from_webview(window.get_cookies())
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
