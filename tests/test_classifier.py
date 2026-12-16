from __future__ import annotations

from wble_organizer.classifier import (
    classify_resource,
    clean_course_folder_name,
    is_academic_course,
    is_updated_sibling,
)
from wble_organizer.models import CATEGORIES, WbleResource
from wble_organizer.wble_parser import parse_course_page


def _res(title: str, label: str = "", icon: str = "pdf.gif", hint: str = "PDF document") -> WbleResource:
    return WbleResource(
        "1",
        "16240",
        title,
        "https://ewble-sl.utar.edu.my/mod/resource/view.php?id=1",
        icon,
        hint,
        1,
        label,
    )


def test_academic_course_detection_and_folder_naming() -> None:
    assert is_academic_course("UECM1723 / UECM1733 Mathematical Techniques for Engineering") is True
    assert is_academic_course("MPU3102 / MPU3402 INTEGRITY AND ANTI-CORRUPTION") is True
    assert is_academic_course("LIBRARY USER EDUCATION PROGRAMME") is False
    assert is_academic_course("INTERNET ENGLISH LEARNING RESOURCES") is False

    name = clean_course_folder_name(
        "UECM1723 / UECM1733 Mathematical Techniques for Engineering / Mathematical Techniques for Physics I"
    )
    assert name.startswith("UECM1723") and "/" not in name and len(name) <= 80
    assert name == "UECM1723 Mathematical Techniques for Engineering"

    assert (
        clean_course_folder_name("Course: UEME4253 / UEEP3413 / EEME4253 PROJECT MANAGEMENT")
        == "UEME4253 PROJECT MANAGEMENT"
    )
    assert (
        clean_course_folder_name(
            "MPU3102 / MPU3402 INTEGRITY AND ANTI-CORRUPTION / MPU3162 KURSUS INTEGRITI DAN ANTIRASUAH (LKC FES, FCI, FAM)"
        )
        == "MPU3102 INTEGRITY AND ANTI-CORRUPTION"
    )
    assert clean_course_folder_name("Course: CON?") == "_CON"


def test_classification_rules_on_key_patterns() -> None:
    assert classify_resource(_res("L1_Overview")) == ("Lecture", "high")
    assert classify_resource(_res("L5_White Collar Crime (Assignment Reference)")) == ("Lecture", "high")
    assert classify_resource(_res("Topic 2 (Part B) Matrices (1) Updated", label="Notes")) == ("Lecture", "high")
    assert classify_resource(_res("Tutorial 1 Complex Analysis", label="Tutorial")) == ("Tutorial", "high")
    assert classify_resource(_res("Lab 3 Oscilloscope")) == ("Practical", "high")
    assert classify_resource(_res("Assignment Rubrics")) == ("Assignment", "high")
    assert classify_resource(_res("Part A Assessment", icon="image.gif")) == ("Assignment", "high")
    assert classify_resource(_res("Test - solutions")) == ("Test", "high")
    assert classify_resource(_res("Notice for Final Exam")) == ("Test", "high")
    assert classify_resource(_res("UECM1723 Attendance rate (weeks 1-3)")) == ("Others", "high")
    assert classify_resource(_res("Haze & Your Health", icon="image.gif")) == ("Others", "high")
    assert classify_resource(_res("Welcome Note_Compulsory to Read", hint="Resource")) == ("Others", "high")
    assert classify_resource(_res("Question")) == ("Others", "low")


def test_classification_priority_admin_lecture_and_fallbacks() -> None:
    # Admin/Others rules override keyword matches like "slides" or "notes"
    assert classify_resource(_res("Briefing slides")) == ("Others", "high")
    assert classify_resource(_res("OBE slides - Engineering (UECM1723)")) == ("Others", "high")
    assert classify_resource(_res("Formula list")) == ("Others", "high")
    assert classify_resource(_res("Microsoft Teams Class Code – Please Join Immediately")) == ("Others", "high")
    assert classify_resource(_res("28 (Wed) & 29 (Thurs) October_ONLINE CLASS Due to Medical Reasons")) == (
        "Others",
        "high",
    )
    assert classify_resource(_res("18 & 19 November 2026_Class Postponement")) == ("Others", "high")
    assert classify_resource(_res("Week 3 NO CLASS (Self Learning Week)_PLS READ_URGENT")) == ("Others", "high")
    assert classify_resource(_res("UTAR AI Policy")) == ("Others", "high")

    # Strong keyword ordering: Tutorial (exercise) beats Lecture (Topic)
    assert classify_resource(_res("Topic 6 Solution (Exercise 2)")) == ("Tutorial", "high")

    # Filename signal used when title is vague
    assert classify_resource(_res("Week 1"), filename="Lab_1_Guide.pdf") == ("Practical", "high")
    assert classify_resource(_res("Overview"), filename="L2_Intro.pdf") == ("Lecture", "high")

    # Preceding section_label fallback
    assert classify_resource(_res("Question", label="Tutorial")) == ("Tutorial", "high")
    assert classify_resource(_res("Handout", label="Notes")) == ("Lecture", "high")
    assert classify_resource(_res("Worksheet", label="Lab")) == ("Practical", "high")
    assert classify_resource(_res("Brief", label="Assignment")) == ("Assignment", "high")
    assert classify_resource(_res("Seat Allocation", label="Final Exam")) == ("Test", "high")
    assert classify_resource(_res("Course Info", label="Syllabus")) == ("Others", "high")

    # Unanimous neighbor_categories fallback
    assert classify_resource(_res("Sample"), neighbor_categories=["Assignment", "Assignment"]) == (
        "Assignment",
        "high",
    )
    # Mixed or non-informative neighbors still fall back to low-confidence Others
    assert classify_resource(_res("Sample"), neighbor_categories=["Assignment", "Lecture"]) == ("Others", "low")
    assert classify_resource(_res("Sample"), neighbor_categories=["Others", "Others"]) == ("Others", "low")


def test_updated_sibling_detection() -> None:
    existing = ["Topic 2 (Part B) Matrices and Vector Spaces (1)"]
    assert is_updated_sibling("Topic 2 (Part B) Matrices and Vector Spaces (1) Updated", existing) is True
    assert is_updated_sibling("Topic 3 Z-Transform", existing) is False

    assert is_updated_sibling("Notice for Test (20%) - UPDATED", ["Notice for Test (20%)"]) is True
    assert is_updated_sibling("Topic 1 Revised", ["Topic 1"]) is True
    assert is_updated_sibling("Topic 1 v2", ["Topic 1"]) is True
    assert is_updated_sibling("Topic 1 v2", ["Topic 1 v1"]) is True
    assert is_updated_sibling("Topic 1 Updated", ["Topic 1 Updated"]) is False
    assert is_updated_sibling("Topic 1", ["Topic 1 Updated"]) is False


def test_real_courses_classification_sanity(
    sample_uecm_html: str,
    sample_ueme_html: str,
    sample_mpu_html: str,
) -> None:
    for cid, html in [("16240", sample_uecm_html), ("16239", sample_ueme_html), ("16241", sample_mpu_html)]:
        resources = parse_course_page(html, cid)
        assert len(resources) > 0
        for r in resources:
            cat, conf = classify_resource(r)
            assert cat in CATEGORIES
            assert conf in ("high", "low")

    # Spot-check real course items
    uecm_by_title = {r.title: classify_resource(r) for r in parse_course_page(sample_uecm_html, "16240")}
    assert uecm_by_title["UECM1723 Syllabus"] == ("Others", "high")
    assert uecm_by_title["Briefing slides"] == ("Others", "high")
    assert uecm_by_title["Formula list"] == ("Others", "high")
    assert uecm_by_title["Notice for Test (20%) - UPDATED"] == ("Test", "high")
    assert uecm_by_title["Assignment - Solution"] == ("Assignment", "high")
    assert uecm_by_title["Question"] == ("Others", "low")

    mpu_by_title = {r.title: classify_resource(r) for r in parse_course_page(sample_mpu_html, "16241")}
    assert mpu_by_title["L9_Corporate Liability(Assignment Reference)"] == ("Lecture", "high")
    assert mpu_by_title["Case Study Framework Sample for Approval_Compulsory to Read"] == ("Assignment", "high")
    assert mpu_by_title["Microsoft Teams Class Code – Please Join Immediately"] == ("Others", "high")
