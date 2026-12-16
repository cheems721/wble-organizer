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
