"""Milestone 0 live spike: interactive WebView2 login + httpx course/resource probe."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile

from wble_organizer.wble_extractor import WBLE_HOST
from wble_organizer.wble_login import (
    WBLE_HOME_URL,
    build_authenticated_client,
    check_session_alive,
    open_wble_login_window,
)
from wble_organizer.wble_parser import parse_course_page, parse_enrolled_courses


def main() -> int:
    auth_state: dict[str, object] = {}

    def _on_auth(cookies: dict[str, str], user_agent: str) -> None:
        auth_state["cookies"] = cookies
        auth_state["user_agent"] = user_agent

    profile_dir = Path(tempfile.gettempdir()) / "wble-organizer-spike-profile"
    open_wble_login_window(profile_dir=profile_dir, on_authenticated=_on_auth)

    if "cookies" not in auth_state:
        print("Login window closed before authentication completed.")
        return 1

    cookies = auth_state["cookies"]
    user_agent = str(auth_state["user_agent"])
    assert isinstance(cookies, dict)
    print(f"Extracted cookie names ({len(cookies)}): {sorted(cookies.keys())}")

    with build_authenticated_client(cookies, user_agent) as client:
        if not check_session_alive(client):
            print("Session check failed after login.")
            return 1
        home_resp = client.get(WBLE_HOME_URL)
        courses = parse_enrolled_courses(home_resp.text, base_url=f"https://{WBLE_HOST}")
        print(f"Discovered {len(courses)} course(s):")
        for cid, title in courses:
            print(f"  - [{cid}] {title}")
        for cid, _ in courses:
            course_resp = client.get(f"https://{WBLE_HOST}/course/view.php?id={cid}")
            resources = parse_course_page(course_resp.text, cid, base_url=f"https://{WBLE_HOST}")
            if resources:
                res = resources[0]
                with client.stream("GET", res.url, follow_redirects=False) as probe:
                    ctype = probe.headers.get("content-type", "<unknown>")
                    print(f"Resource header check [{res.title}]: HTTP {probe.status_code} ({ctype})")
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
