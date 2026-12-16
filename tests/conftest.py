"""Shared pytest fixtures for WBLE Organizer tests."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def sample_course_html_paths() -> list[Path]:
    """Return existing sample WBLE course HTML files in the repo root, or skip if absent."""
    paths = sorted(REPO_ROOT.glob("Course_*.html"))
    if not paths:
        pytest.skip("Sample Course_*.html fixtures are not present in workspace root")
    return paths


def _read_sample_course_html(pattern: str) -> str:
    matches = sorted(REPO_ROOT.glob(pattern))
    if not matches:
        pytest.skip(f"Sample fixture matching {pattern!r} is not present in workspace root")
    return matches[0].read_text(encoding="utf-8", errors="replace")


@pytest.fixture
def sample_uecm_html() -> str:
    return _read_sample_course_html("Course_ UECM1723*.html")


@pytest.fixture
def sample_ueme_html() -> str:
    return _read_sample_course_html("Course_ UEME4253*.html")


@pytest.fixture
def sample_mpu_html() -> str:
    return _read_sample_course_html("Course_ MPU3102*.html")
