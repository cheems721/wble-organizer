from __future__ import annotations

import base64
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
import threading

import httpx
import pytest

from wble_organizer.models import SessionExpiredError
from wble_organizer.wble_login import (
    WBLE_HOME_URL,
    WBLE_LOGIN_URL,
    build_authenticated_client,
    check_session_alive,
    cookies_from_webview,
    js_fetch_resource_bytes,
    open_wble_login_window,
    open_child_wble_login_window,
)


def _make_cookie(name: str, value: str, domain: str = "", path: str = "/") -> SimpleCookie:
    cookie: SimpleCookie[str] = SimpleCookie()
    cookie[name] = value
    cookie[name]["domain"] = domain
    cookie[name]["path"] = path
    return cookie


def test_cookies_from_webview_filters_to_utar_domains() -> None:
    raw = [
        _make_cookie("MoodleSession", "sess-secret-1", domain="ewble-sl.utar.edu.my"),
        _make_cookie("MOODLEID_", "id-secret-2", domain=".utar.edu.my"),
        _make_cookie("HOSTONLY", "host-secret-3", domain=""),
        _make_cookie("UPPERCASE", "upper-secret-4", domain=".UTAR.EDU.MY"),
        _make_cookie("NID", "google-cookie", domain=".google.com"),
        _make_cookie("_GRECAPTCHA", "recaptcha-cookie", domain="www.google.com"),
        _make_cookie("rc", "recaptcha-net-cookie", domain="www.recaptcha.net"),
        _make_cookie("spoof1", "bad-1", domain="notutar.edu.my"),
        _make_cookie("spoof2", "bad-2", domain="utar.edu.my.evil.com"),
    ]

    result = cookies_from_webview(raw)

    assert result == {
        "MoodleSession": "sess-secret-1",
        "MOODLEID_": "id-secret-2",
        "HOSTONLY": "host-secret-3",
        "UPPERCASE": "upper-secret-4",
    }
    assert cookies_from_webview([]) == {}


def test_build_authenticated_client_sets_cookies_and_user_agent() -> None:
    captured_wble: dict[str, str] = {}
    captured_external: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ewble-sl.utar.edu.my":
            captured_wble["ua"] = request.headers.get("user-agent", "")
            captured_wble["cookie"] = request.headers.get("cookie", "")
        else:
            captured_external["cookie"] = request.headers.get("cookie", "")
        return httpx.Response(200, text="ok")

    client = build_authenticated_client(
        cookies={"MoodleSession": "abc123", "MOODLEID_": "xyz"},
        user_agent="Mozilla/5.0 TestEdge/130.0",
        transport=httpx.MockTransport(handler),
    )
    try:
        client.get(WBLE_HOME_URL)
        client.get("https://evil.example.com/")
    finally:
        client.close()

    assert captured_wble["ua"] == "Mozilla/5.0 TestEdge/130.0"
    assert "MoodleSession=abc123" in captured_wble["cookie"]
    assert "MOODLEID_=xyz" in captured_wble["cookie"]
    assert captured_external["cookie"] == ""


def test_check_session_alive_logged_in_html() -> None:
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        assert str(request.url) == WBLE_HOME_URL
        return httpx.Response(
            200,
            text=(
                "<html><body>"
                '<div class="logininfo">You are logged in as Student '
                '(<a href="https://ewble-sl.utar.edu.my/login/logout.php?sesskey=abc">Logout</a>)</div>'
                "</body></html>"
            ),
        )

    client = build_authenticated_client(
        {"MoodleSession": "valid"},
        "TestUA/1.0",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert check_session_alive(client) is True
    finally:
        client.close()
    assert hits == 1


def test_check_session_alive_redirected_to_login_page() -> None:
    visited: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        visited.append(request.url.path)
        if request.url.path == "/":
            return httpx.Response(
                302,
                headers={"Location": WBLE_LOGIN_URL},
            )
        return httpx.Response(
            200,
            text='<form id="login" action="https://ewble-sl.utar.edu.my/login/index.php"><input type="password" name="password"/></form>',
        )

    client = build_authenticated_client(
        {"MoodleSession": "expired"},
        "TestUA/1.0",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert check_session_alive(client) is False
    finally:
        client.close()
    assert visited == ["/", "/login/index.php"]


def test_check_session_alive_login_form_or_error_status() -> None:
    hits = 0

    def login_form_handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(
            200,
            text='<form action="login/index.php"><input type="password" name="password"/></form>',
        )

    client = build_authenticated_client(
        {"MoodleSession": "expired"},
        "TestUA/1.0",
        transport=httpx.MockTransport(login_form_handler),
    )
    try:
        assert check_session_alive(client) is False
    finally:
        client.close()
    assert hits == 1

    err_hits = 0

    def error_handler(request: httpx.Request) -> httpx.Response:
        nonlocal err_hits
        err_hits += 1
        return httpx.Response(403, text="Forbidden")

    client2 = build_authenticated_client(
        {"MoodleSession": "expired"},
        "TestUA/1.0",
        transport=httpx.MockTransport(error_handler),
    )
    try:
        assert check_session_alive(client2) is False
    finally:
        client2.close()
    assert err_hits == 1


def test_js_fetch_resource_bytes_decodes_payload_and_guards_host() -> None:
    payload = b"%PDF-1.4\nbinary-content"
    encoded = base64.b64encode(payload).decode("ascii")

    class FakeWindow:
        def __init__(self) -> None:
            self.scripts: list[str] = []

        def evaluate_js(self, script: str, callback=None):
            self.scripts.append(script)
            if callback is not None:
                threading.Timer(
                    0.01,
                    callback,
                    args=({"ok": True, "url": "https://ewble-sl.utar.edu.my/file.php/1/a.pdf", "b64": encoded},),
                ).start()
                return "true"
            return {"ok": True, "url": "https://ewble-sl.utar.edu.my/file.php/1/a.pdf", "b64": encoded}

    win = FakeWindow()
    result = js_fetch_resource_bytes(win, "https://ewble-sl.utar.edu.my/file.php/1/a.pdf")
    assert result == payload
    assert "credentials: 'include'" in win.scripts[0]

    with pytest.raises(ValueError):
        js_fetch_resource_bytes(win, "https://evil.example.com/payload.pdf")
    assert len(win.scripts) == 1


def test_js_fetch_resource_bytes_raises_on_login_redirect_or_http_error() -> None:
    class LoginRedirectWindow:
        def evaluate_js(self, script: str, callback=None):
            res = {"ok": True, "url": WBLE_LOGIN_URL, "b64": base64.b64encode(b"<html>login</html>").decode("ascii")}
            if callback is not None:
                callback(res)
                return "true"
            return res

    with pytest.raises(SessionExpiredError):
        js_fetch_resource_bytes(LoginRedirectWindow(), "https://ewble-sl.utar.edu.my/mod/resource/view.php?id=1")

    class HttpErrorWindow:
        def evaluate_js(self, script: str, callback=None):
            res = {"ok": False, "status": 404, "url": "https://ewble-sl.utar.edu.my/file.php/1/missing.pdf", "error": "HTTP 404"}
            if callback is not None:
                callback(res)
                return "true"
            return res

    with pytest.raises(RuntimeError, match="404"):
        js_fetch_resource_bytes(HttpErrorWindow(), "https://ewble-sl.utar.edu.my/file.php/1/missing.pdf")


def test_open_wble_login_window_polls_extracts_and_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeEvent:
        def __init__(self, initially_set: bool = False) -> None:
            self._ev = threading.Event()
            if initially_set:
                self._ev.set()
            self._handlers: list = []

        def set(self) -> None:
            self._ev.set()
            for handler in list(self._handlers):
                handler()

        def is_set(self) -> bool:
            return self._ev.is_set()

        def wait(self, timeout: float | None = None) -> bool:
            return self._ev.wait(timeout)

        def __iadd__(self, handler):
            self._handlers.append(handler)
            return self

    class FakeWindow:
        def __init__(self) -> None:
            self.events = SimpleNamespace(loaded=FakeEvent(True), closed=FakeEvent(False))
            self._poll_count = 0
            self.destroyed = False

        def get_current_url(self) -> str:
            self._poll_count += 1
            if self._poll_count == 1:
                return WBLE_LOGIN_URL
            return WBLE_HOME_URL

        def evaluate_js(self, script: str, callback=None):
            if "navigator.userAgent" in script:
                return "Mozilla/5.0 WebView2Test"
            return self._poll_count >= 2

        def get_cookies(self) -> list[SimpleCookie]:
            return [
                _make_cookie("MoodleSession", "live-sess", domain="ewble-sl.utar.edu.my"),
                _make_cookie("_GRECAPTCHA", "ignore-me", domain="www.google.com"),
            ]

        def destroy(self) -> None:
            self.destroyed = True
            self.events.closed.set()

    fake_win = FakeWindow()
    create_calls: list[dict] = []
    start_calls: list[dict] = []

    def fake_create_window(title: str, url: str, **kwargs):
        create_calls.append({"title": title, "url": url, **kwargs})
        return fake_win

    def fake_start(func=None, args=None, **kwargs):
        start_calls.append({"func": func, "args": args, **kwargs})
        assert func is not None
        func(*(args or ()))

    fake_webview = SimpleNamespace(create_window=fake_create_window, start=fake_start)
    monkeypatch.setattr("wble_organizer.wble_login.webview", fake_webview)

    captured: list[tuple[dict[str, str], str]] = []
    profile_dir = tmp_path / "webview_profile"
    open_wble_login_window(
        profile_dir=profile_dir,
        on_authenticated=lambda cookies, ua: captured.append((cookies, ua)),
        poll_interval_seconds=0.01,
    )

    assert profile_dir.is_dir()
    assert create_calls[0]["url"] == WBLE_LOGIN_URL
    assert start_calls[0]["gui"] == "edgechromium"
    assert start_calls[0]["private_mode"] is False
    assert start_calls[0]["storage_path"] == str(profile_dir)
    assert captured == [({"MoodleSession": "live-sess"}, "Mozilla/5.0 WebView2Test")]
    assert fake_win.destroyed is True


def test_open_child_wble_login_window_uses_existing_loop_and_handles_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeEvent:
        def __init__(self, initially_set: bool = False) -> None:
            self._ev = threading.Event()
            if initially_set:
                self._ev.set()
            self._handlers: list = []

        def set(self) -> None:
            self._ev.set()
            for handler in list(self._handlers):
                handler()

        def is_set(self) -> bool:
            return self._ev.is_set()

        def wait(self, timeout: float | None = None) -> bool:
            return self._ev.wait(timeout)

        def __iadd__(self, handler):
            self._handlers.append(handler)
            return self

    class FakeChildWindow:
        def __init__(self, auto_auth: bool) -> None:
            self.events = SimpleNamespace(loaded=FakeEvent(True), closed=FakeEvent(False))
            self._auto_auth = auto_auth
            self.destroyed = False

        def get_current_url(self) -> str:
            if not self._auto_auth:
                self.events.closed.set()
                return WBLE_LOGIN_URL
            return WBLE_HOME_URL

        def evaluate_js(self, script: str, callback=None):
            if "navigator.userAgent" in script:
                return "Mozilla/5.0 ChildEdge"
            return self._auto_auth

        def get_cookies(self) -> list[SimpleCookie]:
            return [_make_cookie("MoodleSession", "child-sess", domain="ewble-sl.utar.edu.my")]

        def destroy(self) -> None:
            self.destroyed = True
            self.events.closed.set()

    def _forbidden_start(*_args, **_kwargs):
        raise AssertionError("webview.start must not be called for child login window")

    windows_queue = [FakeChildWindow(True), FakeChildWindow(False)]
    fake_webview = SimpleNamespace(
        create_window=lambda *_a, **_kw: windows_queue.pop(0),
        start=_forbidden_start,
    )
    monkeypatch.setattr("wble_organizer.wble_login.webview", fake_webview)

    captured: list[tuple[dict[str, str], str]] = []
    ok = open_child_wble_login_window(
        on_authenticated=lambda cookies, ua: captured.append((cookies, ua)),
        poll_interval_seconds=0.01,
    )
    assert ok is True
    assert captured == [({"MoodleSession": "child-sess"}, "Mozilla/5.0 ChildEdge")]

    cancelled = open_child_wble_login_window(
        on_authenticated=lambda cookies, ua: captured.append((cookies, ua)),
        poll_interval_seconds=0.01,
    )
    assert cancelled is False
    assert len(captured) == 1
